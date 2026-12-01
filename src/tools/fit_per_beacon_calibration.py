#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""fit_per_beacon_calibration.py — P0-3 无线电参数离线拟合（docs/37 阶段 E）。

输入（任选其一，优先 --export）：
- 指纹库导出 JSON（ble_fingerprint_collection）：records[].coordinates + beacons[].major/minor/rssi；
- 后端 SQLite：fingerprint_library_pointer + fingerprint_library_records（active 版本原始记录）；
- 现场实验库（--field-segments）：field_records 的 FP 段（active 指纹库为空时使用，
  坐标取自同库 FP 清单点位，RSSI 取每段每信标中位数）。
信标几何来自信标台账 result/ble_deployment.json（coordinates/installHeight/major/minor）。

输出 result/beacon_radio_params.json：
- 统一 A/n：默认由样本做最小二乘拟合；给 `--rssi-at-1m/--path-loss-n` 时固定为给定值
  （推荐：与 B 臂在线的 T3 标定参数一致，bias 才会以同一模型为基准）；
- 逐信标 bias（实测均值 − LDPL 预测）与 σ（残差 RMS），
  门槛 N ≥ 10 且距离跨度 ≥ 3 m，bias 收缩 N/(N+10)；
- 数据不足时输出 {"status": "insufficient_data"}，不得用占位参数冒充标定结果。
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
import statistics
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DEPLOYMENT = ROOT / "result" / "ble_deployment.json"
DEFAULT_EXPORT = ROOT / "result" / "ble_fingerprint_export.json"
DEFAULT_DB = ROOT / "backend" / ".local" / "pathai.db"
DEFAULT_OUT = ROOT / "result" / "beacon_radio_params.json"

SITE_ID = "school-building-01"
PHONE_HEIGHT_M = 1.2
MAX_RANGE_M = 11.0
#: 逐信标标定门槛与收缩强度（docs/37 §E1）。
MIN_SAMPLES = 10
MIN_SPAN_M = 3.0
BIAS_SHRINK = 10.0
#: 统一 A/n 拟合的最低总样本数与合理区间。
MIN_TOTAL_SAMPLES = 50
N_RANGE = (1.5, 5.5)
A_RANGE = (-95.0, -35.0)


@dataclass(frozen=True)
class CalibrationSample:
    key: str
    distance_m: float
    rssi: float
    beacon_id: str | None = None


def load_deployment(path: Path = DEFAULT_DEPLOYMENT) -> dict[str, dict]:
    """major:minor → 信标台账信息（坐标、安装高度、beaconId）。"""
    data = json.loads(path.read_text(encoding="utf-8"))
    catalog: dict[str, dict] = {}
    for item in data.get("beacons", []):
        key = f"{int(item['major'])}:{int(item['minor'])}"
        coords = item.get("coordinates") or [0.0, 0.0]
        catalog[key] = {
            "beaconId": item.get("beaconId"),
            "floorId": str(item.get("floor")),
            "x": float(coords[0]),
            "y": float(coords[1]),
            "installHeightM": float(item.get("installHeight") or 0.0),
        }
    return catalog


def samples_from_records(
    records: list[dict],
    catalog: dict[str, dict],
    *,
    phone_height_m: float = PHONE_HEIGHT_M,
    max_range_m: float = MAX_RANGE_M,
) -> list[CalibrationSample]:
    """原始指纹记录 → (信标, 距离, RSSI) 样本；未知信标与超距观测剔除。"""
    samples: list[CalibrationSample] = []
    for record in records:
        coords = record.get("coordinates") or []
        if len(coords) != 2:
            continue
        x, y = float(coords[0]), float(coords[1])
        for beacon in record.get("beacons") or []:
            try:
                key = f"{int(beacon['major'])}:{int(beacon['minor'])}"
                rssi = float(beacon["rssi"])
            except (KeyError, TypeError, ValueError):
                continue
            anchor = catalog.get(key)
            if anchor is None:
                continue
            dz = anchor["installHeightM"] - phone_height_m
            distance = math.hypot(anchor["x"] - x, anchor["y"] - y, dz)
            if distance < 0.3 or distance > max_range_m:
                continue
            samples.append(
                CalibrationSample(
                    key=key,
                    distance_m=distance,
                    rssi=rssi,
                    beacon_id=anchor["beaconId"],
                )
            )
    return samples


def load_records_export(path: Path) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    records = data.get("records")
    return records if isinstance(records, list) else []


def load_records_sqlite(db_path: Path, site_id: str = SITE_ID) -> list[dict]:
    """读取 active 指纹版本的原始记录；库不存在/无数据时返回空列表。"""
    if not db_path.is_file():
        return []
    connection = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        row = connection.execute(
            "SELECT version FROM fingerprint_library_pointer WHERE site_id = ?",
            (site_id,),
        ).fetchone()
        if row is None:
            return []
        rows = connection.execute(
            "SELECT record_json FROM fingerprint_library_records WHERE version = ?",
            (row[0],),
        ).fetchall()
        return [json.loads(item[0]) for item in rows]
    except sqlite3.Error:
        return []
    finally:
        connection.close()


