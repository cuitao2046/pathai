# -*- coding: utf-8 -*-
"""定位算法优化链路（docs/37）。

设计约定：
- 仅由 `Settings.location_advanced_enabled` 总开关进入；总开关关闭时本模块不参与请求，
  既有 `location_solver.estimate_location` 链路保持不变；
- 各子开关逐项叠加 P0-1/P0-2/P0-3/P1 能力，未开启的子项一律退回旧行为；
- 阶段 A 建立编排骨架；阶段 C 实现 P0-1 指纹 top-k 加权与三点逆方差融合。
"""
from __future__ import annotations

import json
import logging
import math
import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import select

from pathai_backend.config import Settings
from pathai_backend.fingerprint_library import (
    DEFAULT_SITE_ID,
    active_version,
    normalize_orientation,
)
from pathai_backend.location_solver import (
    MAX_RANGE_M,
    PHONE_HEIGHT_M,
    RANGE_SIGMA_REL,
    BeaconInput,
    LocationEstimate,
    LocationParams,
    estimate_location,
    rssi_to_distance,
)
from pathai_backend.map_package.schema import MapPackage
from pathai_backend.models import FingerprintLibraryPoint, FingerprintLibrarySector
from pathai_backend.schemas.common import LocationQuality

logger = logging.getLogger(__name__)

#: 优化链路算法版本标识（写入 API-05 algorithmVersion，便于回放对比追溯）。
ADVANCED_VERSION = "advanced-0.1"

# ---- P0-1 指纹 top-k 加权融合（工程初值，待现场回放/采集调参） ----
#: 参与加权的近邻点数。
KNN_K = 5
#: 与既有指纹库一致的最小重叠信标数。
KNN_MIN_OVERLAP = 3
#: 与既有指纹库一致的 RMSE 上限（dB）。
KNN_MAX_RMSE_DB = 8.0
#: 逆距离加权平滑项：避免 RMSE 接近 0 时权重发散。
KNN_EPS_DB = 1.0
#: 指纹坐标标准差下限（米）：防止单点命中给出虚假高置信度。
FP_SIGMA_FLOOR_M = 0.5
#: 指纹置信度的 RMSE 归一化尺度（与指纹库一致）。
FP_CONFIDENCE_RMSE_DB = 20.0
#: 三点解算标准差下限（米）：残差很小时仍保留模型误差。
TRI_SIGMA_FLOOR_M = 0.8
#: 融合门控：两解马氏距离超过该倍数视为冲突，取标准差更小的一方。
MAHALANOBIS_TAU = 3.0
#: 融合位移超过该距离且指纹置信度不足时，把 reliable 降级为 degraded。
FUSION_DOWNGRADE_DIST_M = 2.0
FUSION_DOWNGRADE_CONFIDENCE = 0.75

# ---- P0-2 时序滤波（CV-EKF + 马氏门控） ----
#: 服务端保留的会话状态上限（有界 LRU）。
TEMPORAL_MAX_SESSIONS = 512
#: 会话状态过期时间（秒）：超过该时长未更新即丢弃。
TEMPORAL_TTL_S = 120.0
#: 过程噪声：行人加速度标准差（m/s²）。
TEMPORAL_ACCEL_NOISE = 0.6
#: 初始速度方差（m/s）²。
TEMPORAL_VEL_VAR0 = 1.0
#: 两帧间隔超过该值时不做滤波，直接以当前观测重建状态。
TEMPORAL_MAX_GAP_S = 5.0
#: 新息门控阈值：χ²(2, 0.975)。
TEMPORAL_GATE_CHI2 = 7.3778
#: 连续拒绝达到该次数即判定真实跳变/重定位，重置到当前观测。
TEMPORAL_MAX_REJECTS = 3
#: 拒绝测量时输出预测位置的置信度上限。
TEMPORAL_PREDICTION_CONFIDENCE = 0.5
#: 速度上限（m/s）：抑制跨路段跳点被误学成高速运动后外推。
TEMPORAL_MAX_SPEED_MPS = 2.0
#: 采样间隔 EMA 的平滑系数。
TEMPORAL_DT_EMA_ALPHA = 0.3

# ---- P0-3 逐信标标定 ----
#: 标定参数文件名（位于 calibration_grid_baseline_dir 下）。
CALIBRATION_FILE_NAME = "beacon_radio_params.json"

# ---- P1 固定 z 的 2D 解算 + 墙体约束 ----
#: 固定手机高度（米），与 location_solver.PHONE_HEIGHT_M 一致。
FIXED_Z_M = PHONE_HEIGHT_M
#: GN 迭代上限/收敛判据/步长上限（与既有解算同口径）。
FIXED_Z_MAX_ITERATIONS = 20
FIXED_Z_STEP_TOLERANCE_M = 1e-4
FIXED_Z_MAX_STEP_M = 20.0
#: 测距标准差下限（米）。
RANGE_SIGMA_FLOOR_M = 0.5
#: 穿墙后回退到墙内侧的距离（米）。
WALL_BACKOFF_M = 0.2
#: 穿墙钳制后吸附到拓扑节点的最大半径（米）。
WALL_SNAP_NODE_M = 2.5
#: 上一次位置的有效期（秒），超过则不做穿墙判定。
WALL_PREV_MAX_AGE_S = 30.0
#: 穿墙钳制后的置信度上限。
WALL_CLAMP_CONFIDENCE = 0.5
#: 上一次位置缓存上限。
POSITION_STORE_MAX = 512


