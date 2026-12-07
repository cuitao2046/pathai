# -*- coding: utf-8 -*-
"""第一阶段 BLE 三点定位解算（REQ-LOCATION，spec 0.3.3 三维联合解算）。

- 只使用地图包信标目录内、与目标楼层一致的信标；未知/跨层信标进 ignoredBeaconIds；
  缺少 installHeightM 的信标视为部署数据错误，同样不参与解算（fail-safe，spec 0.3.1）；
- RSSI→距离：对数路径损耗模型 d = 10^((RSSI@1m - rssi) / (10·n))，n=2 为工程初始值；
  RSSI@1m 取部署档位推算的占位值（-71 dBm），**不使用**信标 txPower（docs/28 §1）；
- 距离解释为信标与手机之间的**空间斜距**：预测距离
  sqrt((x-x_i)^2 + (y-y_i)^2 + (z-z_i)^2)。信标 z_i 取自地图包 installHeightM
  （现行统一 2.5 m），手机位置 (x,y,z) **三个分量同时作为未知量**参与高斯-牛顿解算；
- 现场 61 枚信标共面（同一安装高度），仅凭斜距无法唯一确定 z（设计矩阵近秩亏），
  故对 z 施加手持高度先验（PHONE_HEIGHT_M ± Z_PRIOR_SIGMA_M，MAP 形式的软约束）：
  z 是待估未知量而非固定常数，由斜距数据在物理先验附近自行确定；
- 正规方程 3×3 手工高斯消元求解，不引入 numpy；
- 残差→quality/confidence 映射与阈值均为工程初始值，须经现场标定后冻结（docs/24 §12）。
- 逐信标无线电参数（bias/σ）由调用方以 primitives 注入（ON/OFF 由开关控制），
  本模块不反向依赖优化链路；未注入时解算行为与原链路逐位一致。
"""
from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from itertools import combinations

from pathai_backend.map_package.schema import BeaconEntry, MapPackage
from pathai_backend.schemas.common import LocationQuality

#: 工程初始值（现场标定后冻结）。
PATH_LOSS_EXPONENT = 2.0
#: 1m 参考 RSSI（iBeacon measured power）。**不是**发射功率：
#: 部署档位为 E5 3 档 -12 dBm（厂商标称覆盖半径约 15 m），按 0 dBm 档典型
#: measured power -59 dBm 随功率下降 12 dB 推算得 -71 dBm；15 m 处约 -94.5 dBm，
#: 与 nRF52 灵敏度（约 -96 dBm）自洽。仍属估算占位，须按 docs/28 现场标定后冻结。
RSSI_AT_1M_DBM = -71.0
RESIDUAL_RELIABLE_M = 1.5
RESIDUAL_DEGRADED_M = 4.0
#: 手机参考高度（米，所在楼层地面以上）：成人手持手机的工程参考（spec 0.3.1 决策 13，
#: 2026-11-01 用户确认）。三维解算中作为 z 的先验中心，而非固定值。
PHONE_HEIGHT_M = 1.2
#: z 先验标准差（米）：信标同层共面时斜距无法唯一确定 z，须以手持高度软约束
#: （MAP/高斯-牛顿正规方程追加一行 (0,0,1) 观测，spec 0.3.3 决策 15）。
#: 0.5 m 由蒙特卡洛探针确定（σ_prior 0.05–1.0 m 区间内误差平台，取中段）。
Z_PRIOR_SIGMA_M = 0.5
#: 测距相对标准差：对数模型下 σ_d ≈ RANGE_SIGMA_REL × d（现场 ±3 dB 抖动对应
#: 约 34%）。最小二乘按 1/σ_d² 加权，远场观测不再与近场等权。
RANGE_SIGMA_REL = 0.35
#: 加权时的最小距离（米）：避免 1 m 内观测权重发散。
_MIN_WEIGHT_DISTANCE_M = 1.0
#: 观测门控上限（米）：超过该斜距的观测不参与解算与残差。远场单次误差 ≥35%，
#: 且穿墙/多径不可控；按现值 A=-66 / n=2.37 约对应 RSSI ≤ -90.5 dBm。
MAX_RANGE_M = 12.0
# 实验版门槛，使用 dB 域留出走测验证后再调整。
ROBUST_RSSI_VERSION = "location-rssi-robust-0.1"
_RSSI_HUBER_DELTA_DB = 2.5
#: inlier 门限。实测放到 6 dB 会把单枚异常强信标吸收进拟合、离群剔除失效，
#: 故保持 4 dB；现场「3/6 inlier 被判无法定位」的问题改由下方「只按 inlier 数量判定」解决。
_RSSI_INLIER_LIMIT_DB = 4.0
_RSSI_RELIABLE_RMS_DB = 3.0
_RSSI_MAX_GDOP = 6.0
_RSSI_RANGE_FLOOR_M = 0.1
_RSSI_MAX_SEED_EXCLUSIONS = 3
#: 高斯-牛顿迭代上限与收敛判据（步长，米）。
_GN_MAX_ITERATIONS = 20
_GN_STEP_TOLERANCE_M = 1e-4
#: 单次迭代步长上限（米）：防止病态几何下解跳飞。
_GN_MAX_STEP_M = 20.0
#: 正规方程列主元相对下限：信标近似共线时几何退化，判为 lost。
_MIN_DETERMINANT = 1e-6
#: 最少同层可用信标数（三点定位）；不足时不回退 2D，直接判 lost（spec 0.3.1）。
MIN_BEACONS_FOR_TRILATERATION = 3
#: 几何最优三枚的评估阈值（与覆盖评估/交互图同源：GDOP ≤ 3、边外 ≤ 1.5 m）。
TRI_GDOP_MAX = 3.0
TRI_OUT_DIST_MAX_M = 1.5