def load_records_field_segments(
    db_path: Path, catalog: dict[str, dict]
) -> list[dict]:
    """从现场实验库的 FP 采集段重建记录（active 指纹库为空时使用）。

    坐标取同库 FP 清单点位的真值，RSSI 取每段每信标的中位数；未在信标台账登记的
    beaconId 与超区间 RSSI 剔除。返回结构与指纹库导出 JSON 的 records 一致。
    """
    if not db_path.is_file():
        return []
    by_beacon_id = {
        item["beaconId"]: key for key, item in catalog.items() if item["beaconId"]
    }
    connection = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        plan_points: dict[tuple[str, str], dict] = {}
        for payload in connection.execute(
            "SELECT payload FROM field_records WHERE kind = 'plan'"
        ):
            plan = json.loads(payload[0])
            if plan.get("task") != "FP":
                continue
            for point in plan.get("points") or []:
                plan_points[(str(plan.get("planId")), str(point.get("pointId")))] = point
        records: list[dict] = []
        for payload in connection.execute(
            "SELECT payload FROM field_records WHERE kind = 'segment'"
        ):
            segment = json.loads(payload[0])
            if segment.get("task") != "FP" or segment.get("status") != "complete":
                continue
            point = plan_points.get(
                (str(segment.get("planId")), str(segment.get("pointId")))
            )
            if point is None:
                continue
            vectors: dict[str, list[float]] = {}
            for frame in segment.get("rssi") or []:
                beacon = frame.get("beacon")
                rssi = frame.get("rssi")
                if beacon not in by_beacon_id or not isinstance(rssi, (int, float)):
                    continue
                if not -100 <= rssi <= -20:
                    continue
                vectors.setdefault(beacon, []).append(float(rssi))
            if len(vectors) < 3:
                continue
            beacons = []
            for beacon_id, values in sorted(vectors.items()):
                major, minor = by_beacon_id[beacon_id].split(":")
                beacons.append(
                    {"major": int(major), "minor": int(minor),
                     "rssi": statistics.median(values)}
                )
            records.append(
                {
                    "fpId": str(segment.get("pointId")),
                    "coordinates": [float(point["x"]), float(point["y"])],
                    "floor": str(point.get("floorId")),
                    "orientation": segment.get("orientation"),
                    "beacons": beacons,
                }
            )
        return records
    except sqlite3.Error:
        return []
    finally:
        connection.close()


def fit_radio_calibration(
    samples: list[CalibrationSample],
    *,
    fixed_radio: tuple[float, float] | None = None,
    min_samples: int = MIN_SAMPLES,
    min_span_m: float = MIN_SPAN_M,
    shrink: float = BIAS_SHRINK,
) -> dict:
    """统一 A/n + 逐信标 bias/σ 拟合；样本不足返回 insufficient_data。

    `fixed_radio` 为 (rssiAt1m, pathLossN)：给出时跳过全局最小二乘，直接用该组
    A/n 计算逐信标 bias（B 臂在线使用的就是 T3 标定的 A/n，bias 必须以同一模型为
    基准才可直接叠加）。未给出时按样本拟合 A/n 并做合理区间校验。
    """
    result: dict = {
        "status": "insufficient_data",
        "sampleCount": len(samples),
        "thresholds": {
            "minSamples": min_samples,
            "minSpanM": min_span_m,
            "biasShrink": shrink,
        },
    }
    if len(samples) < MIN_TOTAL_SAMPLES:
        result["reason"] = "too_few_samples"
        return result

    xs = [-10.0 * math.log10(max(0.3, item.distance_m)) for item in samples]
    ys = [item.rssi for item in samples]
    if fixed_radio is not None:
        a, n = fixed_radio
        if not (N_RANGE[0] <= n <= N_RANGE[1]) or not (A_RANGE[0] <= a <= A_RANGE[1]):
            result["reason"] = "implausible_fixed_radio"
            result["radio"] = {"rssiAt1m": round(a, 3), "pathLossN": round(n, 3)}
            return result
        radio_source = "fixed"
    else:
        mean_x, mean_y = statistics.fmean(xs), statistics.fmean(ys)
        var_x = statistics.fmean((x - mean_x) ** 2 for x in xs)
        if var_x < 1e-6:
            result["reason"] = "degenerate_distance_span"
            return result
        n = statistics.fmean((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)) / var_x
        a = mean_y - n * mean_x
        if not (N_RANGE[0] <= n <= N_RANGE[1]) or not (A_RANGE[0] <= a <= A_RANGE[1]):
            result["reason"] = "implausible_ldpl_fit"
            result["radio"] = {"rssiAt1m": round(a, 3), "pathLossN": round(n, 3)}
            return result
        radio_source = "fitted"

    buckets: dict[str, list[tuple[float, float]]] = {}
    for sample, x in zip(samples, xs):
        predicted = a + n * x
        buckets.setdefault(sample.key, []).append((sample.distance_m, sample.rssi - predicted))

    beacons: dict[str, dict] = {}
    calibrated_count = 0
    for key, items in sorted(buckets.items()):
        distances = [distance for distance, _ in items]
        residuals = [residual for _, residual in items]
        count = len(residuals)
        span = max(distances) - min(distances)
        calibrated = count >= min_samples and span >= min_span_m
        raw_bias = statistics.fmean(residuals)
        bias = raw_bias * count / (count + shrink) if calibrated else 0.0
        sigma = statistics.pstdev(residuals) if count >= 2 else None
        if calibrated:
            calibrated_count += 1
        beacons[key] = {
            "beaconId": next(
                (s.beacon_id for s in samples if s.key == key and s.beacon_id), None
            ),
            "biasDb": round(bias, 3),
            "rawBiasDb": round(raw_bias, 3),
            "sigmaDb": None if sigma is None else round(sigma, 3),
            "samples": count,
            "spanM": round(span, 2),
            "calibrated": calibrated,
        }

    result.update(
        {
            "status": "ok",
            "radio": {
                "rssiAt1m": round(a, 3),
                "pathLossN": round(n, 3),
                "source": radio_source,
                "sampleCount": len(samples),
                "beaconCount": len(buckets),
                "calibratedBeaconCount": calibrated_count,
            },
            "beacons": beacons,
        }
    )
    return result