@dataclass(frozen=True)
class AdvancedOptions:
    """单次请求生效的优化子开关（由 Settings 解析，便于回放时逐项开启）。"""

    p01_knn: bool = False
    p02_temporal: bool = False
    p03_calib: bool = False
    p1_wall: bool = False
    p1_fixed_z: bool = False
    #: 逐信标 bias/σ 进入三点解算（独立开关，与 P0-3 的统一 A/n 可叠加）。
    per_beacon_calib: bool = False
    #: 三枚策略（always/never/inside），与三点定位同一口径；默认 always 保持原行为。
    optimal_trio: str = "always"
    #: 时序滤波的状态键（按用户+场所隔离），P0-2 未开启时不使用。
    session_key: str | None = None

    @classmethod
    def from_settings(cls, settings: Settings, *, session_key: str | None = None) -> "AdvancedOptions":
        return cls(
            p01_knn=settings.location_p01_knn_enabled,
            p02_temporal=settings.location_p02_temporal_enabled,
            p03_calib=settings.location_p03_calib_enabled,
            p1_wall=settings.location_p1_wall_enabled,
            p1_fixed_z=settings.location_p1_fixed_z_enabled,
            per_beacon_calib=settings.location_per_beacon_calib_enabled,
            optimal_trio=settings.location_trio_policy,
            session_key=session_key,
        )

    @property
    def any_sub_switch(self) -> bool:
        return any(
            (self.p01_knn, self.p02_temporal, self.p03_calib, self.p1_wall,
             self.p1_fixed_z, self.per_beacon_calib)
        )


@dataclass(frozen=True)
class FingerprintRow:
    """指纹库中的一条聚合点（向量键为 major:minor）。"""

    fp_id: str
    floor_id: str
    x: float
    y: float
    vector: dict[str, float]


@dataclass(frozen=True)
class FingerprintFusion:
    """P0-1 融合解：加权坐标及其不确定度。"""

    x: float
    y: float
    floor_id: str
    rmse_db: float
    overlap: int
    coverage: float
    confidence: float
    sigma_m: float
    best_fp_id: str
    neighbors: int


@dataclass(frozen=True)
class AdvancedEstimate:
    """优化链路结果：既有解算结果 + 追溯信息（响应层只读取所需字段）。"""

    estimate: LocationEstimate
    algorithm_version: str = ADVANCED_VERSION
    position_source: str = "trilateration"
    fallback_reason: str | None = None
    fingerprint: FingerprintFusion | None = None
    #: 实际参与解算的参数版本（P0-3 生效时为原文+cal）。
    params_version: str | None = None


@dataclass(frozen=True)
class BeaconCalibration:
    """单个信标的标定结果（bias 已收缩；未达标信标 bias 恒为 0）。"""

    bias_db: float
    sigma_db: float | None
    samples: int
    calibrated: bool


@dataclass(frozen=True)
class RadioCalibration:
    """P0-3 标定参数：统一 A/n + 逐信标 bias/σ。"""

    rssi_at_1m: float
    path_loss_n: float
    per_beacon: dict[str, BeaconCalibration]


_CALIBRATION_CACHE: dict[tuple[str, float], "RadioCalibration | None"] = {}
_CALIBRATION_LOCK = threading.Lock()


def reset_calibration_cache() -> None:
    """清空标定参数文件缓存（测试或参数重拟合后调用）。"""
    with _CALIBRATION_LOCK:
        _CALIBRATION_CACHE.clear()


def load_radio_calibration(path: str | Path) -> RadioCalibration | None:
    """读取 beacon_radio_params.json；status≠ok/文件缺失时返回 None（不误用）。"""
    target = Path(path)
    try:
        mtime = target.stat().st_mtime
    except OSError:
        return None
    key = (str(target), mtime)
    with _CALIBRATION_LOCK:
        if key in _CALIBRATION_CACHE:
            return _CALIBRATION_CACHE[key]
    calibration: RadioCalibration | None = None
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
        radio = payload.get("radio") or {}
        if payload.get("status") == "ok" and radio:
            per_beacon = {}
            for beacon_key, item in (payload.get("beacons") or {}).items():
                per_beacon[str(beacon_key)] = BeaconCalibration(
                    bias_db=float(item.get("biasDb") or 0.0),
                    sigma_db=None
                    if item.get("sigmaDb") is None
                    else float(item["sigmaDb"]),
                    samples=int(item.get("samples") or 0),
                    calibrated=bool(item.get("calibrated")),
                )
            calibration = RadioCalibration(
                rssi_at_1m=float(radio["rssiAt1m"]),
                path_loss_n=float(radio["pathLossN"]),
                per_beacon=per_beacon,
            )
    except (OSError, ValueError, KeyError, TypeError):
        logger.exception("标定参数文件解析失败：%s", target)
        calibration = None
    with _CALIBRATION_LOCK:
        _CALIBRATION_CACHE[key] = calibration
    return calibration


def apply_radio_calibration(
    pkg: MapPackage,
    observations: list[BeaconInput],
    params: LocationParams,
    calibration: RadioCalibration,
) -> tuple[LocationParams, list[BeaconInput]]:
    """P0-3：统一 A/n 替换解算参数，逐信标 bias 从观测 RSSI 中扣除。"""
    catalog = {b.beaconId: b for b in pkg.beacons}
    adjusted: list[BeaconInput] = []
    for obs in observations:
        bias = 0.0
        beacon = catalog.get(obs.beacon_id)
        if beacon is not None and beacon.major is not None and beacon.minor is not None:
            item = calibration.per_beacon.get(f"{int(beacon.major)}:{int(beacon.minor)}")
            if item is not None and item.calibrated:
                bias = item.bias_db
        adjusted.append(
            BeaconInput(
                beacon_id=obs.beacon_id,
                rssi=int(round(obs.rssi - bias)),
            )
        )
    calibrated_params = LocationParams(
        rssi_at_1m=calibration.rssi_at_1m,
        path_loss_n=calibration.path_loss_n,
        residual_reliable_m=params.residual_reliable_m,
        residual_degraded_m=params.residual_degraded_m,
        params_version=f"{params.params_version}+cal",
    )
    return calibrated_params, adjusted