@dataclass(frozen=True)
class LocationParams:
    """解算参数（docs/28 §5.4）：由服务端配置注入，随 paramsVersion 追溯。"""

    rssi_at_1m: float = RSSI_AT_1M_DBM
    path_loss_n: float = PATH_LOSS_EXPONENT
    residual_reliable_m: float = RESIDUAL_RELIABLE_M
    residual_degraded_m: float = RESIDUAL_DEGRADED_M
    params_version: str = "unset"


DEFAULT_LOCATION_PARAMS = LocationParams()


@dataclass(frozen=True)
class BeaconInput:
    beacon_id: str
    rssi: int


_Point3 = tuple[float, float, float]


@dataclass(frozen=True)
class _Candidate:
    """参与解算的一条观测。

    `rssi` 为扣除逐信标 bias 后的有效值；`reliability` 为逐信标 σ 换算的
    相对可靠度乘子（无标定时恒为 1，权重与原链路逐位一致）。
    """

    obs: BeaconInput
    anchor: _Point3
    distance: float
    rssi: float
    reliability: float = 1.0


@dataclass(frozen=True)
class LocationEstimate:
    x: float | None
    y: float | None
    floor_id: str | None
    quality: LocationQuality
    confidence: float
    ignored_beacon_ids: tuple[str, ...]
    used_beacon_count: int
    excluded_counts: dict[str, int]
    residual_m: float | None = None
    failure_reason: str | None = None
    residual_db: float | None = None


def rssi_to_distance(rssi: int, params: LocationParams = DEFAULT_LOCATION_PARAMS) -> float:
    """对数路径损耗模型：d = 10^((RSSI@1m − rssi) / (10·n))。

    RSSI@1m 取自配置（measured power），**不得**使用设备发射功率 txPower
    （txPower 仅描述广播功率，与距离不是同一量纲；docs/28 §1）。
    """
    return 10.0 ** ((params.rssi_at_1m - rssi) / (10.0 * params.path_loss_n))


def _dedupe_strongest(observations: list[BeaconInput]) -> list[BeaconInput]:
    """同一信标多条观测时保留 RSSI 最强（数值最大）的一条。"""
    best: dict[str, BeaconInput] = {}
    for obs in observations:
        current = best.get(obs.beacon_id)
        if current is None or obs.rssi > current.rssi:
            best[obs.beacon_id] = obs
    return list(best.values())


def _select_floor(
    pkg: MapPackage,
    floor_hint: str | None,
    known: list[tuple[BeaconInput, BeaconEntry]],
) -> str | None:
    if floor_hint is not None:
        return floor_hint if floor_hint in pkg.floors else None
    stats: dict[str, tuple[int, float]] = {}  # floorId → (观测数, RSSI 累计)
    for obs, beacon in known:
        count, total = stats.get(beacon.floorId, (0, 0.0))
        stats[beacon.floorId] = (count + 1, total + obs.rssi)
    if not stats:
        return None
    # 多数信标所在楼层；并列取平均 RSSI 更强者（RSSI 越大越近）
    return max(stats.items(), key=lambda kv: (kv[1][0], kv[1][1] / kv[1][0]))[0]