def build_report(
    samples: list[CalibrationSample],
    *,
    source: dict,
    phone_height_m: float,
    max_range_m: float,
    fixed_radio: tuple[float, float] | None = None,
) -> dict:
    fitted = fit_radio_calibration(samples, fixed_radio=fixed_radio)
    return {
        "schemaVersion": "1.0.0",
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "source": source,
        "params": {
            "phoneHeightM": phone_height_m,
            "maxRangeM": max_range_m,
        },
        **fitted,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="P0-3 统一 A/n 与逐信标 bias/σ 拟合（docs/37）")
    parser.add_argument("--export", default=None, help="指纹库导出 JSON（优先）")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="后端 SQLite 路径")
    parser.add_argument(
        "--field-segments",
        action="store_true",
        help="从现场实验库 field_records 的 FP 段建样本（active 指纹库为空时使用）",
    )
    parser.add_argument("--deployment", default=str(DEFAULT_DEPLOYMENT))
    parser.add_argument("--phone-height", type=float, default=PHONE_HEIGHT_M)
    parser.add_argument("--max-range", type=float, default=MAX_RANGE_M)
    parser.add_argument(
        "--rssi-at-1m",
        type=float,
        default=None,
        help="固定 A（如 T3 标定/标定控制台生效值）；与 --path-loss-n 必须同时给出",
    )
    parser.add_argument(
        "--path-loss-n",
        type=float,
        default=None,
        help="固定 n；给出时跳过全局 A/n 拟合，仅计算逐信标 bias/σ",
    )
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    args = parser.parse_args()

    if (args.rssi_at_1m is None) != (args.path_loss_n is None):
        parser.error("--rssi-at-1m 与 --path-loss-n 必须同时给出")

    catalog = load_deployment(Path(args.deployment))
    if args.export:
        records = load_records_export(Path(args.export))
        source = {"kind": "export", "path": args.export, "recordCount": len(records)}
    elif args.field_segments:
        records = load_records_field_segments(Path(args.db), catalog)
        source = {"kind": "field-segments", "path": args.db, "recordCount": len(records)}
    else:
        records = load_records_sqlite(Path(args.db))
        source = {"kind": "sqlite", "path": args.db, "recordCount": len(records)}

    samples = samples_from_records(
        records,
        catalog,
        phone_height_m=args.phone_height,
        max_range_m=args.max_range,
    )
    report = build_report(
        samples,
        source=source,
        phone_height_m=args.phone_height,
        max_range_m=args.max_range,
        fixed_radio=(
            (args.rssi_at_1m, args.path_loss_n)
            if args.rssi_at_1m is not None
            else None
        ),
    )
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    if report["status"] == "ok":
        radio = report["radio"]
        print(
            f"A={radio['rssiAt1m']} n={radio['pathLossN']} "
            f"samples={radio['sampleCount']} calibrated={radio['calibratedBeaconCount']}"
        )
    else:
        print(f"status={report['status']} reason={report.get('reason')} samples={report['sampleCount']}")
    print(f"written: {out}")


if __name__ == "__main__":
    main()