def per_beacon_primitives(
    pkg: MapPackage, calibration: RadioCalibration
) -> tuple[dict[str, float], dict[str, float]]:
    """逐信标 primitives（beaconId → dB）：仅取标定达标的条目。

    `location_solver` 不能反向 import 本模块，故在此把 major:minor 键换算成
    beaconId 键后传入；未达标信标不出现在结果中（解算侧保持原权重）。
    """
    bias: dict[str, float] = {}
    sigma: dict[str, float] = {}
    for beacon in pkg.beacons:
        if beacon.major is None or beacon.minor is None:
            continue
        item = calibration.per_beacon.get(f"{int(beacon.major)}:{int(beacon.minor)}")
        if item is None or not item.calibrated:
            continue
        if item.bias_db:
            bias[beacon.beaconId] = item.bias_db
        if item.sigma_db is not None and item.sigma_db > 0:
            sigma[beacon.beaconId] = item.sigma_db
    return bias, sigma


def load_fingerprint_rows(
    db,
    *,
    site_id: str = DEFAULT_SITE_ID,
    floor_id: str | None = None,
    version: str | None = None,
    orientation: str | None = None,
) -> list[FingerprintRow]:
    """读取指纹库聚合点；库为空/已裁剪时返回空列表（调用方回退三点定位）。

    `orientation` 非空时走方向模式：优先取该朝向的扇区向量，缺该扇区的
    点位回退池化向量（候选集与池化模式一致，差异只来自向量本身）。
    """
    if version is None:
        active = active_version(db, site_id)
        if active is None or active.details_pruned:
            return []
        version = active.version
    stmt = select(FingerprintLibraryPoint).where(FingerprintLibraryPoint.version == version)
    if floor_id is not None:
        stmt = stmt.where(FingerprintLibraryPoint.floor_id == str(floor_id))
    rows = db.scalars(stmt).all()
    sector = normalize_orientation(orientation)
    vectors: dict[str, str] = {}
    if sector is not None:
        sector_stmt = select(FingerprintLibrarySector).where(
            FingerprintLibrarySector.version == version,
            FingerprintLibrarySector.orientation == sector,
        )
        vectors = {row.fp_id: row.vector_json for row in db.scalars(sector_stmt).all()}
    return [
        FingerprintRow(
            fp_id=row.fp_id,
            floor_id=row.floor_id,
            x=float(row.x),
            y=float(row.y),
            vector=json.loads(vectors.get(row.fp_id, row.vector_json)),
        )
        for row in rows
    ]


def build_live_vector(pkg: MapPackage, observations: list[BeaconInput]) -> dict[str, float]:
    """现场观测 → major:minor 向量；同一信标保留最强值（与指纹库口径一致）。"""
    catalog = {b.beaconId: b for b in pkg.beacons}
    live: dict[str, float] = {}
    for obs in observations:
        beacon = catalog.get(obs.beacon_id)
        if beacon is None or beacon.major is None or beacon.minor is None:
            continue
        key = f"{int(beacon.major)}:{int(beacon.minor)}"
        if key not in live or obs.rssi > live[key]:
            live[key] = float(obs.rssi)
    return live


def fuse_fingerprint_knn(
    live: dict[str, float],
    rows: list[FingerprintRow],
    *,
    k: int = KNN_K,
    min_overlap: int = KNN_MIN_OVERLAP,
    max_rmse_db: float = KNN_MAX_RMSE_DB,
    eps_db: float = KNN_EPS_DB,
) -> FingerprintFusion | None:
    """top-k 近邻加权：w ∝ 覆盖率/(RMSE+ε)，返回连续坐标与标准差。

    无重叠点或全部超 RMSE 阈值时返回 None，由调用方回退三点解算。
    """
    if not live:
        return None
    scored: list[tuple[float, FingerprintRow, float]] = []
    for row in rows:
        common = [key for key in live if key in row.vector]
        if len(common) < min_overlap:
            continue
        rmse = math.sqrt(
            sum((live[key] - row.vector[key]) ** 2 for key in common) / len(common)
        )
        if rmse > max_rmse_db:
            continue
        coverage = len(common) / max(1, min(len(live), len(row.vector)))
        scored.append((rmse, row, coverage))
    if not scored:
        return None
    scored.sort(key=lambda item: item[0])
    top = scored[: max(1, k)]
    weights = [coverage / (rmse + eps_db) for rmse, _row, coverage in top]
    total = sum(weights)
    if total <= 0:
        return None
    x = sum(w * row.x for w, (_rmse, row, _cov) in zip(weights, top)) / total
    y = sum(w * row.y for w, (_rmse, row, _cov) in zip(weights, top)) / total
    variance = sum(
        w * ((row.x - x) ** 2 + (row.y - y) ** 2)
        for w, (_rmse, row, _cov) in zip(weights, top)
    ) / total
    spread = math.sqrt(max(0.0, variance))
    rmse_best, row_best, coverage_best = top[0]
    confidence = max(
        0.0,
        min(1.0, (1.0 - rmse_best / FP_CONFIDENCE_RMSE_DB) * coverage_best),
    )
    sigma_m = max(FP_SIGMA_FLOOR_M, spread) * (1.0 + rmse_best / FP_CONFIDENCE_RMSE_DB)
    return FingerprintFusion(
        x=x,
        y=y,
        floor_id=row_best.floor_id,
        rmse_db=rmse_best,
        overlap=len([key for key in live if key in row_best.vector]),
        coverage=coverage_best,
        confidence=confidence,
        sigma_m=sigma_m,
        best_fp_id=row_best.fp_id,
        neighbors=len(top),
    )


def _is_usable(estimate: LocationEstimate) -> bool:
    return (
        estimate.x is not None
        and estimate.y is not None
        and estimate.quality in (LocationQuality.RELIABLE, LocationQuality.DEGRADED)
    )