def _solve3(matrix: list[list[float]], rhs: list[float]) -> list[float] | None:
    """3×3 线性方程组：列主元高斯消元（纯 Python，不引入 numpy）。

    主元绝对值低于 `_MIN_DETERMINANT` 视为几何退化，返回 None。
    """
    m = [row[:] + [value] for row, value in zip(matrix, rhs)]
    for col in range(3):
        pivot = max(range(col, 3), key=lambda r: abs(m[r][col]))
        if abs(m[pivot][col]) < _MIN_DETERMINANT:
            return None
        if pivot != col:
            m[col], m[pivot] = m[pivot], m[col]
        denom = m[col][col]
        for row in range(col + 1, 3):
            factor = m[row][col] / denom
            if factor == 0.0:
                continue
            for c in range(col, 4):
                m[row][c] -= factor * m[col][c]
    solution = [0.0, 0.0, 0.0]
    for i in (2, 1, 0):
        acc = m[i][3] - sum(m[i][j] * solution[j] for j in range(i + 1, 3))
        solution[i] = acc / m[i][i]
    return solution


def _solve_least_squares(
    anchors: list[tuple[float, float, float]],
    ranges: list[float],
    reliabilities: list[float] | None = None,
) -> tuple[float, float, float] | None:
    """三维联合高斯-牛顿解算 (x, y, z)（spec 0.3.3）。

    anchors 元素为信标真实坐标 (x_i, y_i, z_i)，z_i = installHeightM；
    ranges 为 RSSI 反演的空间斜距。未知量为手机位置 (x, y, z)，观测量为
    ‖p − b_i‖ = d_i，另加一行 z 先验观测 z = PHONE_HEIGHT_M（权重 1/Z_PRIOR_SIGMA_M²）
    以消除同层共面信标带来的 z 不可辨识性——z 仍由数据参与估计，只是被软约束在
    手持高度附近，而非固定常数。

    `reliabilities` 为逐观测相对可靠度乘子（逐信标 σ 标定），缺省时权重与原链路
    完全一致；给出时在原 1/d² 权重上直接相乘，不改变权重尺度与 z 先验的相对强度。

    正规方程 (JᵀWJ)·Δ = −JᵀW·r 为 3×3，手工消元求解。返回 (x, y, z) 米。
    """
    n = len(anchors)
    if n < MIN_BEACONS_FOR_TRILATERATION:
        return None

    # 初值：平面取信标质心，高度取手持先验（避免从远端起跳）
    px = sum(a[0] for a in anchors) / n
    py = sum(a[1] for a in anchors) / n
    pz = PHONE_HEIGHT_M

    w_prior_base = 1.0 / (Z_PRIOR_SIGMA_M * Z_PRIOR_SIGMA_M)
    # 按相对测距误差加权：σ_d ∝ d ⇒ w ∝ 1/d²（12 m 观测权重约为 2 m 的 1/36）。
    # 以最近观测为基准归一化，避免绝对权重量级影响正规方程/退化判据的数值稳定性。
    d_ref = max(min(ranges), _MIN_WEIGHT_DISTANCE_M)
    if reliabilities is None:
        weights = [(d_ref / max(d, _MIN_WEIGHT_DISTANCE_M)) ** 2 for d in ranges]
    else:
        weights = [
            ((d_ref / max(d, _MIN_WEIGHT_DISTANCE_M)) ** 2) * r
            for d, r in zip(ranges, reliabilities)
        ]
    w_prior = w_prior_base * d_ref * d_ref

    for _ in range(_GN_MAX_ITERATIONS):
        normal = [[0.0, 0.0, 0.0] for _ in range(3)]
        grad = [0.0, 0.0, 0.0]
        for (bx, by, bz), d, w_range in zip(anchors, ranges, weights):
            vx, vy, vz = px - bx, py - by, pz - bz
            dist = math.sqrt(vx * vx + vy * vy + vz * vz)
            if dist < 1e-6:
                continue
            unit = (vx / dist, vy / dist, vz / dist)
            residual = dist - d
            for i in range(3):
                grad[i] += w_range * unit[i] * residual
                for j in range(3):
                    normal[i][j] += w_range * unit[i] * unit[j]

        # z 软先验：追加一行 (0, 0, 1)，残差 z − PHONE_HEIGHT_M
        normal[2][2] += w_prior
        grad[2] += w_prior * (pz - PHONE_HEIGHT_M)

        # 平面几何退化（信标近似共线）：z 先验会让 3×3 可逆，须单独判 x/y 块
        if (
            normal[0][0] * normal[1][1] - normal[0][1] * normal[1][0]
            < _MIN_DETERMINANT
        ):
            return None

        step = _solve3(normal, [-g for g in grad])
        if step is None:
            return None

        step_norm = math.sqrt(sum(s * s for s in step))
        if step_norm > _GN_MAX_STEP_M:
            scale = _GN_MAX_STEP_M / step_norm
            step = [s * scale for s in step]
        px += step[0]
        py += step[1]
        pz += step[2]
        if step_norm < _GN_STEP_TOLERANCE_M:
            break

    return (px, py, pz)


