# -*- coding: utf-8 -*-
"""四向指纹方向模式离线评估：同一批 T4 段上比较池化 / 四向全匹配 / 软约束 / oracle。

用途：在正式 T6（静态四向对比）数据到位前，先用已有 T4 采集段自举判断
「朝向信息是否带来增益」。口径与 `/field/replay` 的 T6 一致：

- 用全部 T4 段在内存库里重建指纹库（同时写入池化点与四向扇区）；
- 每个 T4 段整体作为一个测试检查点（整段中位 RSSI → 实况向量）；
- 挂起库半径 1.5 m，排除测试点自身的指纹点，测的是向邻点泛化；
- 四条臂（§7.2/D17）：
  - pooled：默认池化匹配（线上 C 的现状与回退路径）；
  - directional：四向全匹配，候选点四扇区距离取最小（不依赖 heading，λ=0）；
  - soft：四向全匹配 + 朝向软约束（`--softness`，λ>0 实验项）；
  - oracle：强制按单一扇区匹配取最佳 RMSE（离线上界，不参与方案排名）。

段方向标签按 `headingSource` 透传（缺省视为 compass-legacy 仅池化）；
`--legacy-as-manual` 可把旧段临时视为 manual-wall 用于折半自举——旧标签来自
罗盘门禁、不可证伪，该模式结果只用于 sanity check，不进结论。

只读访问线上库，不写任何指纹库版本。

示例::

    python scripts/eval_fingerprint_direction.py --db .local/pathai.db
    python scripts/eval_fingerprint_direction.py --out %TEMP%/fp-direction.json
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import statistics
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from pathai_backend import fingerprint_library  # noqa: E402
from pathai_backend.database import dispose_engine, get_engine, init_engine, session_scope  # noqa: E402
from pathai_backend.map_package import load_map_package  # noqa: E402
from pathai_backend.models import Base  # noqa: E402

SITE = "school-building-01"
SUSPEND_RADIUS_M = 1.5


@dataclass
class Arm:
    """单条臂在单点上的结果。"""

    matched: bool
    error_m: float | None
    rmse_db: float | None
    reason: str | None


def _load_segments(db_path: Path) -> tuple[list[dict], dict[str, dict]]:
    """读取 FP 段与任务清单真值（只读）。"""
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        segments = []
        plans: dict[str, dict] = {}
        for kind, payload in conn.execute(
            "select kind, payload from field_records where kind in ('segment','plan')"
        ):
            row = json.loads(payload)
            if kind == "plan":
                plans[row["planId"]] = row
            elif row.get("task") == "FP" and row.get("status") == "complete":
                segments.append(row)
    finally:
        conn.close()
    return segments, plans


def _iso(timestamp_ms: int) -> str:
    return datetime.fromtimestamp(timestamp_ms / 1000, tz=timezone.utc).isoformat().replace(
        "+00:00", "Z"
    )


def build_export(segments: list[dict], plans: dict[str, dict], pkg: Any,
                 parity: int | None = None, legacy_as_manual: bool = False
                 ) -> tuple[dict, dict]:
    """FP 段 → 入库载荷；返回 (载荷, 测试点真值)。口径与 build_fingerprint_library 一致。

    `parity` 用于折半自检：只取帧序号奇偶性匹配的帧建库，另一组帧作测试，
    避免「同一段既建库又测试」的泄漏。
    """
    catalog = {b.beaconId: b for b in pkg.beacons if b.major is not None and b.minor is not None}
    truth: dict[str, dict] = {}
    records = []
    for segment in segments:
        plan = plans.get(segment.get("planId") or "")
        point = next((p for p in (plan or {}).get("points", [])
                      if p["pointId"] == segment.get("pointId")), None)
        if point is None:
            continue
        vectors: dict[str, list[float]] = {}
        for index, frame in enumerate(segment["rssi"]):
            if parity is not None and index % 2 != parity:
                continue
            beacon = catalog.get(frame["beacon"])
            if beacon is None:
                continue
            vectors.setdefault(f"_{beacon.beaconId}", []).append(
                min(-20.0, max(-100.0, float(frame["rssi"])))
            )
        if len(vectors) < 3:
            continue
        beacons = []
        for key, values in sorted(vectors.items()):
            beacon = catalog[key[1:]]
            beacons.append({"major": beacon.major, "minor": beacon.minor,
                            "rssi": statistics.median(values), "n": len(values)})
        truth[segment["pointId"]] = {"floorId": point["floorId"],
                                     "x": point["x"], "y": point["y"]}
        heading_source = segment.get("headingSource")
        if legacy_as_manual and heading_source != "manual-wall":
            heading_source = "manual-wall"
        records.append({
            "fpId": point["pointId"], "coordinates": [point["x"], point["y"]],
            "floor": point["floorId"], "collectedAt": _iso(segment["startedAtEpoch"]),
            "orientation": segment["orientation"],
            "headingSource": heading_source or "compass-legacy",
            "beacons": beacons,
        })
    payload = {"type": fingerprint_library.FP_EXPORT_TYPE,
               "schemaVersion": fingerprint_library.FP_EXPORT_SCHEMA,
               "mapVersion": pkg.mapVersion, "dataset": "eval-T4-direction",
               "records": records}
    return payload, truth


def _rssi_vector(segment: dict, pkg: Any, parity: int | None = None) -> list[Any]:
    """整段 RSSI → 实况观测（与 /field/replay 同口径：逐信标中位数）。

    `parity` 非空时只取对应奇偶性的帧（折半自检用）。
    """
    catalog = {b.beaconId: b for b in pkg.beacons}
    buckets: dict[str, list[float]] = {}
    for index, frame in enumerate(segment["rssi"]):
        if parity is not None and index % 2 != parity:
            continue
        beacon = catalog.get(frame["beacon"])
        if beacon is None or beacon.major is None or beacon.minor is None:
            continue
        buckets.setdefault(beacon.beaconId, []).append(
            min(-20.0, max(-100.0, float(frame["rssi"])))
        )
    return [SimpleNamespace(beaconId=key, rssi=round(statistics.median(values)))
            for key, values in sorted(buckets.items())]


def _arm(hit, reason, observations: list[Any], truth: dict) -> Arm:
    if hit is None:
        return Arm(False, None, None, reason)
    error = None
    if hit.floor_id == truth["floorId"]:
        error = ((hit.x - truth["x"]) ** 2 + (hit.y - truth["y"]) ** 2) ** 0.5
    return Arm(True, None if error is None else round(error, 3), hit.rmse_db, reason)


def _summary(values: list[float]) -> dict:
    if not values:
        return {"n": 0, "mean": None, "median": None}
    return {"n": len(values), "mean": round(statistics.mean(values), 3),
            "median": round(statistics.median(values), 3)}


def evaluate(db_path: Path, map_path: Path, suspend_radius_m: float,
             split_halves: bool = False, library_parity: int = 0,
             softness: float = 0.5, legacy_as_manual: bool = False,
             only_manual: bool = False) -> dict:
    pkg, _digest = load_map_package(map_path)
    segments, plans = _load_segments(db_path)
    # --only-manual：库与测试点都只取 manual-wall 段，代表全量重采后的口径；
    # 默认则保留 legacy 段（仅池化），贴近「新点有扇区、旧点无扇区」的生产现状。
    if only_manual:
        segments = [s for s in segments if s.get("headingSource") == "manual-wall"]
    if not segments:
        raise SystemExit("没有可用的 T4（FP）完整段")
    library_parity_value = library_parity if split_halves else None
    test_parity = 1 - library_parity if split_halves else None
    payload, truth = build_export(segments, plans, pkg, library_parity_value,
                                  legacy_as_manual)
    content = json.dumps(payload, ensure_ascii=False)

    init_engine("sqlite://")
    Base.metadata.create_all(get_engine())
    try:
        with session_scope() as db:
            summary = fingerprint_library.ingest_export(
                db, file_name="eval-direction.json", content=content, operator="eval")
            db.commit()
            version = summary["version"]
            frozen = {"libraryVersion": version,
                      "minOverlap": fingerprint_library.MATCH_MIN_OVERLAP,
                      "maxRmse": fingerprint_library.MATCH_MAX_RMSE_DB,
                      "confidenceRmse": fingerprint_library.MATCH_CONFIDENCE_RMSE_DB,
                      "minConfidence": fingerprint_library.MATCH_MIN_CONFIDENCE,
                      "minMargin": 0.0}
            rows = []
            # 点位级口径：同点同朝向只保留最新一段作为测试观测，避免多轮采集重复计权。
            # 指纹库仍按传入的全部段构建（含 --only-manual 过滤与池化融合语义）。
            latest_by_key: dict[tuple[str, str], dict] = {}
            for segment in segments:
                key = (segment["pointId"], segment["orientation"])
                previous = latest_by_key.get(key)
                if previous is None or segment["startedAtEpoch"] >= previous["startedAtEpoch"]:
                    latest_by_key[key] = segment
            for segment in latest_by_key.values():
                point_id = segment["pointId"]
                point_truth = truth.get(point_id)
                if point_truth is None:
                    continue
                suspended = fingerprint_library.fp_ids_near(
                    db, version=version,
                    points=[(point_truth["floorId"], point_truth["x"], point_truth["y"])],
                    radius_m=suspend_radius_m)
                observations = _rssi_vector(segment, pkg, test_parity)
                suspended_ids = set(suspended)
                pooled, pooled_reason, _ = fingerprint_library.query_with_diagnostics(
                    db, pkg=pkg, beacons=observations, frozen=frozen,
                    exclude_fp_ids=suspended_ids)
                # 四向全匹配：不依赖 heading（λ=0）。
                directional, dir_reason, _ = fingerprint_library.query_with_diagnostics(
                    db, pkg=pkg, beacons=observations, frozen=frozen,
                    exclude_fp_ids=suspended_ids, directional=True)
                # 软约束臂：按该段朝向施加 λ·|wrap180(θ−h)|/180° 罚项（实验项）。
                heading = fingerprint_library.ORIENTATION_DEGREES[segment["orientation"]]
                soft, soft_reason, _ = fingerprint_library.query_with_diagnostics(
                    db, pkg=pkg, beacons=observations, frozen=frozen,
                    exclude_fp_ids=suspended_ids, directional=True,
                    heading_deg=heading, heading_softness=softness)
                oracle, oracle_reason, _, oracle_sector = fingerprint_library.query_oracle(
                    db, pkg=pkg, beacons=observations, frozen=frozen,
                    exclude_fp_ids=suspended_ids)
                rows.append({
                    "pointId": point_id, "orientation": segment["orientation"],
                    "suspended": suspended, "oracleSector": oracle_sector,
                    "arms": {
                        "pooled": _arm(pooled, pooled_reason, observations, point_truth),
                        "directional": _arm(directional, dir_reason, observations, point_truth),
                        "soft": _arm(soft, soft_reason, observations, point_truth),
                        "oracle": _arm(oracle, oracle_reason, observations, point_truth),
                    },
                })
    finally:
        dispose_engine()

    report = {"libraryVersion": version, "suspendRadiusM": suspend_radius_m,
              "splitHalves": split_halves, "softness": softness,
              "legacyAsManual": legacy_as_manual, "onlyManual": only_manual,
              "testUnit": "point-orientation",
              "records": len(payload["records"]), "checkpoints": len(rows),
              "overall": _aggregate(rows), "byOrientation": {}}
    for orientation in fingerprint_library.ORIENTATIONS:
        subset = [row for row in rows if row["orientation"] == orientation]
        report["byOrientation"][orientation] = _aggregate(subset)
    report["details"] = rows
    return report


ARMS = ("pooled", "directional", "soft", "oracle")


def _aggregate(rows: list[dict]) -> dict:
    result = {}
    for name in ARMS:
        arms = [row["arms"][name] for row in rows]
        hits = [arm for arm in arms if arm.matched]
        hit_errors = [arm.error_m for arm in hits if arm.error_m is not None]
        all_errors = [arm.error_m if arm.error_m is not None else None for arm in arms]
        result[name] = {
            "matchRate": round(len(hits) / len(arms), 3) if arms else None,
            "floorCorrectRate": (round(sum(1 for arm in hits if arm.error_m is not None)
                                       / len(hits), 3) if hits else None),
            "hitError": _summary(hit_errors),
            "within1m": (round(sum(1 for value in hit_errors if value <= 1.0)
                               / len(hit_errors), 3) if hit_errors else None),
            "within2m": (round(sum(1 for value in hit_errors if value <= 2.0)
                               / len(hit_errors), 3) if hit_errors else None),
            "errors": [None if arm.error_m is None else arm.error_m for arm in arms],
            "reasons": _reasons(arms),
            "all": all_errors,
        }
    return result


def _reasons(arms: list[Arm]) -> dict:
    counts: dict[str, int] = {}
    for arm in arms:
        if not arm.matched and arm.reason:
            counts[arm.reason] = counts.get(arm.reason, 0) + 1
    return counts


def _print(report: dict) -> None:
    print(f"指纹库版本 {report['libraryVersion']} · 记录 {report['records']} · "
          f"检查点 {report['checkpoints']} · 挂起半径 {report['suspendRadiusM']} m")
    for scope, block in (("全部", report["overall"]),
                         *((f"朝向 {key}", value) for key, value in report["byOrientation"].items())):
        print(f"\n[{scope}]")
        for name in ARMS:
            data = block[name]
            print(f"  {name:<11} 命中率 {data['matchRate']} · 命中均误差 "
                  f"{data['hitError']['mean']} m · 中位 {data['hitError']['median']} m"
                  f" · ≤1m {data['within1m']} · 未命中原因 {data['reasons']}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", type=Path, default=BACKEND_DIR / ".local" / "pathai.db")
    parser.add_argument("--map", type=Path, default=None,
                        help="地图包 JSON；缺省取 maps_data 下最新版本")
    parser.add_argument("--suspend-radius-m", type=float, default=SUSPEND_RADIUS_M)
    parser.add_argument("--split-halves", action="store_true",
                        help="折半自检：奇偶帧分别用于建库与测试，避免同段泄漏")
    parser.add_argument("--library-parity", type=int, choices=(0, 1), default=0,
                        help="折半自检时用于建库的帧序号奇偶性（测试用另一半）")
    parser.add_argument("--softness", type=float, default=0.5,
                        help="软约束臂的 λ（实验项；罚项 = λ·|wrap180(θ−h)|/180°）")
    parser.add_argument("--legacy-as-manual", action="store_true",
                        help="把旧段（compass-legacy）临时视为 manual-wall 建库，"
                             "仅用于折半自举 sanity check，不进结论")
    parser.add_argument("--only-manual", action="store_true",
                        help="库与测试点只取 headingSource=manual-wall 的段，"
                             "代表全量重采后所有点都有扇区的口径")
    parser.add_argument("--out", type=Path, default=None, help="可选：输出 JSON 报告路径")
    args = parser.parse_args()

    map_path = args.map
    if map_path is None:
        maps_dir = BACKEND_DIR / "maps_data" / SITE
        candidates = sorted(maps_dir.glob("*.json"))
        if not candidates:
            raise SystemExit(f"找不到地图包：{maps_dir}")
        map_path = candidates[-1]
    report = evaluate(args.db, map_path, args.suspend_radius_m, args.split_halves,
                      args.library_parity, args.softness, args.legacy_as_manual,
                      args.only_manual)
    _print(report)
    if args.out is not None:
        args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n报告已写入 {args.out}")


if __name__ == "__main__":
    main()