def _fp_only_estimate(base: LocationEstimate, fp: FingerprintFusion, *, confidence: float) -> LocationEstimate:
    """三点解算不可用但指纹融合可信：以指纹坐标给出保守可用解。"""
    return LocationEstimate(
        x=round(fp.x, 3),
        y=round(fp.y, 3),
        floor_id=base.floor_id or fp.floor_id,
        quality=LocationQuality.DEGRADED,
        confidence=round(max(0.0, min(1.0, confidence)), 3),
        ignored_beacon_ids=base.ignored_beacon_ids,
        used_beacon_count=max(base.used_beacon_count, fp.overlap),
        excluded_counts=dict(base.excluded_counts),
        residual_m=None,
        failure_reason=None,
        residual_db=fp.rmse_db,
    )


def fuse_with_trilateration(base: LocationEstimate, fp: FingerprintFusion) -> LocationEstimate:
    """P0-1 融合：三点可用时按逆方差加权；冲突时取标准差更小的一方。"""
    if not _is_usable(base):
        return _fp_only_estimate(base, fp, confidence=fp.confidence)

    sigma_tri = max(TRI_SIGMA_FLOOR_M, base.residual_m or TRI_SIGMA_FLOOR_M)
    distance = math.hypot(fp.x - base.x, fp.y - base.y)
    gate = distance / math.hypot(fp.sigma_m, sigma_tri)
    if gate > MAHALANOBIS_TAU:
        # 两解冲突：只保留不确定度更小的一方，避免把明显错误坐标平均进来。
        if fp.sigma_m <= sigma_tri:
            return _fp_only_estimate(base, fp, confidence=min(base.confidence, fp.confidence))
        return base

    w_fp = 1.0 / (fp.sigma_m ** 2)
    w_tri = 1.0 / (sigma_tri ** 2)
    x = (w_fp * fp.x + w_tri * base.x) / (w_fp + w_tri)
    y = (w_fp * fp.y + w_tri * base.y) / (w_fp + w_tri)
    confidence = (w_fp * fp.confidence + w_tri * base.confidence) / (w_fp + w_tri)
    quality = base.quality
    if (
        quality == LocationQuality.RELIABLE
        and distance > FUSION_DOWNGRADE_DIST_M
        and fp.confidence < FUSION_DOWNGRADE_CONFIDENCE
    ):
        quality = LocationQuality.DEGRADED
    return LocationEstimate(
        x=round(x, 3),
        y=round(y, 3),
        floor_id=base.floor_id,
        quality=quality,
        confidence=round(max(0.0, min(1.0, confidence)), 3),
        ignored_beacon_ids=base.ignored_beacon_ids,
        used_beacon_count=max(base.used_beacon_count, fp.overlap),
        excluded_counts=dict(base.excluded_counts),
        residual_m=base.residual_m,
        failure_reason=None,
        residual_db=fp.rmse_db,
    )


def _identity(n: int) -> list[list[float]]:
    return [[1.0 if i == j else 0.0 for j in range(n)] for i in range(n)]


def _mat_mul(a: list[list[float]], b: list[list[float]]) -> list[list[float]]:
    rows, inner, cols = len(a), len(b), len(b[0])
    return [
        [sum(a[i][k] * b[k][j] for k in range(inner)) for j in range(cols)]
        for i in range(rows)
    ]


def _mat_add(a: list[list[float]], b: list[list[float]]) -> list[list[float]]:
    return [[a[i][j] + b[i][j] for j in range(len(a[0]))] for i in range(len(a))]


def _mat_transpose(a: list[list[float]]) -> list[list[float]]:
    return [list(row) for row in zip(*a)]


def _inv2(m: list[list[float]]) -> list[list[float]] | None:
    det = m[0][0] * m[1][1] - m[0][1] * m[1][0]
    if abs(det) < 1e-12:
        return None
    return [
        [m[1][1] / det, -m[0][1] / det],
        [-m[1][0] / det, m[0][0] / det],
    ]


@dataclass
class _TemporalFilter:
    """单个会话的 CV-EKF 状态：state=[x,y,vx,vy]，cov 为 4×4 协方差。"""

    state: list[float]
    cov: list[list[float]]
    last_t: float
    rejects: int = 0
    #: 采样间隔 EMA（秒）；用于识别「数据断档」并重置，避免跨断档外推。
    dt_ema: float | None = None


_TEMPORAL_STORE: "OrderedDict[str, _TemporalFilter]" = OrderedDict()
_TEMPORAL_LOCK = threading.Lock()


def reset_temporal_state() -> None:
    """清空时序滤波状态（测试/多进程换库时调用）。"""
    with _TEMPORAL_LOCK:
        _TEMPORAL_STORE.clear()


def _temporal_evict(now: float) -> None:
    expired = [key for key, item in _TEMPORAL_STORE.items() if now - item.last_t > TEMPORAL_TTL_S]
    for key in expired:
        _TEMPORAL_STORE.pop(key, None)
    while len(_TEMPORAL_STORE) > TEMPORAL_MAX_SESSIONS:
        _TEMPORAL_STORE.popitem(last=False)


def _temporal_init(estimate: LocationEstimate, sigma: float, now: float) -> _TemporalFilter:
    cov = [[0.0] * 4 for _ in range(4)]
    cov[0][0] = cov[1][1] = sigma ** 2
    cov[2][2] = cov[3][3] = TEMPORAL_VEL_VAR0
    return _TemporalFilter(
        state=[estimate.x, estimate.y, 0.0, 0.0],
        cov=cov,
        last_t=now,
    )