def _residual_rms(
    point: tuple[float, float, float],
    anchors: list[tuple[float, float, float]],
    ranges: list[float],
) -> float:
    """斜距残差 RMS：预测空间斜距与 RSSI 反演斜距之差。"""
    px, py, pz = point
    residuals = [
        math.sqrt((px - ax) ** 2 + (py - ay) ** 2 + (pz - az) ** 2) - d
        for (ax, ay, az), d in zip(anchors, ranges)
    ]
    return math.sqrt(sum(r * r for r in residuals) / len(residuals))


def _gdop_2d(target: tuple[float, float], trio: list[tuple[float, float]]) -> float:
    """平面 GDOP：σ_位置/σ_测距 的放大倍数；三信标共线时返回 inf。"""
    rows: list[tuple[float, float]] = []
    for bx, by in trio:
        dx, dy = bx - target[0], by - target[1]
        dist = math.hypot(dx, dy)
        if dist < 1e-9:
            return math.inf
        rows.append((dx / dist, dy / dist))
    a = sum(u * u for u, _ in rows)
    b = sum(u * v for u, v in rows)
    c = sum(v * v for _, v in rows)
    det = a * c - b * b
    if det <= 1e-12:
        return math.inf
    return math.sqrt((a + c) / det)


def _point_segment_distance(
    p: tuple[float, float], a: tuple[float, float], b: tuple[float, float]
) -> float:
    vx, vy = b[0] - a[0], b[1] - a[1]
    length_sq = vx * vx + vy * vy
    if length_sq < 1e-12:
        return math.hypot(p[0] - a[0], p[1] - a[1])
    t = ((p[0] - a[0]) * vx + (p[1] - a[1]) * vy) / length_sq
    t = max(0.0, min(1.0, t))
    return math.hypot(p[0] - (a[0] + t * vx), p[1] - (a[1] + t * vy))


def _out_triangle_distance(
    target: tuple[float, float], trio: list[tuple[float, float]]
) -> float:
    """目标到三信标三角形的最近边距离；落在三角形内时为 0。"""
    a, b, c = trio

    def cross(
        p: tuple[float, float], q: tuple[float, float], r: tuple[float, float]
    ) -> float:
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])

    d1, d2, d3 = cross(a, b, target), cross(b, c, target), cross(c, a, target)
    has_neg = d1 < -1e-9 or d2 < -1e-9 or d3 < -1e-9
    has_pos = d1 > 1e-9 or d2 > 1e-9 or d3 > 1e-9
    if not (has_neg and has_pos):
        return 0.0
    return min(
        _point_segment_distance(target, a, b),
        _point_segment_distance(target, b, c),
        _point_segment_distance(target, c, a),
    )


