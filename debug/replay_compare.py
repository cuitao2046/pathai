#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""replay_compare.py — 定位算法回放对比基座（docs/37 阶段 B）。

现状无真实现场日志（字段导出 ZIP 缺失、指纹库为空），故用**固定种子合成观测**：
- 真值：result/fingerprint_grid_routes.json 的 F1 有序路线点（R001..R280）；
- 信标：地图包 beacons（24 枚，与 result/ble_deployment.json 一致）；
- 无线模型：复用 src/tools/refine_beacon_placement.py 的墙衰减口径
  （RSSI_ref@1m=-52、n=3.5、按墙材质累加衰减、可见阈值 -85 dBm、D_MAX=11 m），
  叠加固定种子高斯噪声与随机丢包；
- 解算：直接调用既有 location_solver.estimate_location（基线）。

指标（与 docs/37 §1 一致）：RMSE、P95、跳变率(>2 m/帧)、错层率、可用率。
输出：result/localization_replay_eval.json（含逐帧明细，便于后续阶段 A/B 对比）。

注意：合成观测与解算端参数（-71 dBm / n=2.0）天然存在模型失配，结论只用于
**变体之间的相对比较**，不能当作绝对定位精度验收值。
"""
from __future__ import annotations

import argparse
import json
import math
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))

from shapely.geometry import LineString  # noqa: E402

from pathai_backend.advanced_localization import (  # noqa: E402
    TEMPORAL_MAX_REJECTS,
    AdvancedOptions,
    BeaconCalibration,
    FingerprintRow,
    RadioCalibration,
    estimate_advanced,
    reset_position_state,
    reset_temporal_state,
)
from pathai_backend.location_solver import (  # noqa: E402
    BeaconInput,
    LocationEstimate,
    LocationParams,
    estimate_location,
)
from pathai_backend.map_package import load_map_package  # noqa: E402
from src.tools.refine_beacon_placement import (  # noqa: E402
    D_MAX,
    N,
    OFFSET,
    RSSI_REF_1M,
    VISIBLE,
    FloorModel,
)
from src.tools.fit_per_beacon_calibration import (  # noqa: E402
    CalibrationSample,
    fit_radio_calibration,
)

ROUTE_FILE = ROOT / "result" / "fingerprint_grid_routes.json"
FP_GRID_FILE = ROOT / "result" / "fingerprint_grid.json"
DEFAULT_MAP_DIR = ROOT / "backend" / "maps_data" / "school-building-01"
OUT_FILE = ROOT / "result" / "localization_replay_eval.json"

DEFAULT_SEED = 20261130
DEFAULT_SIGMA_DB = 3.0
DEFAULT_DROP_PROB = 0.10
#: 合成指纹库用独立种子：采集与回放噪声样本互相独立，避免「同一次噪声自我匹配」。
FP_LIB_SEED_OFFSET = 7919
SITE_ID = "school-building-01"

#: 跳变判据（米/帧）：与 docs/37 §1 一致。
JUMP_THRESHOLD_M = 2.0


def _latest_map(map_dir: Path = DEFAULT_MAP_DIR) -> Path:
    files = sorted(map_dir.glob("*.json"))
    if not files:
        raise FileNotFoundError(f"地图包目录为空：{map_dir}")
    return files[-1]


def load_truth(floor: str = "1", route_file: Path = ROUTE_FILE) -> list[dict]:
    data = json.loads(route_file.read_text(encoding="utf-8"))
    points = data["floors"][floor]["points"]
    return [
        {
            "fpId": p.get("fpId") or p.get("id") or f"FP-{floor}-{i:03d}",
            "x": float(p["x"]),
            "y": float(p["y"]),
        }
        for i, p in enumerate(points, start=1)
    ]


def load_fingerprint_grid(floor: str = "1", path: Path = FP_GRID_FILE) -> list[dict]:
    """指纹库点位真值（1471 点/层）：用于合成库，不是回放真值。"""
    data = json.loads(path.read_text(encoding="utf-8"))
    return [
        {
            "fpId": p.get("fpId") or p.get("id") or f"FP-{floor}-G{i:04d}",
            "x": float(p["x"]),
            "y": float(p["y"]),
        }
        for i, p in enumerate(data["floors"][floor]["points"], start=1)
    ]


def build_model(
    pkg, truth: list[dict], floor: str, seed: int
) -> tuple[FloorModel, list[str], list[str], list[float]]:
    """按地图包楼层几何与已部署信标构建墙衰减模型，点位复用官方 FloorModel。"""
    floor_data = pkg.floors[floor]
    geo_floor = {
        "geometry": floor_data.geometry.model_dump(exclude_none=True),
        "walkable_regions": None,
    }
    beacons = [b for b in pkg.beacons if b.floorId == floor]
    plan_beacons = [(b.x, b.y) for b in beacons]
    target = [(p["x"], p["y"]) for p in truth]
    model = FloorModel(geo_floor, plan_beacons, target=target, seed=seed)
    return (
        model,
        [b.beaconId for b in beacons],
        [f"{int(b.major)}:{int(b.minor)}" for b in beacons],
        [float(b.installHeightM or 0.0) for b in beacons],
    )


def _attenuation(model: FloorModel, x: float, y: float, bx: float, by: float, d: float) -> float:
    ux, uy = (bx - x) / d, (by - y) / d
    seg = LineString([(x, y), (bx - ux * OFFSET, by - uy * OFFSET)])
    atten = 0.0
    for j in model.tree.query(seg):
        if seg.intersects(model.segs[j]):
            atten += model.atten[j]
    return atten


def _frame_vector(
    model: FloorModel,
    beacon_ids: list[str],
    x: float,
    y: float,
    *,
    rng: random.Random,
    sigma_db: float,
    drop_prob: float,
) -> dict[str, int]:
    """单点观测向量（beaconId → 整数 RSSI）：对数损耗 − 穿墙衰减 + 高斯噪声。"""
    vector: dict[str, int] = {}
    for idx, (bx, by) in enumerate(model.beacons):
        d = math.hypot(bx - x, by - y)
        if d > D_MAX or d < 1e-6:
            continue
        base = RSSI_REF_1M - 10.0 * N * math.log10(d) - _attenuation(model, x, y, bx, by, d)
        rssi = base + rng.gauss(0.0, sigma_db)
        if rssi <= VISIBLE:
            continue
        if drop_prob > 0 and rng.random() < drop_prob:
            continue
        vector[beacon_ids[idx]] = int(round(rssi))
    return vector


def generate_frames(
    model: FloorModel,
    beacon_ids: list[str],
    truth: list[dict],
    *,
    seed: int,
    sigma_db: float,
    drop_prob: float,
) -> list[list[BeaconInput]]:
    """逐帧生成 RSSI 观测（固定种子，丢包与噪声抽样顺序确定）。"""
    rng = random.Random(seed)
    return [
        [
            BeaconInput(beacon_id=bid, rssi=rssi)
            for bid, rssi in _frame_vector(
                model,
                beacon_ids,
                point["x"],
                point["y"],
                rng=rng,
                sigma_db=sigma_db,
                drop_prob=drop_prob,
            ).items()
        ]
        for point in truth
    ]


def build_fingerprint_rows(
    model: FloorModel,
    beacon_ids: list[str],
    beacon_keys: list[str],
    grid: list[dict],
    *,
    floor: str,
    seed: int,
    sigma_db: float,
) -> list[FingerprintRow]:
    """用同一无线模型在网格点上合成指纹库（独立种子、不丢包）。

    仅保留可见信标 ≥3 的点（与指纹库最小重叠口径一致）。
    """
    rng = random.Random(seed + FP_LIB_SEED_OFFSET)
    key_by_id = dict(zip(beacon_ids, beacon_keys))
    rows: list[FingerprintRow] = []
    for point in grid:
        vector = _frame_vector(
            model,
            beacon_ids,
            point["x"],
            point["y"],
            rng=rng,
            sigma_db=sigma_db,
            drop_prob=0.0,
        )
        if len(vector) < 3:
            continue
        rows.append(
            FingerprintRow(
                fp_id=point["fpId"],
                floor_id=floor,
                x=point["x"],
                y=point["y"],
                vector={key_by_id[bid]: float(rssi) for bid, rssi in vector.items()},
            )
        )
    return rows


def fit_calibration_from_rows(
    rows: list[FingerprintRow],
    model: FloorModel,
    beacon_keys: list[str],
    beacon_heights: list[float],
    *,
    phone_height: float = 1.2,
) -> tuple[RadioCalibration | None, dict]:
    """用合成指纹库拟合 P0-3 参数（与生产 fitter 同一实现）。"""
    key_anchor = {
        key: (model.beacons[i][0], model.beacons[i][1], beacon_heights[i])
        for i, key in enumerate(beacon_keys)
    }
    samples: list[CalibrationSample] = []
    for row in rows:
        for key, rssi in row.vector.items():
            anchor = key_anchor.get(key)
            if anchor is None:
                continue
            distance = math.hypot(
                anchor[0] - row.x, anchor[1] - row.y, anchor[2] - phone_height
            )
            if distance < 0.3 or distance > D_MAX:
                continue
            samples.append(CalibrationSample(key=key, distance_m=distance, rssi=rssi))
    report = fit_radio_calibration(samples)
    if report.get("status") != "ok":
        return None, report
    per_beacon = {
        key: BeaconCalibration(
            bias_db=float(item["biasDb"]),
            sigma_db=None if item.get("sigmaDb") is None else float(item["sigmaDb"]),
            samples=int(item["samples"]),
            calibrated=bool(item["calibrated"]),
        )
        for key, item in report["beacons"].items()
    }
    calibration = RadioCalibration(
        rssi_at_1m=float(report["radio"]["rssiAt1m"]),
        path_loss_n=float(report["radio"]["pathLossN"]),
        per_beacon=per_beacon,
    )
    return calibration, report


def _percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1) * q
    lo, hi = math.floor(pos), math.ceil(pos)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def _is_usable(estimate: LocationEstimate) -> bool:
    return (
        estimate.x is not None
        and estimate.y is not None
        and estimate.quality in ("reliable", "degraded")
    )


def _continuous_mask(truth: list[dict], recovery: int) -> list[bool]:
    """路线文件是多段拼接：真值位移 >2 m 处视为段边界，边界帧及恢复窗不计入连续段。

    时序滤波的前提是连续运动；段边界是采集文件的拼接产物而非真实运动，若计入
    RMSE/跳变率会把「滤波拒绝瞬移后重建」误判成算法劣化。
    """
    mask = [True] * len(truth)
    for i in range(1, len(truth)):
        step = math.hypot(truth[i]["x"] - truth[i - 1]["x"], truth[i]["y"] - truth[i - 1]["y"])
        if step > JUMP_THRESHOLD_M:
            for j in range(i, min(len(truth), i + recovery + 1)):
                mask[j] = False
    return mask


def evaluate(
    frames_truth: list[dict],
    estimates: list[LocationEstimate],
    floor: str,
    *,
    recovery_frames: int = 0,
) -> dict:
    continuous = _continuous_mask(frames_truth, recovery_frames)
    errors: list[float] = []
    errors_full: list[float] = []
    frames: list[dict] = []
    usable_count = 0
    cross_floor = 0
    jumps = 0
    jump_pairs = 0
    jumps_full = 0
    jump_pairs_full = 0
    prev: tuple[float, float] | None = None
    prev_idx: int | None = None
    prev_full: tuple[float, float] | None = None
    failure_counts: dict[str, int] = {}

    for index, (truth, estimate) in enumerate(zip(frames_truth, estimates)):
        usable = _is_usable(estimate)
        err = None
        if usable:
            usable_count += 1
            err = math.hypot(estimate.x - truth["x"], estimate.y - truth["y"])
            errors_full.append(err)
            if continuous[index]:
                errors.append(err)
            if prev_full is not None:
                jump_pairs_full += 1
                if math.hypot(estimate.x - prev_full[0], estimate.y - prev_full[1]) > JUMP_THRESHOLD_M:
                    jumps_full += 1
            prev_full = (estimate.x, estimate.y)
            if prev is not None and continuous[index] and continuous[prev_idx]:
                jump_pairs += 1
                if math.hypot(estimate.x - prev[0], estimate.y - prev[1]) > JUMP_THRESHOLD_M:
                    jumps += 1
            prev = (estimate.x, estimate.y)
            prev_idx = index
        else:
            prev = None
            prev_idx = None
            prev_full = None
            reason = estimate.failure_reason or "unavailable"
            failure_counts[reason] = failure_counts.get(reason, 0) + 1
        if estimate.floor_id is not None and estimate.floor_id != floor:
            cross_floor += 1
        frames.append(
            {
                "fpId": truth["fpId"],
                "truth": [truth["x"], truth["y"]],
                "estimate": None if not usable else [estimate.x, estimate.y],
                "quality": estimate.quality,
                "floorId": estimate.floor_id,
                "errorM": None if err is None else round(err, 3),
                "failureReason": estimate.failure_reason,
                "continuous": continuous[index],
            }
        )

    total = len(frames_truth)
    return {
        "frames": total,
        "continuousFrames": sum(1 for flag in continuous if flag),
        "usableFrames": usable_count,
        "availability": round(usable_count / total, 4) if total else 0.0,
        "rmseM": round(math.sqrt(sum(e * e for e in errors) / len(errors)), 4) if errors else None,
        "p95M": None if not errors else round(_percentile(errors, 0.95), 4),
        "jumpRate": round(jumps / jump_pairs, 4) if jump_pairs else 0.0,
        "jumpCount": jumps,
        "rmseFullM": (
            round(math.sqrt(sum(e * e for e in errors_full) / len(errors_full)), 4)
            if errors_full else None
        ),
        "p95FullM": None if not errors_full else round(_percentile(errors_full, 0.95), 4),
        "jumpRateFull": round(jumps_full / jump_pairs_full, 4) if jump_pairs_full else 0.0,
        "crossFloorRate": round(cross_floor / total, 4) if total else 0.0,
        "failureCounts": failure_counts,
        "detail": frames,
    }


def build_variants(
    fingerprint_rows: list[FingerprintRow] | None = None,
    radio_calibration: RadioCalibration | None = None,
    *,
    include_advanced: bool = True,
) -> dict[str, dict]:
    """回放变体：既有解算基线 + 逐项叠加的优化组合（后续阶段继续追加）。"""

    def baseline_legacy(pkg, observations, params, timestamp_s):
        return estimate_location(pkg, observations, "1", params, robust_rssi=False)

    def baseline_robust(pkg, observations, params, timestamp_s):
        return estimate_location(pkg, observations, "1", params, robust_rssi=True)

    def advanced(
        pkg,
        observations,
        params,
        timestamp_s,
        *,
        p01: bool,
        p02: bool,
        p03: bool,
        p1_fixed_z: bool = False,
        p1_wall: bool = False,
    ):
        return estimate_advanced(
            pkg,
            observations,
            "1",
            params,
            options=AdvancedOptions(
                p01_knn=p01,
                p02_temporal=p02,
                p03_calib=p03,
                p1_fixed_z=p1_fixed_z,
                p1_wall=p1_wall,
                session_key="replay",
            ),
            fingerprint_rows=fingerprint_rows,
            timestamp_s=timestamp_s,
            radio_calibration=radio_calibration,
        ).estimate

    variants = {
        "baseline_legacy": {"runner": baseline_legacy, "note": "既有三点解算（响应默认链路）"},
        "baseline_robust": {"runner": baseline_robust, "note": "既有 robust_rssi 实验链路"},
    }
    if include_advanced and fingerprint_rows:
        variants["p01_knn"] = {
            "runner": lambda p, o, q, t: advanced(p, o, q, t, p01=True, p02=False, p03=False),
            "note": "P0-1 指纹 top-k 加权 + 三点逆方差融合",
        }
        variants["p01_p02"] = {
            "runner": lambda p, o, q, t: advanced(p, o, q, t, p01=True, p02=True, p03=False),
            "note": "P0-1 + P0-2 CV-EKF 时序滤波与马氏门控",
        }
        variants["p1_fixed_z"] = {
            "runner": lambda p, o, q, t: advanced(
                p, o, q, t, p01=False, p02=False, p03=False, p1_fixed_z=True
            ),
            "note": "P1 固定 z 的 2D 加权解算（未标定 A/n）",
        }
        if radio_calibration is not None:
            variants["p03_only"] = {
                "runner": lambda p, o, q, t: advanced(p, o, q, t, p01=False, p02=False, p03=True),
                "note": "P0-3 统一 A/n + 逐信标 bias（仅三点解算）",
            }
            variants["p03_p1"] = {
                "runner": lambda p, o, q, t: advanced(
                    p, o, q, t, p01=False, p02=False, p03=True, p1_fixed_z=True, p1_wall=True
                ),
                "note": "P0-3 + P1 2D 解算与墙体约束",
            }
            variants["p01_p02_p03"] = {
                "runner": lambda p, o, q, t: advanced(p, o, q, t, p01=True, p02=True, p03=True),
                "note": "P0-1 + P0-2 + P0-3 全量组合",
            }
            variants["full"] = {
                "runner": lambda p, o, q, t: advanced(
                    p, o, q, t, p01=True, p02=True, p03=True, p1_fixed_z=True, p1_wall=True
                ),
                "note": "P0-1 + P0-2 + P0-3 + P1 全量组合",
            }
    return variants


def main() -> None:
    parser = argparse.ArgumentParser(description="定位算法固定种子合成回放对比（docs/37）")
    parser.add_argument("--map", default=str(_latest_map()), help="地图包路径（默认最新发布版）")
    parser.add_argument("--floor", default="1", help="楼层（默认 1）")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--sigma-db", type=float, default=DEFAULT_SIGMA_DB, help="高斯噪声标准差(dB)")
    parser.add_argument("--drop-prob", type=float, default=DEFAULT_DROP_PROB, help="单信标丢包概率")
    parser.add_argument("--frame-dt", type=float, default=1.0, help="帧间隔(秒)，供时序滤波使用")
    parser.add_argument("--frames", type=int, default=0, help="只回放前 N 帧（0=全部）")
    parser.add_argument(
        "--no-fingerprint",
        action="store_true",
        help="不构建合成指纹库（只跑既有基线变体）",
    )
    parser.add_argument("--out", default=str(OUT_FILE))
    args = parser.parse_args()

    pkg, _digest = load_map_package(Path(args.map))
    truth = load_truth(args.floor)
    if args.frames > 0:
        truth = truth[: args.frames]
    model, beacon_ids, beacon_keys, beacon_heights = build_model(
        pkg, truth, args.floor, args.seed
    )
    frames = generate_frames(
        model,
        beacon_ids,
        truth,
        seed=args.seed,
        sigma_db=args.sigma_db,
        drop_prob=args.drop_prob,
    )
    fingerprint_rows: list[FingerprintRow] | None = None
    radio_calibration: RadioCalibration | None = None
    calibration_report: dict = {"status": "skipped"}
    if not args.no_fingerprint:
        grid = load_fingerprint_grid(args.floor)
        fingerprint_rows = build_fingerprint_rows(
            model,
            beacon_ids,
            beacon_keys,
            grid,
            floor=args.floor,
            seed=args.seed,
            sigma_db=args.sigma_db,
        )
        radio_calibration, calibration_report = fit_calibration_from_rows(
            fingerprint_rows, model, beacon_keys, beacon_heights
        )

    params = LocationParams()
    variants = build_variants(fingerprint_rows, radio_calibration)
    results: dict[str, dict] = {}
    for name, spec in variants.items():
        reset_temporal_state()
        reset_position_state()
        estimates = [
            spec["runner"](pkg, observations, params, index * args.frame_dt)
            for index, observations in enumerate(frames)
        ]
        metrics = evaluate(truth, estimates, args.floor, recovery_frames=TEMPORAL_MAX_REJECTS)
        metrics["note"] = spec["note"]
        results[name] = metrics

    report = {
        "meta": {
            "generator": "debug/replay_compare.py",
            "conclusion": "合成回放，仅用于变体间相对比较；非绝对精度验收值",
            "mapPackage": Path(args.map).name,
            "siteId": SITE_ID,
            "floor": args.floor,
            "frames": len(truth),
            "seed": args.seed,
            "sigmaDb": args.sigma_db,
            "dropProb": args.drop_prob,
            "frameDtS": args.frame_dt,
            "beaconCount": len(beacon_ids),
            "fingerprintLibraryPoints": 0 if fingerprint_rows is None else len(fingerprint_rows),
            "fingerprintSeedOffset": FP_LIB_SEED_OFFSET,
            "calibration": {
                "status": calibration_report.get("status"),
                "radio": calibration_report.get("radio"),
            },
            "radioModel": {
                "rssiRef1m": RSSI_REF_1M,
                "pathLossN": N,
                "visibleDbm": VISIBLE,
                "dMaxM": D_MAX,
            },
            "solverParams": {
                "rssiAt1m": params.rssi_at_1m,
                "pathLossN": params.path_loss_n,
            },
            "metrics": {
                "rmseM": "连续段可用帧平面误差均方根（段边界及恢复窗剔除）",
                "p95M": "连续段可用帧误差 95 分位",
                "jumpRate": f"连续段相邻可用帧位移 > {JUMP_THRESHOLD_M} m 的比例",
                "jumpRateFull": "全序列跳变率（含路段拼接边界）",
                "crossFloorRate": "返回楼层 ≠ 真值楼层的帧比例",
                "availability": "可用帧（quality∈{reliable,degraded} 且坐标非空）/ 全部帧",
                "boundaryNote": (
                    f"路线文件为多段拼接：真值位移>{JUMP_THRESHOLD_M}m 的帧及其后 "
                    f"{TEMPORAL_MAX_REJECTS} 帧仅计入 rmseFullM/jumpRateFull，不计入连续段指标"
                ),
            },
        },
        "variants": results,
        "comparison": [
            {
                "variant": name,
                "rmseM": data["rmseM"],
                "p95M": data["p95M"],
                "jumpRate": data["jumpRate"],
                "jumpRateFull": data["jumpRateFull"],
                "rmseFullM": data["rmseFullM"],
                "crossFloorRate": data["crossFloorRate"],
                "availability": data["availability"],
            }
            for name, data in results.items()
        ],
    }

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"frames={len(truth)} beacons={len(beacon_ids)} seed={args.seed}（连续段指标）")
    print(
        f"{'variant':<18}{'RMSE':>9}{'P95':>9}{'jump':>9}{'jumpAll':>9}"
        f"{'RMSEall':>9}{'avail':>9}"
    )
    for row in report["comparison"]:
        rmse = "-" if row["rmseM"] is None else f"{row['rmseM']:.3f}"
        p95 = "-" if row["p95M"] is None else f"{row['p95M']:.3f}"
        rmse_all = "-" if row["rmseFullM"] is None else f"{row['rmseFullM']:.3f}"
        print(
            f"{row['variant']:<18}{rmse:>9}{p95:>9}{row['jumpRate']:>9.3f}"
            f"{row['jumpRateFull']:>9.3f}{rmse_all:>9}{row['availability']:>9.3f}"
        )
    print(f"written: {out}")


if __name__ == "__main__":
    main()