def _temporal_predict(item: _TemporalFilter, dt: float) -> tuple[list[float], list[list[float]]]:
    transition = _identity(4)
    transition[0][2] = dt
    transition[1][3] = dt
    state = [
        item.state[0] + item.state[2] * dt,
        item.state[1] + item.state[3] * dt,
        item.state[2],
        item.state[3],
    ]
    q = TEMPORAL_ACCEL_NOISE ** 2
    dt2, dt3, dt4 = dt * dt, dt * dt * dt, dt * dt * dt * dt
    noise = [
        [q * dt4 / 4, 0.0, q * dt3 / 2, 0.0],
        [0.0, q * dt4 / 4, 0.0, q * dt3 / 2],
        [q * dt3 / 2, 0.0, q * dt2, 0.0],
        [0.0, q * dt3 / 2, 0.0, q * dt2],
    ]
    cov = _mat_add(
        _mat_mul(_mat_mul(transition, item.cov), _mat_transpose(transition)),
        noise,
    )
    return state, cov


def _measurement_sigma(estimate: LocationEstimate) -> float:
    if estimate.residual_m is not None:
        return max(1.0, float(estimate.residual_m))
    return max(1.0, 2.0 * (1.0 - estimate.confidence))


def _filtered_estimate(
    estimate: LocationEstimate,
    x: float,
    y: float,
    *,
    quality: LocationQuality,
    confidence: float,
) -> LocationEstimate:
    return LocationEstimate(
        x=round(x, 3),
        y=round(y, 3),
        floor_id=estimate.floor_id,
        quality=quality,
        confidence=round(max(0.0, min(1.0, confidence)), 3),
        ignored_beacon_ids=estimate.ignored_beacon_ids,
        used_beacon_count=estimate.used_beacon_count,
        excluded_counts=dict(estimate.excluded_counts),
        residual_m=estimate.residual_m,
        failure_reason=None,
        residual_db=estimate.residual_db,
    )


def apply_temporal_filter(
    session_key: str,
    estimate: LocationEstimate,
    timestamp_s: float | None,
) -> LocationEstimate:
    """CV-EKF 平滑：新息马氏门控拒绝突跳，连续拒绝后重置（应对真实重定位）。"""
    if timestamp_s is None or not _is_usable(estimate):
        return estimate
    with _TEMPORAL_LOCK:
        now = float(timestamp_s)
        sigma = _measurement_sigma(estimate)
        item = _TEMPORAL_STORE.get(session_key)
        # 断档判定：间隔显著大于常规采样间隔时，旧速度不再可信，直接以观测重建。
        gap_limit = (
            max(1.5, 1.5 * item.dt_ema)
            if item is not None and item.dt_ema
            else TEMPORAL_MAX_GAP_S
        )
        if (
            item is None
            or now <= item.last_t
            or now - item.last_t > gap_limit
        ):
            _TEMPORAL_STORE[session_key] = _temporal_init(estimate, sigma, now)
            _TEMPORAL_STORE.move_to_end(session_key)
            _temporal_evict(now)
            return estimate

        dt = now - item.last_t
        state, cov = _temporal_predict(item, dt)
        innovation = [estimate.x - state[0], estimate.y - state[1]]
        s = [
            [cov[0][0] + sigma * sigma, cov[0][1]],
            [cov[1][0], cov[1][1] + sigma * sigma],
        ]
        s_inv = _inv2(s)
        if s_inv is None:  # 数值异常：直接以观测重建
            _TEMPORAL_STORE[session_key] = _temporal_init(estimate, sigma, now)
            return estimate
        d2 = (
            innovation[0] * (s_inv[0][0] * innovation[0] + s_inv[0][1] * innovation[1])
            + innovation[1] * (s_inv[1][0] * innovation[0] + s_inv[1][1] * innovation[1])
        )

        if d2 > TEMPORAL_GATE_CHI2:
            item.rejects += 1
            item.state = state
            item.cov = cov
            item.last_t = now
            _TEMPORAL_STORE.move_to_end(session_key)
            if item.rejects >= TEMPORAL_MAX_REJECTS:
                # 连续拒绝：判定为真实跳变/重定位，重置到当前测量。
                _TEMPORAL_STORE[session_key] = _temporal_init(estimate, sigma, now)
                return estimate
            return _filtered_estimate(
                estimate,
                state[0],
                state[1],
                quality=LocationQuality.DEGRADED,
                confidence=min(estimate.confidence, TEMPORAL_PREDICTION_CONFIDENCE),
            )

        # 标准卡尔曼更新：K = P Hᵀ S⁻¹（H 仅取前两维）。
        gain = [
            [
                cov[i][0] * s_inv[0][j] + cov[i][1] * s_inv[1][j]
                for j in range(2)
            ]
            for i in range(4)
        ]
        new_state = [
            state[i] + gain[i][0] * innovation[0] + gain[i][1] * innovation[1]
            for i in range(4)
        ]
        speed = math.hypot(new_state[2], new_state[3])
        if speed > TEMPORAL_MAX_SPEED_MPS:
            scale = TEMPORAL_MAX_SPEED_MPS / speed
            new_state[2] *= scale
            new_state[3] *= scale
        new_cov = [
            [
                cov[i][j] - gain[i][0] * cov[0][j] - gain[i][1] * cov[1][j]
                for j in range(4)
            ]
            for i in range(4)
        ]
        item.state = new_state
        item.cov = new_cov
        item.last_t = now
        item.rejects = 0
        item.dt_ema = (
            dt if item.dt_ema is None
            else (1.0 - TEMPORAL_DT_EMA_ALPHA) * item.dt_ema + TEMPORAL_DT_EMA_ALPHA * dt
        )
        _TEMPORAL_STORE.move_to_end(session_key)
        return _filtered_estimate(
            estimate,
            new_state[0],
            new_state[1],
            quality=estimate.quality,
            confidence=estimate.confidence,
        )