def _pick_optimal_trio(
    target: tuple[float, float], anchors: list[tuple[float, float, float]]
) -> list[int] | None:
    """在可用信标中挑几何最优三枚：max(GDOP/3, 边外/1.5) 最小。

    并列时依次比较边外距离、GDOP、组内距离和、索引，保证结果确定。
    """
    best: tuple[tuple[float, float, float, float, tuple[int, ...]], tuple[int, ...]] | None = None
    for idx in combinations(range(len(anchors)), 3):
        trio = [(anchors[i][0], anchors[i][1]) for i in idx]
        gdop = _gdop_2d(target, trio)
        if not math.isfinite(gdop):
            continue
        out_dist = _out_triangle_distance(target, trio)
        sum_dist = sum(
            math.hypot(p[0] - target[0], p[1] - target[1]) for p in trio
        )
        key = (max(gdop / TRI_GDOP_MAX, out_dist / TRI_OUT_DIST_MAX_M), out_dist, gdop, sum_dist, idx)
        if best is None or key < best[0]:
            best = (key, idx)
    return None if best is None else list(best[1])


def _fit_rssi(
    candidates: list[_Candidate],
    params: LocationParams,
) -> _Point3 | None:
    """以截断 Huber 损失拟合全量观测，并用回溯步长保持损失下降。"""
    anchors = [item.anchor for item in candidates]
    ranges = [item.distance for item in candidates]
    reliabilities = [item.reliability for item in candidates]
    # 逐信标 σ 的相对可靠度直接乘在原有距离权重上（无标定时乘子恒为 1）。
    weights = [
        1.0 / (1.0 + (distance / MAX_RANGE_M) ** 2) * item.reliability
        for distance, item in zip(ranges, candidates)
    ]
    slope = 10.0 * params.path_loss_n / math.log(10.0)
    height_weight = 1.0 / Z_PRIOR_SIGMA_M**2

    def evaluate(p: _Point3, *, linearize: bool = False) -> tuple[float, list[list[float]], list[float]]:
        normal = [[0.0] * 3 for _ in range(3)]
        grad = [0.0] * 3
        height_error = p[2] - PHONE_HEIGHT_M
        loss = 0.5 * height_weight * height_error**2
        for item, weight in zip(candidates, weights):
            delta = tuple(value - a for value, a in zip(p, item.anchor))
            squared_range = sum(d * d for d in delta)
            # 平滑限制极短距离的模型梯度，避免靠近信标时数值发散。
            squared_range += _RSSI_RANGE_FLOOR_M**2
            residual = params.rssi_at_1m - 0.5 * slope * math.log(squared_range) - item.rssi
            abs_residual = abs(residual)
            clipped = min(abs_residual, _RSSI_HUBER_DELTA_DB)
            bounded = min(abs_residual, _RSSI_INLIER_LIMIT_DB)
            loss += weight * clipped * (bounded - 0.5 * clipped)
            if linearize and abs_residual <= _RSSI_INLIER_LIMIT_DB:
                robust_weight = weight if abs_residual <= _RSSI_HUBER_DELTA_DB else weight * clipped / abs_residual
                jacobian = [-slope * d / squared_range for d in delta]
                for i in range(3):
                    grad[i] += robust_weight * jacobian[i] * residual
                    for j in range(3):
                        normal[i][j] += robust_weight * jacobian[i] * jacobian[j]
        normal[2][2] += height_weight
        grad[2] += height_weight * height_error
        return loss, normal, grad

    seeds: list[_Point3] = [(
        sum(a[0] for a in anchors) / len(anchors),
        sum(a[1] for a in anchors) / len(anchors),
        PHONE_HEIGHT_M,
    )]
    full = _solve_least_squares(anchors, ranges, reliabilities)
    if full is not None:
        seeds.append(full)
    # 异常强的单枚信标可能把全量测距初值拉偏。只在有冗余观测时尝试少量备选初值，
    # 每个初值仍按全量 RSSI 评分，最终拟合也使用同一组候选。
    if len(candidates) > MIN_BEACONS_FOR_TRILATERATION:
        strongest = sorted(range(len(candidates)), key=lambda i: (ranges[i], candidates[i].obs.beacon_id))
        for i in strongest[:_RSSI_MAX_SEED_EXCLUSIONS]:
            seed = _solve_least_squares(
                anchors[:i] + anchors[i + 1:],
                ranges[:i] + ranges[i + 1:],
                reliabilities[:i] + reliabilities[i + 1:],
            )
            if seed is not None:
                seeds.append(seed)
    for seed in sorted(set(seeds), key=lambda seed: (evaluate(seed)[0], seed)):
        point = seed
        for _ in range(_GN_MAX_ITERATIONS):
            loss, normal, grad = evaluate(point, linearize=True)
            step = _solve3(normal, [-v for v in grad])
            if step is None:
                break
            step_norm = math.hypot(*step)
            if step_norm <= _GN_STEP_TOLERANCE_M:
                return point
            scale = min(1.0, _GN_MAX_STEP_M / step_norm)
            for _ in range(12):
                trial = (
                    point[0] + scale * step[0],
                    point[1] + scale * step[1],
                    point[2] + scale * step[2],
                )
                if evaluate(trial)[0] < loss:
                    point = trial
                    break
                scale /= 2
            else:
                # 截断损失可在当前初值下遇到平台。试下一初值，收敛结果仍须通过质量门槛。
                break
    return None