def _range_sigma_m(distance: float, sigma_db: float | None, path_loss_n: float) -> float:
    """测距标准差：有逐信标 σ_b 时按对数模型换算，否则沿用 0.35·d。"""
    if sigma_db is None or sigma_db <= 0:
        return max(RANGE_SIGMA_FLOOR_M, RANGE_SIGMA_REL * distance)
    return max(
        RANGE_SIGMA_FLOOR_M,
        math.log(10.0) / 10.0 * distance * sigma_db / max(path_loss_n, 0.5),
    )


def solve_2d_fixed_z(
    pkg: MapPackage,
    observations: list[BeaconInput],
    floor_id: str,
    params: LocationParams,
    *,
    calibration: RadioCalibration | None = None,
    z: float = FIXED_Z_M,
    beacon_bias_db: dict[str, float] | None = None,
) -> tuple[float, float, float] | None:
    """P1：固定 z 的二维加权高斯-牛顿解算，返回 (x, y, 斜距残差 RMS)。

    与既有解算同口径筛选信标（同层、有安装高度、最大斜距门控），但 z 固定为手机
    高度，避免共面信标导致的 z 弱可辨识；权重优先使用逐信标 σ_b，缺失时用 0.35·d。
    `beacon_bias_db` 非空时先从观测 RSSI 扣除逐信标 bias（P0-3 已扣过则不再传）。
    """
    catalog = {b.beaconId: b for b in pkg.beacons}
    strongest: dict[str, BeaconInput] = {}
    for obs in observations:
        current = strongest.get(obs.beacon_id)
        if current is None or obs.rssi > current.rssi:
            strongest[obs.beacon_id] = obs

    candidates: list[tuple[object, float, float | None]] = []
    for beacon_id, obs in strongest.items():
        beacon = catalog.get(beacon_id)
        if beacon is None or beacon.floorId != floor_id or beacon.installHeightM is None:
            continue
        sigma_db = None
        if calibration is not None and beacon.major is not None and beacon.minor is not None:
            item = calibration.per_beacon.get(f"{int(beacon.major)}:{int(beacon.minor)}")
            if item is not None and item.calibrated:
                sigma_db = item.sigma_db
        candidates.append(
            (beacon, rssi_to_distance(obs.rssi - (beacon_bias_db or {}).get(beacon_id, 0.0), params), sigma_db)
        )
    if len(candidates) < 3:
        return None
    near = [item for item in candidates if item[1] <= MAX_RANGE_M]
    chosen = near if len(near) >= 3 else candidates

    anchors = [(float(b.x), float(b.y), float(b.installHeightM)) for b, _d, _s in chosen]
    ranges = [d for _b, d, _s in chosen]
    sigmas = [_range_sigma_m(d, s, params.path_loss_n) for _b, d, s in chosen]
    sigma_min = min(sigmas)
    weights = [(sigma_min / sigma) ** 2 for sigma in sigmas]

    count = len(anchors)
    px = sum(a[0] for a in anchors) / count
    py = sum(a[1] for a in anchors) / count
    converged = False
    for _ in range(FIXED_Z_MAX_ITERATIONS):
        normal = [[0.0, 0.0], [0.0, 0.0]]
        grad = [0.0, 0.0]
        for (bx, by, bz), distance, weight in zip(anchors, ranges, weights):
            vx, vy, vz = px - bx, py - by, z - bz
            norm = math.sqrt(vx * vx + vy * vy + vz * vz)
            if norm < 1e-6:
                continue
            ux, uy = vx / norm, vy / norm
            residual = norm - distance
            grad[0] += weight * ux * residual
            grad[1] += weight * uy * residual
            normal[0][0] += weight * ux * ux
            normal[0][1] += weight * ux * uy
            normal[1][0] += weight * uy * ux
            normal[1][1] += weight * uy * uy
        det = normal[0][0] * normal[1][1] - normal[0][1] * normal[1][0]
        if det < 1e-6:  # 平面几何退化（信标近似共线）
            return None
        step_x = (normal[1][1] * -grad[0] - normal[0][1] * -grad[1]) / det
        step_y = (normal[0][0] * -grad[1] - normal[1][0] * -grad[0]) / det
        step_norm = math.hypot(step_x, step_y)
        if step_norm > FIXED_Z_MAX_STEP_M:
            scale = FIXED_Z_MAX_STEP_M / step_norm
            step_x *= scale
            step_y *= scale
            step_norm = FIXED_Z_MAX_STEP_M
        px += step_x
        py += step_y
        if step_norm < FIXED_Z_STEP_TOLERANCE_M:
            converged = True
            break
    if not converged:
        return None
    residuals = [
        math.sqrt((px - ax) ** 2 + (py - ay) ** 2 + (z - az) ** 2) - distance
        for (ax, ay, az), distance in zip(anchors, ranges)
    ]
    rms = math.sqrt(sum(value * value for value in residuals) / len(residuals))
    return (px, py, rms)


def _point_in_ring(ring: list, x: float, y: float) -> bool:
    if not isinstance(ring, list) or len(ring) < 3:
        return False
    inside = False
    for first, second in zip(ring, ring[1:] + ring[:1]):
        ax, ay = first[:2]
        bx, by = second[:2]
        if (ay > y) != (by > y) and x < ax + (y - ay) * (bx - ax) / (by - ay):
            inside = not inside
    return inside


def _orientation(a: tuple[float, float], b: tuple[float, float], c: tuple[float, float]) -> float:
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _segments_cross(
    p1: tuple[float, float],
    p2: tuple[float, float],
    p3: tuple[float, float],
    p4: tuple[float, float],
) -> bool:
    d1 = _orientation(p3, p4, p1)
    d2 = _orientation(p3, p4, p2)
    d3 = _orientation(p1, p2, p3)
    d4 = _orientation(p1, p2, p4)
    return ((d1 > 0 > d2) or (d1 < 0 < d2)) and ((d3 > 0 > d4) or (d3 < 0 < d4))


def _intersection_point(
    p1: tuple[float, float],
    p2: tuple[float, float],
    p3: tuple[float, float],
    p4: tuple[float, float],
) -> tuple[float, float] | None:
    denominator = (p1[0] - p2[0]) * (p3[1] - p4[1]) - (p1[1] - p2[1]) * (p3[0] - p4[0])
    if abs(denominator) < 1e-12:
        return None
    t = (
        (p1[0] - p3[0]) * (p3[1] - p4[1]) - (p1[1] - p3[1]) * (p3[0] - p4[0])
    ) / denominator
    return (p1[0] + t * (p2[0] - p1[0]), p1[1] + t * (p2[1] - p1[1]))


def _enclosed_rooms(pkg: MapPackage, floor_id: str) -> list[tuple[str, list]]:
    """封闭房间（public/accessible=false）：docs/36 §9 认定其间隔墙几何可靠。"""
    floor = pkg.floors.get(floor_id)
    if floor is None:
        return []
    rooms = (floor.geometry.model_extra or {}).get("rooms")
    if not isinstance(rooms, list):
        return []
    result: list[tuple[str, list]] = []
    for feature in rooms:
        if not isinstance(feature, dict):
            continue
        properties = feature.get("properties") or {}
        if not isinstance(properties, dict):
            continue
        if properties.get("public") is not False and properties.get("accessible") is not False:
            continue
        geometry = feature.get("geometry") or {}
        rings = geometry.get("coordinates")
        if geometry.get("type") != "Polygon" or not isinstance(rings, list) or not rings:
            continue
        room_id = properties.get("roomId") or feature.get("id") or ""
        result.append((str(room_id), rings[0]))
    return result


def _wall_lines(pkg: MapPackage, floor_id: str) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    floor = pkg.floors.get(floor_id)
    if floor is None:
        return []
    lines: list[tuple[tuple[float, float], tuple[float, float]]] = []
    for wall in floor.geometry.walls:
        coords = wall.geometry.coordinates
        for index in range(len(coords) - 1):
            lines.append(
                (
                    (float(coords[index][0]), float(coords[index][1])),
                    (float(coords[index + 1][0]), float(coords[index + 1][1])),
                )
            )
    return lines


def _snap_to_node(pkg: MapPackage, floor_id: str, point: tuple[float, float]) -> tuple[float, float] | None:
    floor = pkg.floors.get(floor_id)
    if floor is None:
        return None
    best: tuple[float, float] | None = None
    best_distance = WALL_SNAP_NODE_M
    for node in floor.topology.nodes:
        distance = math.hypot(node.coordinates[0] - point[0], node.coordinates[1] - point[1])
        if distance < best_distance:
            best_distance = distance
            best = (float(node.coordinates[0]), float(node.coordinates[1]))
    return best


def apply_wall_constraint(
    pkg: MapPackage,
    estimate: LocationEstimate,
    previous: tuple[float, float] | None,
) -> LocationEstimate:
    """P1 墙体约束：仅当上一位置与当前位置分属不同**封闭房间**且连线穿墙时钳制。

    走廊/大厅/前室包络几何可靠性低（docs/36 §9），不在此做硬约束。
    """
    if previous is None or not _is_usable(estimate) or estimate.floor_id is None:
        return estimate
    floor_id = estimate.floor_id
    rooms = _enclosed_rooms(pkg, floor_id)
    if not rooms:
        return estimate
    start = previous
    end = (estimate.x, estimate.y)
    room_start = next((room_id for room_id, ring in rooms if _point_in_ring(ring, *start)), None)
    room_end = next((room_id for room_id, ring in rooms if _point_in_ring(ring, *end)), None)
    if room_start is None or room_end is None or room_start == room_end:
        return estimate

    hits: list[tuple[float, float]] = []
    for wall_start, wall_end in _wall_lines(pkg, floor_id):
        if _segments_cross(start, end, wall_start, wall_end):
            point = _intersection_point(start, end, wall_start, wall_end)
            if point is not None:
                hits.append(point)
    if not hits:
        return estimate

    hit = min(hits, key=lambda point: math.hypot(point[0] - start[0], point[1] - start[1]))
    dx, dy = hit[0] - start[0], hit[1] - start[1]
    span = math.hypot(dx, dy)
    if span > 1e-6:
        ratio = max(0.0, (span - WALL_BACKOFF_M) / span)
        clamped = (start[0] + dx * ratio, start[1] + dy * ratio)
    else:
        clamped = start
    snapped = _snap_to_node(pkg, floor_id, clamped)
    x, y = snapped if snapped is not None else clamped
    return LocationEstimate(
        x=round(x, 3),
        y=round(y, 3),
        floor_id=floor_id,
        quality=LocationQuality.DEGRADED,
        confidence=round(min(estimate.confidence, WALL_CLAMP_CONFIDENCE), 3),
        ignored_beacon_ids=estimate.ignored_beacon_ids,
        used_beacon_count=estimate.used_beacon_count,
        excluded_counts=dict(estimate.excluded_counts),
        residual_m=estimate.residual_m,
        failure_reason=None,
        residual_db=estimate.residual_db,
    )


_POSITION_STORE: "OrderedDict[str, tuple[float, float, float]]" = OrderedDict()
_POSITION_LOCK = threading.Lock()


def reset_position_state() -> None:
    """清空穿墙判定用的历史位置缓存（测试/换场时调用）。"""
    with _POSITION_LOCK:
        _POSITION_STORE.clear()


def _recall_position(key: str, now: float | None) -> tuple[float, float] | None:
    if now is None:
        return None
    with _POSITION_LOCK:
        item = _POSITION_STORE.get(key)
        if item is None or now - item[2] > WALL_PREV_MAX_AGE_S or now < item[2]:
            _POSITION_STORE.pop(key, None)
            return None
        return (item[0], item[1])