def _estimate_robust_rssi(
    candidates: list[_Candidate],
    floor_id: str,
    ignored: list[str],
    excluded_counts: dict[str, int],
    params: LocationParams,
) -> LocationEstimate:
    point = _fit_rssi(candidates, params)
    if point is None:
        return LocationEstimate(
            None, None, floor_id, LocationQuality.LOST, 0.0, tuple(sorted(ignored)),
            0, excluded_counts, failure_reason="solver_failed",
        )

    inliers: list[tuple[float, float]] = []
    squared_errors: list[float] = []
    for item in candidates:
        obs, anchor = item.obs, item.anchor
        distance = math.hypot(math.dist(point, anchor), _RSSI_RANGE_FLOOR_M)
        predicted = params.rssi_at_1m - 10.0 * params.path_loss_n * math.log10(distance)
        residual = predicted - item.rssi
        if abs(residual) <= _RSSI_INLIER_LIMIT_DB:
            inliers.append((anchor[0], anchor[1]))
            squared_errors.append(residual**2)
        else:
            ignored.append(obs.beacon_id)
    excluded_counts["rssi_outlier"] = len(candidates) - len(inliers)
    rms_db = math.sqrt(sum(squared_errors) / len(inliers)) if inliers else None

    reason = None
    gdop = math.inf
    # 只按 inlier 绝对数量判定。真实走廊中远场/穿墙观测常被判离群，
    # 若再要求 inlier 过半，会把「3 枚自洽观测」误判为无法定位
    # （现场 2026-11-29 12:48 出现 6 枚 3 inlier、RMS 0.014 dB 仍被拒）。
    if len(inliers) < MIN_BEACONS_FOR_TRILATERATION:
        reason = "insufficient_rssi_inliers"
    else:
        # 共线锚点可能出现镜像解，即使该点的局部 GDOP 有限。
        mean_x = sum(a[0] for a in inliers) / len(inliers)
        mean_y = sum(a[1] for a in inliers) / len(inliers)
        spread_x = sum((x - mean_x)**2 for x, _ in inliers)
        spread_y = sum((y - mean_y)**2 for _, y in inliers)
        covariance = sum((x - mean_x) * (y - mean_y) for x, y in inliers)
        gdop = _gdop_2d(point[:2], [a for a in inliers if math.dist(point[:2], a) > 1e-6])
        if spread_x * spread_y - covariance**2 <= 1e-6 or gdop > _RSSI_MAX_GDOP:
            reason = "weak_rssi_geometry"

    quality = LocationQuality.UNRELIABLE
    confidence = 0.0
    if reason is None and rms_db is not None:
        quality = LocationQuality.DEGRADED
        if rms_db <= _RSSI_RELIABLE_RMS_DB and gdop <= TRI_GDOP_MAX:
            quality = LocationQuality.RELIABLE
        confidence = round((1.0 - rms_db / (2 * _RSSI_INLIER_LIMIT_DB)) * len(inliers) / len(candidates), 3)
    return LocationEstimate(
        x=round(point[0], 3) if reason is None else None,
        y=round(point[1], 3) if reason is None else None,
        floor_id=floor_id,
        quality=quality,
        confidence=confidence,
        ignored_beacon_ids=tuple(sorted(ignored)),
        used_beacon_count=len(inliers),
        excluded_counts=excluded_counts,
        failure_reason=reason,
        residual_db=rms_db,
    )