def _remember_position(key: str, x: float, y: float, now: float | None) -> None:
    if now is None:
        return
    with _POSITION_LOCK:
        _POSITION_STORE[key] = (x, y, now)
        _POSITION_STORE.move_to_end(key)
        while len(_POSITION_STORE) > POSITION_STORE_MAX:
            _POSITION_STORE.popitem(last=False)


def estimate_advanced(
    pkg: MapPackage,
    observations: list[BeaconInput],
    floor_hint: str | None,
    params: LocationParams = LocationParams(),
    *,
    robust_rssi: bool = False,
    options: AdvancedOptions | None = None,
    db=None,
    site_id: str | None = None,
    fingerprint_rows: list[FingerprintRow] | None = None,
    fingerprint_orientation: str | None = None,
    timestamp_s: float | None = None,
    radio_calibration: RadioCalibration | None = None,
) -> AdvancedEstimate:
    """优化链路编排入口：先取既有解算，再按子开关逐项增强。

    - P0-1 关闭（或库为空/无匹配）：与旧链路同解；
    - P0-2 需要 `session_key` 隔离会话状态，并按 `timestamp_s` 推算步长；
    - P0-3 在解算前替换 A/n 并扣除逐信标 bias（指纹匹配仍用原始观测）；
    - `per_beacon_calib` 把逐信标 bias/σ 注入基础三点解算；与 P0-3 同开时
      只补 σ 权重，不再重复扣 bias（P0-3 已从观测中扣过）；
    - `fingerprint_rows` / `radio_calibration` 供回放注入，生产环境分别由 db 与文件读取；
    - `fingerprint_orientation` 非空时 P0-1 使用该朝向的扇区向量（方向模式）。
    """
    options = options or AdvancedOptions()
    solve_params = params
    solve_observations = observations
    if options.p03_calib and radio_calibration is not None:
        solve_params, solve_observations = apply_radio_calibration(
            pkg, observations, params, radio_calibration
        )
    solve_bias: dict[str, float] | None = None
    solve_sigma: dict[str, float] | None = None
    if options.per_beacon_calib and radio_calibration is not None:
        primitives_bias, primitives_sigma = per_beacon_primitives(pkg, radio_calibration)
        solve_bias = primitives_bias or None
        solve_sigma = primitives_sigma or None
        if options.p03_calib:
            # P0-3 已从观测 RSSI 扣过 bias，避免重复扣减。
            solve_bias = None
    base = estimate_location(
        pkg=pkg,
        observations=solve_observations,
        floor_hint=floor_hint,
        params=solve_params,
        robust_rssi=robust_rssi,
        beacon_bias_db=solve_bias,
        beacon_sigma_db=solve_sigma,
        optimal_trio=options.optimal_trio,
    )
    if options.p1_fixed_z and base.floor_id is not None:
        fixed = solve_2d_fixed_z(
            pkg,
            solve_observations,
            base.floor_id,
            solve_params,
            calibration=radio_calibration if (options.p03_calib or options.per_beacon_calib) else None,
            beacon_bias_db=solve_bias,
        )
        if fixed is not None:
            fixed_x, fixed_y, fixed_rms = fixed
            fixed_quality: LocationQuality | None = None
            if fixed_rms <= solve_params.residual_reliable_m:
                fixed_quality = LocationQuality.RELIABLE
            elif fixed_rms <= solve_params.residual_degraded_m:
                fixed_quality = LocationQuality.DEGRADED
            if fixed_quality is not None:
                base = LocationEstimate(
                    x=round(fixed_x, 3),
                    y=round(fixed_y, 3),
                    floor_id=base.floor_id,
                    quality=fixed_quality,
                    confidence=round(max(0.0, min(1.0, 1.0 - fixed_rms / 10.0)), 3),
                    ignored_beacon_ids=base.ignored_beacon_ids,
                    used_beacon_count=base.used_beacon_count,
                    excluded_counts=dict(base.excluded_counts),
                    residual_m=fixed_rms,
                    failure_reason=None,
                    residual_db=base.residual_db,
                )
    fallback_reason: str | None = None
    estimate = base
    fp_fusion: FingerprintFusion | None = None
    if options.p01_knn:
        rows = fingerprint_rows
        if rows is None and db is not None:
            rows = load_fingerprint_rows(
                db,
                site_id=site_id or DEFAULT_SITE_ID,
                floor_id=floor_hint,
                orientation=fingerprint_orientation,
            )
        if not rows:
            fallback_reason = "fingerprint_unavailable"
        else:
            live = build_live_vector(pkg, observations)
            fp = fuse_fingerprint_knn(live, rows)
            if fp is None:
                fallback_reason = "fingerprint_no_match"
            else:
                fp_fusion = fp
                estimate = fuse_with_trilateration(base, fp)
    if options.p02_temporal and options.session_key:
        session = f"{options.session_key}:{estimate.floor_id or floor_hint or ''}"
        estimate = apply_temporal_filter(session, estimate, timestamp_s)
    if options.p1_wall and options.session_key and estimate.floor_id is not None:
        position_key = f"{options.session_key}:{estimate.floor_id}"
        previous = _recall_position(position_key, timestamp_s)
        if previous is not None:
            estimate = apply_wall_constraint(pkg, estimate, previous)
        if estimate.x is not None and estimate.y is not None:
            _remember_position(position_key, estimate.x, estimate.y, timestamp_s)
    params_version = solve_params.params_version
    if solve_bias is not None or solve_sigma is not None:
        # 逐信标参数参与解算时在参数版本上留痕，便于线上/回放追溯。
        params_version = f"{params_version}+pbcal"
    return AdvancedEstimate(
        estimate=estimate,
        fallback_reason=fallback_reason,
        fingerprint=fp_fusion,
        params_version=params_version,
    )