def _reliability_by_beacon(sigmas: dict[str, float]) -> dict[str, float]:
    """逐信标 σ → 相对可靠度乘子：以本批 σ 中位数为基准 (σ_med/σ_i)²，裁剪到 [0.25, 4]。

    σ 只反映观测抖动，绝对值口径随现场而定，故用同批中位数归一化；
    裁剪防止极小 σ 让单枚信标权重发散。空输入返回空字典（调用方保持原权重）。
    """
    valid = [value for value in sigmas.values() if value > 0]
    if not valid:
        return {}
    median = statistics.median(valid)
    return {
        key: min(4.0, max(0.25, (median / value) ** 2))
        for key, value in sigmas.items()
        if value > 0
    }


def estimate_location(
    pkg: MapPackage,
    observations: list[BeaconInput],
    floor_hint: str | None,
    params: LocationParams = DEFAULT_LOCATION_PARAMS,
    *,
    robust_rssi: bool = False,
    beacon_bias_db: dict[str, float] | None = None,
    beacon_sigma_db: dict[str, float] | None = None,
    optimal_trio: bool | str = "always",
) -> LocationEstimate:
    """三点解算入口。

    `optimal_trio` 三枚策略（布尔值仅为向后兼容：True→always、False→never）：
    - `always`：只用几何最优三枚解算（原行为）；
    - `never`：用全部入选信标解算；
    - `inside`：先按三枚解算，解落在三枚三角形内（边外 ≤1.5 m）才采信，否则退回全解。
      1 m 密网格近场下（每点 5~9 枚），冗余观测用于平均约 3.8 dB 环境噪声，而密集区
      三枚几何更稳；T4 430 段 / T6 32 段实测 inside 在 T4 中位 2.41 m（全解 2.36）、
      T6 中位 1.68 m（纯三枚 1.79、全解 2.17），为两者兼得的口径。

    `beacon_bias_db` / `beacon_sigma_db` 为逐信标无线电标定 primitives
    （beaconId → dB），由调用方按开关注入，避免本模块反向依赖优化链路：
    - bias 先从观测 RSSI 中扣除，再按对数模型换算距离；
    - σ 换算为相对可靠度乘子，乘到原有距离权重上。
    两者缺省（或为空）时，解算行为与原链路逐位一致。
    """
    catalog = {b.beaconId: b for b in pkg.beacons}
    deduped = _dedupe_strongest(observations)
    known = [(obs, catalog[obs.beacon_id]) for obs in deduped if obs.beacon_id in catalog]
    target_floor = _select_floor(pkg, floor_hint, known)
    reliability = _reliability_by_beacon(beacon_sigma_db or {})

    ignored: list[str] = sorted(
        obs.beacon_id for obs in deduped if obs.beacon_id not in catalog
    )
    excluded_counts = {
        "duplicate": len(observations) - len(deduped),
        "unknown": len(ignored),
        "other_floor": 0,
        "missing_height": 0,
        "out_of_range": 0,
    }
    anchors: list[tuple[float, float, float]] = []
    ranges: list[float] = []
    reliabilities: list[float] = []
    candidates: list[_Candidate] = []
    for obs, beacon in known:
        if beacon.floorId != target_floor:
            excluded_counts["other_floor"] += 1
            ignored.append(obs.beacon_id)
            continue
        if beacon.installHeightM is None:
            excluded_counts["missing_height"] += 1
            # 缺安装高度属部署数据错误：不参与解算，也不得按无高度模型静默替代
            # （spec 0.3.1 统一安装高度数据规则，fail-safe）。
            ignored.append(obs.beacon_id)
            continue
        # txPower 是设备广播档位，不参与测距；参考值统一取配置的 RSSI@1m（docs/28 §1）。
        # 逐信标 bias 先扣除：实测均值与模型预测之差，扣掉后同一模型对全部信标自洽。
        effective_rssi = obs.rssi - (beacon_bias_db or {}).get(obs.beacon_id, 0.0)
        candidates.append(
            _Candidate(
                obs=obs,
                anchor=(beacon.x, beacon.y, beacon.installHeightM),
                distance=rssi_to_distance(effective_rssi, params),
                rssi=effective_rssi,
                reliability=reliability.get(obs.beacon_id, 1.0),
            )
        )

    if robust_rssi and target_floor is not None and len(candidates) >= MIN_BEACONS_FOR_TRILATERATION:
        robust_estimate = _estimate_robust_rssi(
            candidates, target_floor, ignored, excluded_counts, params
        )
        # 稳健拟合无解时回退非稳健三点解算：现场 4 枚信标曾触发 solver_failed，
        # 而非稳健路径可给出可用解；几何/残差门槛仍由非稳健路径把关。
        if robust_estimate.failure_reason != "solver_failed":
            return robust_estimate

    # 观测门控：优先只用 12 m 内的近场观测（远场误差 ≥35% 且易穿墙）；
    # 近场不足 3 枚时退回全量，由 1/d² 加权抑制远场影响（稀疏区仍可给解）。
    near = [c for c in candidates if c.distance <= MAX_RANGE_M]
    chosen = near if len(near) >= MIN_BEACONS_FOR_TRILATERATION else candidates
    chosen_ids = {c.obs.beacon_id for c in chosen}
    for item in candidates:
        if item.obs.beacon_id not in chosen_ids:
            excluded_counts["out_of_range"] += 1
            ignored.append(item.obs.beacon_id)
            continue
        anchors.append(item.anchor)
        ranges.append(item.distance)
        reliabilities.append(item.reliability)
    ignored.sort()

    if (
        target_floor is None
        or len(anchors) < MIN_BEACONS_FOR_TRILATERATION
    ):
        return LocationEstimate(
            x=None,
            y=None,
            floor_id=target_floor,
            quality=LocationQuality.LOST,
            confidence=0.0,
            ignored_beacon_ids=tuple(ignored),
            used_beacon_count=len(anchors),
            excluded_counts=excluded_counts,
            failure_reason="floor_unavailable" if target_floor is None else "insufficient_same_floor_beacons",
        )

    # 几何最优三枚：先用全部同层信标求初值，再以初值为目标点选出几何最优三枚，
    # 最终位置由这三枚解算（与覆盖评估/交互图同一评分：max(GDOP/3, 边外/1.5)）。
    # 全量初值失败时以信标质心为选择目标；三枚解算失败则回退全量结果。
    full = _solve_least_squares(anchors, ranges, reliabilities)
    policy = ("always" if optimal_trio is True else
              "never" if optimal_trio is False else str(optimal_trio))
    point = None
    if policy != "never":
        target_xy = (
            (full[0], full[1])
            if full is not None
            else (
                sum(a[0] for a in anchors) / len(anchors),
                sum(a[1] for a in anchors) / len(anchors),
            )
        )
        trio = _pick_optimal_trio(target_xy, anchors)
        if trio is not None:
            trio_point = _solve_least_squares(
                [anchors[i] for i in trio], [ranges[i] for i in trio],
                [reliabilities[i] for i in trio],
            )
            if trio_point is not None:
                if policy == "inside":
                    out_dist = _out_triangle_distance(
                        (trio_point[0], trio_point[1]),
                        [(anchors[i][0], anchors[i][1]) for i in trio],
                    )
                    if out_dist <= TRI_OUT_DIST_MAX_M:
                        point = trio_point
                else:
                    point = trio_point
    if point is None:
        point = full

    if point is None:
        return LocationEstimate(
            x=None,
            y=None,
            floor_id=target_floor,
            quality=LocationQuality.LOST,
            confidence=0.0,
            ignored_beacon_ids=tuple(ignored),
            used_beacon_count=len(anchors),
            excluded_counts=excluded_counts,
            failure_reason="solver_failed",
        )

    rms = _residual_rms(point, anchors, ranges)
    confidence = round(max(0.0, min(1.0, 1.0 - rms / 10.0)), 3)
    if rms <= params.residual_reliable_m:
        quality = LocationQuality.RELIABLE
    elif rms <= params.residual_degraded_m:
        quality = LocationQuality.DEGRADED
    else:
        return LocationEstimate(
            x=None,  # unreliable 不给坐标：不得用于导航判断
            y=None,
            floor_id=target_floor,
            quality=LocationQuality.UNRELIABLE,
            confidence=confidence,
            ignored_beacon_ids=tuple(ignored),
            used_beacon_count=len(anchors),
            excluded_counts=excluded_counts,
            residual_m=rms,
            failure_reason="residual_exceeded",
        )
    return LocationEstimate(
        x=round(point[0], 3),
        y=round(point[1], 3),
        floor_id=target_floor,
        quality=quality,
        confidence=confidence,
        ignored_beacon_ids=tuple(ignored),
        used_beacon_count=len(anchors),
        excluded_counts=excluded_counts,
        residual_m=rms,
    )
