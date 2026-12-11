# -*- coding: utf-8 -*-
"""指纹库：导出入库、版本化、按点聚合与在线匹配。

设计要点（本轮新增：版本保留 + 删除语义）：
- 写入接口（ingest/rollback）走 _CONFIG_WRITE：需 admin/tester 会话 + CSRF 与私网限制；只读接口沿用私网限制；
- 每次有效入库生成不可变版本，原始记录与聚合向量都按版本保存，便于追溯/回滚；
- 幂等：同一内容哈希直接复用旧版本，不写库、不切 active；墓碑重复应用不产生新版本；
- 合并：以 (fpId, collectedAt) 为键做增量 upsert，未出现在本批次的点保留；
  同键内容变化以本次为准并计入 updated（旧字段 conflict 保留同值）；
- 删除：只接受显式墓碑 deletions[]（fpId + collectedAt + 内容哈希），
  绝不把「本批未出现」推断为删除（分批采集不会误删整层）；
- 整层重采：必须显式 mode=replaceFloor + replaceFloors，作用域仅限所选楼层；
- 保留策略：只保留最近 10 个版本的明细，最老的非 active 版本在同一事务内裁剪明细、
  保留摘要行（审计可追溯）；active 版本永不裁剪；回滚到已裁剪版本报 VERSION_EXPIRED。
- 查询：对 active 版本的聚合向量做最近邻，阈值不满足时返回原因，由调用方回退三点定位。
"""
from __future__ import annotations

import hashlib
import json
import math
import secrets
import statistics
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from pathai_backend.config import DEFAULT_FINGERPRINT_MIN_MARGIN_DB
from pathai_backend.models import (
    FieldRecord,
    FingerprintLibraryPoint,
    FingerprintLibraryPointer,
    FingerprintLibraryRecord,
    FingerprintLibrarySector,
    FingerprintLibraryVersion,
)

FP_EXPORT_TYPE = "ble_fingerprint_collection"
#: 当前导出 schema；同时兼容 1.1.0（无 deletions/mode）与 1.2.0（无信标样本数 n）。
FP_EXPORT_SCHEMA = "1.3.0"
FP_EXPORT_SCHEMA_ACCEPTED = ("1.1.0", "1.2.0", "1.3.0")
DEFAULT_SITE_ID = "school-building-01"

#: 单条记录信标上限（导出器每 2s 窗口最多解析出的信标数远小于此值）。
MAX_BEACONS_PER_RECORD = 64
#: 单次入库记录上限（按 2109 点 × 5 次留足余量）。
MAX_RECORDS_PER_INGEST = 20000
#: 单次入库墓碑上限（与记录同量级）。
MAX_DELETIONS_PER_INGEST = 20000

#: 版本保留窗口：最近 10 个版本的明细保留；更老的非 active 版本只留摘要行。
RETAIN_VERSION_COUNT = 10
#: 单版本明细的实测估算（记录 + 聚合向量 + 索引），用于对外说明存储占用。
ESTIMATED_BYTES_PER_VERSION = 5_200_000

#: 入库模式。
MODE_MERGE = "merge"
MODE_REPLACE_FLOOR = "replaceFloor"
INGEST_MODES = (MODE_MERGE, MODE_REPLACE_FLOOR)

#: 匹配门槛：重叠、RMSE、置信度、与次优的差距。
MATCH_MIN_OVERLAP = 3
MATCH_MAX_RMSE_DB = 8.0
MATCH_MIN_CONFIDENCE = 0.55
MATCH_CONFIDENCE_RMSE_DB = 20.0

#: 四向扇区：采集者面向的地图方向（N=0°、E=90°、S=180°、W=270°）。
ORIENTATIONS = ("N", "E", "S", "W")
ORIENTATION_DEGREES = {"N": 0.0, "E": 90.0, "S": 180.0, "W": 270.0}
#: 扇区半宽：heading 与扇区中心夹角超过该值即视为边界（回退池化）。
SECTOR_HALF_WIDTH_DEG = 45.0


class FingerprintLibraryError(Exception):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


@dataclass(frozen=True)
class FingerprintMatch:
    library_version: str
    fp_id: str
    floor_id: str
    x: float
    y: float
    rmse_db: float
    confidence: float
    overlap: int
    margin_db: float


def beacon_key(beacon: dict[str, Any]) -> str:
    """记录/地图信标统一键：major:minor（uuid 全场一致，不重复占用体积）。"""
    return f"{int(beacon['major'])}:{int(beacon['minor'])}"


def normalize_orientation(value: Any) -> str | None:
    """朝向归一：接受 N/E/S/W 或 0/90/180/270，其余返回 None（视为未标注）。"""
    if isinstance(value, str):
        text = value.strip().upper()
        if text in ORIENTATION_DEGREES:
            return text
        try:
            value = float(text)
        except ValueError:
            return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        deg = float(value)
        if not math.isfinite(deg):
            return None
        deg %= 360.0
        for name, center in ORIENTATION_DEGREES.items():
            if abs(deg - center) < 1e-6:
                return name
    return None


def sector_for_heading(heading_deg: float | None) -> str | None:
    """地图系 heading → 最近扇区；缺失/非有限/恰在扇区边界时返回 None（回退池化）。"""
    if heading_deg is None or isinstance(heading_deg, bool):
        return None
    try:
        deg = float(heading_deg)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(deg):
        return None
    deg %= 360.0
    best_name: str | None = None
    best_diff = float("inf")
    for name, center in ORIENTATION_DEGREES.items():
        # 环形夹角：0/360 不跨界。
        diff = abs((deg - center + 180.0) % 360.0 - 180.0)
        if diff < best_diff:
            best_name, best_diff = name, diff
    # 恰在扇区边界（±45°）：不猜方向，回退池化。
    if best_name is None or abs(best_diff - SECTOR_HALF_WIDTH_DEG) < 1e-6:
        return None
    return best_name


def record_sha(record: dict[str, Any]) -> str:
    """记录内容哈希（墓碑/对账清单共用；客户端 tombstones.ts 同口径）。

    口径：fpId|collectedAt|floor|x(2位),y(2位)|major:minor:rssi(1位) 按信标键排序。
    只哈希会进入向量语义的字段，避免 relCoordinates 等冗余字段造成假差异。
    """
    beacons = sorted(
        record["beacons"], key=lambda b: (int(b["major"]), int(b["minor"]))
    )
    beacon_text = ",".join(
        f"{int(b['major'])}:{int(b['minor'])}:{float(b['rssi']):.1f}" for b in beacons
    )
    x, y = record["coordinates"]
    text = "|".join(
        [
            str(record["fpId"]),
            str(record["collectedAt"]),
            str(int(record["floor"])),
            f"{float(x):.2f},{float(y):.2f}",
            beacon_text,
        ]
    )
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _parse_content(content: str) -> dict[str, Any]:
    if not isinstance(content, str) or content.strip() == "":
        raise FingerprintLibraryError(400, "EMPTY_CONTENT", "入库内容为空")
    try:
        payload = json.loads(content)
    except json.JSONDecodeError as exc:
        raise FingerprintLibraryError(400, "INVALID_JSON", f"JSON 解析失败：{exc.msg}") from exc
    if not isinstance(payload, dict):
        raise FingerprintLibraryError(400, "INVALID_PAYLOAD", "入库内容必须是 JSON 对象")
    if payload.get("type") != FP_EXPORT_TYPE:
        raise FingerprintLibraryError(
            400, "INVALID_TYPE", f"样本类型必须是 {FP_EXPORT_TYPE}"
        )
    if payload.get("schemaVersion") not in FP_EXPORT_SCHEMA_ACCEPTED:
        raise FingerprintLibraryError(
            400,
            "INVALID_SCHEMA",
            "schemaVersion 必须是 " + " / ".join(FP_EXPORT_SCHEMA_ACCEPTED),
        )
    records = payload.get("records")
    if not isinstance(records, list):
        raise FingerprintLibraryError(400, "EMPTY_RECORDS", "records 必须是数组")
    if len(records) > MAX_RECORDS_PER_INGEST:
        raise FingerprintLibraryError(
            413, "TOO_MANY_RECORDS", f"记录数超过上限 {MAX_RECORDS_PER_INGEST}"
        )
    deletions = payload.get("deletions", [])
    if deletions is None:
        deletions = []
    if not isinstance(deletions, list):
        raise FingerprintLibraryError(400, "INVALID_DELETIONS", "deletions 必须是数组")
    if len(deletions) > MAX_DELETIONS_PER_INGEST:
        raise FingerprintLibraryError(
            413, "TOO_MANY_DELETIONS", f"墓碑数超过上限 {MAX_DELETIONS_PER_INGEST}"
        )
    mode = payload.get("mode", MODE_MERGE)
    if not isinstance(mode, str) or mode not in INGEST_MODES:
        raise FingerprintLibraryError(
            400, "INVALID_MODE", "mode 必须是 merge / replaceFloor"
        )
    replace_floors = payload.get("replaceFloors", [])
    if replace_floors is None:
        replace_floors = []
    if not isinstance(replace_floors, list) or any(
        not isinstance(f, (str, int)) for f in replace_floors
    ):
        raise FingerprintLibraryError(
            400, "INVALID_REPLACE_FLOORS", "replaceFloors 必须是楼层数组"
        )
    replace_floors = [str(int(f)) for f in replace_floors]
    if mode == MODE_REPLACE_FLOOR and not replace_floors:
        raise FingerprintLibraryError(
            400, "MISSING_REPLACE_FLOORS", "replaceFloor 模式必须显式指定楼层"
        )
    if mode == MODE_REPLACE_FLOOR and deletions:
        raise FingerprintLibraryError(
            400,
            "INVALID_MODE_COMBINATION",
            "replaceFloor 模式不接受 deletions（整层作用域已含删除语义）",
        )
    if not records and not deletions and not replace_floors:
        raise FingerprintLibraryError(
            400, "EMPTY_RECORDS", "records 与 deletions 不能同时为空"
        )
    return {
        "payload": payload,
        "records": records,
        "deletions": deletions,
        "mode": mode,
        "replace_floors": sorted(set(replace_floors)),
    }


def _normalize_record(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise FingerprintLibraryError(400, "INVALID_RECORD", "record 必须是对象")
    fp_id = raw.get("fpId")
    if not isinstance(fp_id, str) or not fp_id or len(fp_id) > 32:
        raise FingerprintLibraryError(400, "INVALID_FP_ID", "fpId 缺失或过长")
    collected_at = raw.get("collectedAt")
    if not isinstance(collected_at, str) or not collected_at:
        raise FingerprintLibraryError(400, "INVALID_TIME", f"{fp_id} 缺少 collectedAt")
    coordinates = raw.get("coordinates")
    if (
        not isinstance(coordinates, list)
        or len(coordinates) != 2
        or not all(isinstance(v, (int, float)) for v in coordinates)
    ):
        raise FingerprintLibraryError(400, "INVALID_COORDS", f"{fp_id} coordinates 非法")
    floor = raw.get("floor")
    if not isinstance(floor, (int, str)) and not isinstance(floor, float):
        raise FingerprintLibraryError(400, "INVALID_FLOOR", f"{fp_id} floor 非法")
    beacons = raw.get("beacons")
    if not isinstance(beacons, list) or not beacons:
        raise FingerprintLibraryError(400, "EMPTY_BEACONS", f"{fp_id} 没有信标观测")
    if len(beacons) > MAX_BEACONS_PER_RECORD:
        raise FingerprintLibraryError(400, "TOO_MANY_BEACONS", f"{fp_id} 信标数超限")
    clean: list[dict[str, Any]] = []
    for b in beacons:
        if not isinstance(b, dict):
            raise FingerprintLibraryError(400, "INVALID_BEACON", f"{fp_id} 信标项非法")
        major, minor, rssi = b.get("major"), b.get("minor"), b.get("rssi")
        if not isinstance(major, int) or not isinstance(minor, int):
            raise FingerprintLibraryError(400, "INVALID_BEACON_ID", f"{fp_id} major/minor 非法")
        if not isinstance(rssi, (int, float)) or not (-120 <= rssi <= -10):
            raise FingerprintLibraryError(400, "INVALID_RSSI", f"{fp_id} RSSI 越界")
        item: dict[str, Any] = {
            "major": major,
            "minor": minor,
            "rssi": float(rssi),
        }
        # 保留原始字段供审计；查询只用 major/minor/rssi
        for k in ("uuid", "txPower", "accuracy"):
            if k in b:
                item[k] = b[k]
        # L1（schema 1.3.0）：聚合窗口内该信标的样本条数。
        # 旧导出的记录没有该字段 → 保持缺失（未知），不得补 0；
        # 该字段参与 _canonical_sha，若在此丢弃会导致新数据被判重复入库。
        n = b.get("n")
        if isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= 10_000:
            item["n"] = n
        clean.append(item)
    normalized: dict[str, Any] = {
        "fpId": fp_id,
        "floor": str(int(floor)),
        "coordinates": [float(coordinates[0]), float(coordinates[1])],
        "collectedAt": collected_at,
        "beacons": clean,
    }
    # 四向采集的朝向（可选）：旧导出无该字段 → 保持缺失，不改变既有内容哈希。
    orientation = normalize_orientation(raw.get("orientation"))
    if orientation is not None:
        normalized["orientation"] = orientation
    # §7.2/D17 方向标签来源（可选）：仅 manual-wall 段允许生成方向扇区；
    # 旧导出缺失 → 视为 compass-legacy（仅池化），保持内容哈希口径不变。
    heading_source = raw.get("headingSource")
    if isinstance(heading_source, str) and heading_source in (
        "manual-wall", "compass-legacy", "unknown"
    ):
        normalized["headingSource"] = heading_source
    # 采集时的网格/参数版本（可选）：用于入库版本追溯
    for field in ("gridVersion", "paramsVersion"):
        value = raw.get(field)
        if isinstance(value, str) and value:
            normalized[field] = value[:40]
    return normalized


def _normalize_tombstone(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise FingerprintLibraryError(400, "INVALID_TOMBSTONE", "deletion 必须是对象")
    fp_id = raw.get("fpId")
    collected_at = raw.get("collectedAt")
    if not isinstance(fp_id, str) or not fp_id or len(fp_id) > 32:
        raise FingerprintLibraryError(400, "INVALID_TOMBSTONE", "墓碑 fpId 缺失或过长")
    if not isinstance(collected_at, str) or not collected_at:
        raise FingerprintLibraryError(400, "INVALID_TOMBSTONE", f"{fp_id} 墓碑缺少 collectedAt")
    content_sha = raw.get("contentSha256")
    if content_sha is not None:
        if not isinstance(content_sha, str) or len(content_sha) != 64:
            raise FingerprintLibraryError(
                400, "INVALID_TOMBSTONE", f"{fp_id} 墓碑 contentSha256 非法"
            )
        content_sha = content_sha.lower()
    floor = raw.get("floor")
    return {
        "fpId": fp_id,
        "collectedAt": collected_at,
        "contentSha256": content_sha,
        "floor": str(int(floor)) if isinstance(floor, (int, str, float)) else None,
    }


def _canonical_sha(
    records: list[dict[str, Any]],
    deletions: list[dict[str, Any]],
    mode: str,
    replace_floors: list[str],
) -> str:
    """幂等键：完整覆盖记录、墓碑、模式与楼层作用域。"""
    ordered_records = sorted(records, key=lambda r: (r["fpId"], r["collectedAt"]))
    ordered_deletions = sorted(
        deletions, key=lambda d: (d["fpId"], d["collectedAt"])
    )
    canonical = json.dumps(
        {
            "records": ordered_records,
            "deletions": ordered_deletions,
            "mode": mode,
            "replaceFloors": sorted(replace_floors),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _version_id() -> str:
    # 微秒级时间前缀：字符串字典序 = 创建顺序，保留裁剪的“最老/最新”判定稳定。
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f")
    return f"fpl-{stamp}-{secrets.token_hex(3)}"


#: 进程内 active 指针缓存（site_id → version_id | None）：查询热点路径省掉
#: pointer 主键查询；单进程部署，ingest/rollback 更新指针时同步刷新。
_ACTIVE_POINTER_CACHE: dict[str, str | None] = {}

#: 缓存未命中哨兵（区别于「已知无 active」的 None）。
_MISS = object()


def reset_active_pointer_cache() -> None:
    """清空 active 指针缓存（测试换库/多进程部署时调用）。"""
    _ACTIVE_POINTER_CACHE.clear()


def _cache_pointer(site_id: str, version_id: str | None) -> None:
    _ACTIVE_POINTER_CACHE[site_id] = version_id


def active_version(session: Session, site_id: str) -> FingerprintLibraryVersion | None:
    version_id = _ACTIVE_POINTER_CACHE.get(site_id, _MISS)
    if version_id is _MISS:
        pointer = session.get(FingerprintLibraryPointer, site_id)
        version_id = pointer.version if pointer is not None else None
        _cache_pointer(site_id, version_id)
    if version_id is None:
        return None
    return session.get(FingerprintLibraryVersion, version_id)


def _epoch_iso(epoch: int | None) -> str | None:
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


def _version_summary(
    row: FingerprintLibraryVersion,
    *,
    duplicated: bool = False,
    active: bool = True,
    no_changes: bool = False,
) -> dict[str, Any]:
    return {
        "version": row.version,
        "siteId": row.site_id,
        "recordCount": row.record_count,
        "fpCount": row.fp_count,
        "insertedCount": row.inserted_count,
        "updatedCount": row.updated_count,
        "conflictCount": row.conflict_count,
        "deletedCount": row.deleted_count,
        "retainedCount": row.retained_count,
        "previousCount": row.previous_count,
        "mode": row.ingest_mode,
        "replaceFloors": json.loads(row.replace_floors_json)
        if row.replace_floors_json
        else [],
        "operator": row.operator,
        "device": json.loads(row.device_json) if row.device_json else None,
        "appVersion": row.app_version,
        "mapVersion": row.map_version,
        "gridVersion": row.grid_version,
        "paramsVersion": row.params_version,
        "coordinateFrameVersion": row.coordinate_frame_version,
        "sourceFileName": row.source_file_name,
        "createdAt": datetime.fromtimestamp(
            row.created_at_epoch, tz=timezone.utc
        ).isoformat(),
        "active": active,
        "duplicated": duplicated,
        "noChanges": no_changes,
        "detailsPruned": bool(row.details_pruned),
        "prunedAt": _epoch_iso(row.pruned_at_epoch),
    }


def _existing_records(
    session: Session, version: FingerprintLibraryVersion | None
) -> dict[tuple[str, str], dict[str, Any]]:
    if version is None:
        return {}
    rows = session.scalars(
        select(FingerprintLibraryRecord).where(
            FingerprintLibraryRecord.version == version.version
        )
    ).all()
    return {
        (row.fp_id, row.collected_at): json.loads(row.record_json)
        for row in rows
    }


def _aggregate_points(
    records: dict[tuple[str, str], dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """按点聚合：返回 (池化点, 四向扇区)。

    - 池化点始终生成，默认查询行为与旧版本一致；
    - 扇区仅由 `headingSource='manual-wall'` 的记录生成（§7.2/D17，同点位同朝向取
      中位 RSSI）；compass-legacy/旧数据（无标记）只进池化点，禁止写入扇区表。
      旧数据没有朝向 → 扇区为空，方向模式查询自动回退池化。
    """
    grouped: dict[str, list[dict[str, Any]]] = {}
    for record in records.values():
        grouped.setdefault(record["fpId"], []).append(record)
    points: list[dict[str, Any]] = []
    sectors: list[dict[str, Any]] = []
    for fp_id, items in grouped.items():
        buckets: dict[str, list[float]] = {}
        floor_id = items[0]["floor"]
        x, y = items[0]["coordinates"]
        for item in items:
            for beacon in item["beacons"]:
                buckets.setdefault(beacon_key(beacon), []).append(float(beacon["rssi"]))
        vector = {key: round(float(statistics.median(vals)), 1) for key, vals in buckets.items()}
        points.append(
            {
                "fpId": fp_id,
                "floorId": floor_id,
                "x": float(x),
                "y": float(y),
                "recordCount": len(items),
                "beaconCount": len(vector),
                "vector": vector,
            }
        )
        # 扇区：仅人工对齐段，按朝向分组，同一朝向多条记录取中位 RSSI。
        by_orientation: dict[str, list[dict[str, Any]]] = {}
        for item in items:
            orientation = item.get("orientation")
            if orientation is None or item.get("headingSource") != "manual-wall":
                continue
            by_orientation.setdefault(orientation, []).append(item)
        for orientation, sector_items in by_orientation.items():
            sector_buckets: dict[str, list[float]] = {}
            for item in sector_items:
                for beacon in item["beacons"]:
                    sector_buckets.setdefault(beacon_key(beacon), []).append(
                        float(beacon["rssi"])
                    )
            sector_vector = {
                key: round(float(statistics.median(vals)), 1)
                for key, vals in sector_buckets.items()
            }
            sectors.append(
                {
                    "fpId": fp_id,
                    "orientation": orientation,
                    "floorId": floor_id,
                    "x": float(x),
                    "y": float(y),
                    "recordCount": len(sector_items),
                    "beaconCount": len(sector_vector),
                    "vector": sector_vector,
                }
            )
    return points, sectors


def _dominant_version(
    records: list[dict[str, Any]], field: str
) -> str | None:
    """从记录里取出现次数最多的版本号（导出载荷无顶层版本字段时兜底）。"""
    counts: dict[str, int] = {}
    for record in records:
        value = record.get(field)
        if isinstance(value, str) and value:
            counts[value] = counts.get(value, 0) + 1
    if not counts:
        return None
    return max(counts.items(), key=lambda item: item[1])[0][:40]


def _prune_versions(
    session: Session, site_id: str, active_version_id: str, now: int
) -> list[str]:
    """保留最近 RETAIN_VERSION_COUNT 个版本的明细；更老的只留摘要行。

    active 版本永不裁剪（即使它已不在最近窗口内，例如回滚到旧版本后）。
    返回本次被裁剪明细的版本号列表。
    """
    rows = session.scalars(
        select(FingerprintLibraryVersion)
        .where(FingerprintLibraryVersion.site_id == site_id)
        .order_by(
            FingerprintLibraryVersion.created_at_epoch.desc(),
            FingerprintLibraryVersion.version.desc(),
        )
    ).all()
    pruned: list[str] = []
    retained_for_experiments = {
        json.loads(payload)["C"]["libraryVersion"]
        for payload in session.scalars(select(FieldRecord.payload).where(FieldRecord.kind == "config"))
    }
    non_active_seen = 0
    for row in rows:
        if row.version == active_version_id:
            continue
        non_active_seen += 1
        # 窗口内保留：active 占 1 个名额，其余按最新顺序补足。
        if non_active_seen <= RETAIN_VERSION_COUNT - 1:
            continue
        if row.details_pruned or row.version in retained_for_experiments:
            continue
        session.execute(
            delete(FingerprintLibraryRecord).where(
                FingerprintLibraryRecord.version == row.version
            )
        )
        session.execute(
            delete(FingerprintLibraryPoint).where(
                FingerprintLibraryPoint.version == row.version
            )
        )
        session.execute(
            delete(FingerprintLibrarySector).where(
                FingerprintLibrarySector.version == row.version
            )
        )
        row.details_pruned = True
        row.pruned_at_epoch = now
        pruned.append(row.version)
    return pruned


def ingest_export(
    session: Session,
    *,
    site_id: str = DEFAULT_SITE_ID,
    file_name: str,
    content: str,
    operator: str | None = None,
) -> dict[str, Any]:
    """入库一份导出 JSON；返回版本摘要。调用方负责提交事务。"""
    parsed = _parse_content(content)
    payload = parsed["payload"]
    records = [_normalize_record(r) for r in parsed["records"]]
    deletions = [_normalize_tombstone(d) for d in parsed["deletions"]]
    mode = parsed["mode"]
    replace_floors = parsed["replace_floors"]
    sha = _canonical_sha(records, deletions, mode, replace_floors)

    duplicate = session.scalar(
        select(FingerprintLibraryVersion)
        .where(
            FingerprintLibraryVersion.content_sha256 == sha,
            # 幂等键按场所隔离：同内容入库到不同场所各自成版本
            FingerprintLibraryVersion.site_id == site_id,
        )
        .order_by(FingerprintLibraryVersion.created_at_epoch.desc())
    )
    if duplicate is not None:
        if duplicate.details_pruned:
            # 同内容但旧明细已被裁剪：摘要行不再能作为幂等依据（不可查询/回滚），
            # 删除旧摘要后按新版本重建（内容等价，避免唯一约束冲突）。
            session.delete(duplicate)
            session.flush()
        else:
            pointer = session.get(FingerprintLibraryPointer, site_id)
            return _version_summary(
                duplicate,
                duplicated=True,
                active=pointer is not None and pointer.version == duplicate.version,
            )

    current = active_version(session, site_id)
    previous = _existing_records(session, current)
    previous_count = len(previous)
    merged = dict(previous)
    incoming = {(r["fpId"], r["collectedAt"]): r for r in records}

    deleted = 0
    # 1) 整层重采：仅清理所选楼层中「本批未再次提供」的记录。
    if mode == MODE_REPLACE_FLOOR:
        floors = set(replace_floors)
        for key, record in previous.items():
            if record["floor"] in floors and key not in incoming:
                merged.pop(key, None)
                deleted += 1

    # 2) 墓碑：显式删除，重复应用幂等（键已不存在时跳过）。
    tombstone_keys = {(d["fpId"], d["collectedAt"]) for d in deletions}
    overlap = tombstone_keys & set(incoming)
    if overlap:
        raise FingerprintLibraryError(
            400,
            "DELETION_CONFLICT",
            f"墓碑与本次记录指向同一键：{sorted(overlap)[0][0]}",
        )
    for tombstone in deletions:
        key = (tombstone["fpId"], tombstone["collectedAt"])
        old = merged.get(key)
        if old is None:
            continue
        expected = tombstone["contentSha256"]
        if expected is not None and record_sha(old) != expected:
            raise FingerprintLibraryError(
                409,
                "TOMBSTONE_MISMATCH",
                f"墓碑内容哈希与库中记录不一致：{key[0]}，请重新对账后再入库",
            )
        merged.pop(key, None)
        deleted += 1

    # 3) 合并入库：未出现的记录永远保留（分批采集不误删）。
    inserted = 0
    updated = 0
    for key, record in incoming.items():
        old = merged.get(key)
        if old is None:
            inserted += 1
        elif json.dumps(old, sort_keys=True) != json.dumps(record, sort_keys=True):
            updated += 1
        merged[key] = record
    retained = len(merged) - inserted - updated

    if inserted == 0 and updated == 0 and deleted == 0:
        # 墓碑重放 / 无变化入库：不产生空版本，直接返回当前 active（幂等）。
        if current is not None:
            summary = _version_summary(current, duplicated=True, no_changes=True)
            summary["prunedVersions"] = []
            return summary
        raise FingerprintLibraryError(
            409, "NO_ACTIVE_LIBRARY", "指纹库为空，本次入库没有任何可应用的变更"
        )

    version_id = _version_id()
    now = int(datetime.now(timezone.utc).timestamp())
    points, sectors = _aggregate_points(merged)
    row = FingerprintLibraryVersion(
        version=version_id,
        site_id=site_id,
        content_sha256=sha,
        source_file_name=file_name[:160],
        dataset=str(payload.get("dataset") or "routes")[:32],
        record_count=len(merged),
        fp_count=len(points),
        inserted_count=inserted,
        updated_count=updated,
        conflict_count=updated,
        deleted_count=deleted,
        retained_count=retained,
        previous_count=previous_count,
        ingest_mode=mode,
        replace_floors_json=json.dumps(replace_floors) if replace_floors else None,
        details_pruned=False,
        operator=operator or payload.get("operator"),
        device_json=json.dumps(payload.get("device"), ensure_ascii=False)
        if payload.get("device") is not None
        else None,
        app_version=str(payload.get("appVersion") or "")[:32] or None,
        map_version=str(payload.get("mapVersion") or "")[:32] or None,
        grid_version=str(payload["gridVersion"])[:40]
        if payload.get("gridVersion")
        else _dominant_version(records, "gridVersion"),
        params_version=str(payload["paramsVersion"])[:40]
        if payload.get("paramsVersion")
        else _dominant_version(records, "paramsVersion"),
        # §7.2：坐标系版本（CAD +X=东、+Y=北）随库保存；旧导出缺省为 None。
        coordinate_frame_version=str(payload.get("coordinateFrameVersion") or "")[:40] or None,
        created_at_epoch=now,
    )
    session.add(row)
    for (fp_id, collected_at), record in merged.items():
        session.add(
            FingerprintLibraryRecord(
                version=version_id,
                fp_id=fp_id,
                collected_at=collected_at,
                floor_id=record["floor"],
                record_json=json.dumps(record, ensure_ascii=False, separators=(",", ":")),
            )
        )
    for point in points:
        session.add(
            FingerprintLibraryPoint(
                version=version_id,
                fp_id=point["fpId"],
                floor_id=point["floorId"],
                x=point["x"],
                y=point["y"],
                record_count=point["recordCount"],
                beacon_count=point["beaconCount"],
                vector_json=json.dumps(point["vector"], separators=(",", ":")),
            )
        )
    for sector in sectors:
        session.add(
            FingerprintLibrarySector(
                version=version_id,
                fp_id=sector["fpId"],
                orientation=sector["orientation"],
                floor_id=sector["floorId"],
                x=sector["x"],
                y=sector["y"],
                record_count=sector["recordCount"],
                beacon_count=sector["beaconCount"],
                vector_json=json.dumps(sector["vector"], separators=(",", ":")),
            )
        )
    pointer = session.get(FingerprintLibraryPointer, site_id)
    if pointer is None:
        session.add(
            FingerprintLibraryPointer(
                site_id=site_id, version=version_id, updated_at_epoch=now
            )
        )
    else:
        pointer.version = version_id
        pointer.updated_at_epoch = now
    session.flush()
    _cache_pointer(site_id, version_id)
    pruned = _prune_versions(session, site_id, version_id, now)
    summary = _version_summary(row)
    summary["prunedVersions"] = pruned
    return summary


def rollback(
    session: Session,
    *,
    site_id: str = DEFAULT_SITE_ID,
    version: str,
) -> dict[str, Any]:
    """回滚：把 active 指针切回保留窗口内的既有版本（不复制明细）。"""
    row = session.get(FingerprintLibraryVersion, version)
    if row is None or row.site_id != site_id:
        raise FingerprintLibraryError(
            404, "VERSION_NOT_FOUND", f"指纹库版本不存在：{version}"
        )
    if row.details_pruned:
        raise FingerprintLibraryError(
            409,
            "VERSION_EXPIRED",
            f"版本已过期：{version} 的明细已被保留策略裁剪，无法回滚",
        )
    now = int(datetime.now(timezone.utc).timestamp())
    pointer = session.get(FingerprintLibraryPointer, site_id)
    if pointer is None:
        session.add(
            FingerprintLibraryPointer(
                site_id=site_id, version=version, updated_at_epoch=now
            )
        )
    else:
        pointer.version = version
        pointer.updated_at_epoch = now
    session.flush()
    _cache_pointer(site_id, version)
    summary = _version_summary(row, active=True)
    summary["rolledBack"] = True
    return summary


def list_versions(
    session: Session, site_id: str = DEFAULT_SITE_ID, limit: int = 20
) -> dict[str, Any]:
    active = active_version(session, site_id)
    rows = session.scalars(
        select(FingerprintLibraryVersion)
        .where(FingerprintLibraryVersion.site_id == site_id)
        .order_by(
            FingerprintLibraryVersion.created_at_epoch.desc(),
            FingerprintLibraryVersion.version.desc(),
        )
        .limit(max(1, min(limit, 100)))
    ).all()
    all_versions = session.scalars(
        select(FingerprintLibraryVersion).where(
            FingerprintLibraryVersion.site_id == site_id
        )
    ).all()
    detail_versions = sum(1 for row in all_versions if not row.details_pruned)
    return {
        "active": _version_summary(active) if active is not None else None,
        "items": [
            _version_summary(row, active=active is not None and row.version == active.version)
            for row in rows
        ],
        #: 保留策略与存储占用说明（按实测每版本约 5.2MB 估算）。
        "retention": {
            "keepVersions": RETAIN_VERSION_COUNT,
            "versionCount": len(all_versions),
            "detailVersions": detail_versions,
            "prunedVersions": len(all_versions) - detail_versions,
            "estimatedBytesPerVersion": ESTIMATED_BYTES_PER_VERSION,
            "estimatedDetailBytes": detail_versions * ESTIMATED_BYTES_PER_VERSION,
        },
    }


def manifest(
    session: Session,
    *,
    site_id: str = DEFAULT_SITE_ID,
    version: str | None = None,
    floor: str | None = None,
) -> dict[str, Any]:
    """对账清单：fpId + collectedAt + 内容哈希（可选按楼层过滤）。"""
    if version is None or version == "active":
        row = active_version(session, site_id)
    else:
        row = session.get(FingerprintLibraryVersion, version)
    if row is None or row.site_id != site_id:
        return {
            "version": None,
            "siteId": site_id,
            "floor": floor,
            "recordCount": 0,
            "items": [],
        }
    if row.details_pruned:
        raise FingerprintLibraryError(
            409,
            "VERSION_EXPIRED",
            f"版本已过期：{row.version} 的明细已被保留策略裁剪，无法生成对账清单",
        )
    query = select(FingerprintLibraryRecord).where(
        FingerprintLibraryRecord.version == row.version
    )
    if floor is not None:
        query = query.where(FingerprintLibraryRecord.floor_id == str(floor))
    records = session.scalars(query).all()
    items = []
    for record in records:
        body = json.loads(record.record_json)
        items.append(
            {
                "fpId": record.fp_id,
                "collectedAt": record.collected_at,
                "floorId": record.floor_id,
                "contentSha256": record_sha(body),
            }
        )
    items.sort(key=lambda item: (item["fpId"], item["collectedAt"]))
    return {
        "version": row.version,
        "siteId": site_id,
        "floor": floor,
        "recordCount": len(items),
        "items": items,
    }


def _live_vectors(pkg: Any, beacons: list[Any]) -> dict[str, float]:
    catalog = {b.beaconId: b for b in pkg.beacons}
    vectors: dict[str, float] = {}
    for obs in beacons:
        beacon = catalog.get(obs.beaconId)
        if beacon is None or beacon.major is None or beacon.minor is None:
            continue
        key = f"{int(beacon.major)}:{int(beacon.minor)}"
        # 同一信标多条观测保留最强值（与三点定位去重口径一致）
        if key not in vectors or obs.rssi > vectors[key]:
            vectors[key] = float(obs.rssi)
    return vectors


@dataclass(frozen=True)
class MatchDiagnostics:
    """未命中时的可解释诊断（仅重放/评估路径使用，生产查询不构建）。"""

    library_version: str | None
    live_beacon_count: int
    excluded_count: int
    best: dict[str, Any] | None
    candidates: list[dict[str, Any]]
    confidence: float | None
    margin_db: float | None
    reason: str | None
    #: 方向模式诊断（仅方向查询构建）：扇区、扇区行数与池化回退点数。
    direction: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "libraryVersion": self.library_version,
            "liveBeaconCount": self.live_beacon_count,
            "excludedCount": self.excluded_count,
            "best": self.best,
            "candidates": self.candidates,
            "confidence": self.confidence,
            "marginDb": (None if self.margin_db is None or math.isinf(self.margin_db)
                         else round(self.margin_db, 3)),
            "reason": self.reason,
            "direction": self.direction,
        }


def _candidate(rmse: float, row: Any, overlap: int,
               coverage: float) -> dict[str, Any]:
    return {"fpId": row.fp_id, "floorId": row.floor_id, "x": row.x, "y": row.y,
            "rmseDb": round(rmse, 3), "overlap": overlap, "coverage": round(coverage, 3)}


def wrap180(deg: float) -> float:
    """环形夹角归一到 (-180, 180]。"""
    return (float(deg) + 180.0) % 360.0 - 180.0


def _diagnostics(library_version: str | None, live_count: int, excluded_count: int,
                 scored: list, reason: str | None, confidence: float | None = None,
                 margin: float | None = None,
                 direction: dict[str, Any] | None = None) -> MatchDiagnostics:
    candidates = [_candidate(*item) for item in sorted(scored, key=lambda item: item[0])[:3]]
    return MatchDiagnostics(
        library_version=library_version, live_beacon_count=live_count,
        excluded_count=excluded_count, best=candidates[0] if candidates else None,
        candidates=candidates,
        confidence=None if confidence is None else round(min(1.0, confidence), 3),
        margin_db=margin, reason=reason, direction=direction,
    )


def _match(
    session: Session,
    *,
    pkg: Any,
    beacons: list[Any],
    site_id: str,
    floor_hint: str | None,
    frozen: dict | None,
    min_margin_db: float,
    exclude_fp_ids: set[str] | None,
    collect_diagnostics: bool,
    directional: bool = False,
    heading_deg: float | None = None,
    heading_softness: float = 0.0,
    sector_filter: str | None = None,
) -> tuple[FingerprintMatch | None, str | None, MatchDiagnostics | None]:
    active = (session.get(FingerprintLibraryVersion, frozen["libraryVersion"])
              if frozen else active_version(session, site_id))
    if active is None:
        return None, "no_active_library", (
            _diagnostics(None, 0, 0, [], "no_active_library")
            if collect_diagnostics else None)
    if active.site_id != site_id or active.details_pruned:
        return None, "library_unavailable", (
            _diagnostics(active.version, 0, 0, [], "library_unavailable")
            if collect_diagnostics else None)
    min_overlap = frozen["minOverlap"] if frozen else MATCH_MIN_OVERLAP
    max_rmse = frozen["maxRmse"] if frozen else MATCH_MAX_RMSE_DB
    confidence_rmse = frozen["confidenceRmse"] if frozen else MATCH_CONFIDENCE_RMSE_DB
    min_confidence = frozen["minConfidence"] if frozen else MATCH_MIN_CONFIDENCE
    min_margin = frozen["minMargin"] if frozen else min_margin_db
    live = _live_vectors(pkg, beacons)
    if len(live) < min_overlap:
        return None, "too_few_known_beacons", (
            _diagnostics(active.version, len(live), 0, [], "too_few_known_beacons")
            if collect_diagnostics else None)

    floors = set(pkg.floors.keys())
    if floor_hint is not None and floor_hint in floors:
        floors = {floor_hint}

    rows = session.scalars(
        select(FingerprintLibraryPoint).where(
            FingerprintLibraryPoint.version == active.version
        )
    ).all()
    direction_info: dict[str, Any] | None = None
    by_fp: dict[str, dict[str, Any]] = {}
    if directional:
        # §7.2/D17 四向全匹配：候选点距离取四扇区最小 D_p = min_θ D_{p,θ}，
        # 停用 sector_for_heading 在线筛选；无扇区向量的点位回退池化向量，
        # 保证候选集与池化模式一致（差异只来自向量本身，便于 A/B 归因）。
        # 朝向软约束（实验项）：S_p = min_θ [D_{p,θ} + λ·|wrap180(θ−h)|/180°]，
        # 默认 λ=0 退化为纯全匹配；heading 仅在 λ>0 时参与评分。
        sector_rows = session.scalars(
            select(FingerprintLibrarySector).where(
                FingerprintLibrarySector.version == active.version
            )
        ).all()
        for srow in sector_rows:
            by_fp.setdefault(srow.fp_id, {})[srow.orientation] = srow
        direction_info = {
            "enabled": True,
            "mode": "all-sector" if sector_filter is None else f"sector-{sector_filter}",
            "headingDeg": None if heading_deg is None else round(float(heading_deg) % 360.0, 3),
            "softness": heading_softness,
            "sectorRowCount": len(sector_rows),
            "pooledFallbackCount": sum(1 for row in rows if row.fp_id not in by_fp),
        }
    excluded_count = (sum(1 for row in rows if row.fp_id in exclude_fp_ids)
                      if exclude_fp_ids else 0)

    def _vector_score(vector: dict[str, Any]) -> tuple[float, int, float] | None:
        common = [key for key in live if key in vector]
        if len(common) < min_overlap:
            return None
        rmse = (
            sum((live[key] - float(vector[key])) ** 2 for key in common) / len(common)
        ) ** 0.5
        coverage = len(common) / max(1, min(len(live), len(vector)))
        return rmse, len(common), coverage

    best: tuple[float, Any, int, float] | None = None
    scored: list[tuple[float, Any, int, float]] = []
    second_rmse = float("inf")
    for row in rows:
        if row.floor_id not in floors:
            continue
        if exclude_fp_ids and row.fp_id in exclude_fp_ids:
            continue
        options: list[tuple[float, Any, int, float]] = []
        if directional:
            sector_map = by_fp.get(row.fp_id, {})
            if sector_filter is not None:
                sector_map = {sector_filter: sector_map[sector_filter]} \
                    if sector_filter in sector_map else {}
            if sector_map:
                # 有扇区向量的点：四向取最小（sector_filter 时仅指定扇区）。
                for orientation, srow in sector_map.items():
                    item = _vector_score(json.loads(srow.vector_json))
                    if item is None:
                        continue
                    rmse, overlap_n, coverage = item
                    penalty = 0.0
                    if heading_softness > 0 and heading_deg is not None:
                        penalty = heading_softness * abs(
                            wrap180(heading_deg - ORIENTATION_DEGREES[orientation])) / 180.0
                    options.append((rmse + penalty, srow, overlap_n, coverage))
            else:
                item = _vector_score(json.loads(row.vector_json))
                if item is not None:
                    options.append((item[0], row, item[1], item[2]))
        else:
            item = _vector_score(json.loads(row.vector_json))
            if item is not None:
                options.append((item[0], row, item[1], item[2]))
        if not options:
            continue
        point_best = min(options, key=lambda option: option[0])
        if collect_diagnostics:
            scored.append(point_best)
        if best is None or point_best[0] < best[0]:
            if best is not None:
                second_rmse = min(second_rmse, best[0])
            best = point_best
        else:
            second_rmse = min(second_rmse, point_best[0])

    if best is None:
        return None, "no_overlap", (
            _diagnostics(active.version, len(live), excluded_count, scored, "no_overlap",
                         direction=direction_info)
            if collect_diagnostics else None)
    rmse, row, overlap, coverage = best
    confidence = max(0.0, 1.0 - rmse / confidence_rmse) * coverage
    margin = second_rmse - rmse if second_rmse != float("inf") else float("inf")
    reason = ("rmse_too_large" if rmse > max_rmse
              else "low_confidence" if confidence < min_confidence
              else "ambiguous" if margin < min_margin else None)
    match = None if reason else FingerprintMatch(
        library_version=active.version,
        fp_id=row.fp_id,
        floor_id=row.floor_id,
        x=row.x,
        y=row.y,
        rmse_db=round(rmse, 3),
        confidence=round(min(1.0, confidence), 3),
        overlap=overlap,
        margin_db=margin,
    )
    diagnostics = None
    if collect_diagnostics:
        diagnostics = _diagnostics(active.version, len(live), excluded_count, scored,
                                   reason, confidence, margin, direction_info)
    return match, reason, diagnostics


def query(
    session: Session,
    *,
    pkg: Any,
    beacons: list[Any],
    site_id: str = DEFAULT_SITE_ID,
    floor_hint: str | None = None,
    frozen: dict | None = None,
    min_margin_db: float = DEFAULT_FINGERPRINT_MIN_MARGIN_DB,
    directional: bool = False,
    heading_deg: float | None = None,
    heading_softness: float = 0.0,
) -> tuple[FingerprintMatch | None, str | None]:
    """返回 (命中, 未命中原因)。原因用于客户端/日志解释降级。

    `directional=True` 为四向全匹配（§7.2/D17）：候选点四扇区距离取最小，
    不再按 heading 选扇区；`heading_softness`（λ，默认 0）为朝向软约束实验项。
    无扇区向量的点位自动回退池化，行为与默认模式一致。
    """
    match, reason, _ = _match(
        session, pkg=pkg, beacons=beacons, site_id=site_id, floor_hint=floor_hint,
        frozen=frozen, min_margin_db=min_margin_db, exclude_fp_ids=None,
        collect_diagnostics=False, directional=directional, heading_deg=heading_deg,
        heading_softness=heading_softness)
    return match, reason


def query_with_diagnostics(
    session: Session,
    *,
    pkg: Any,
    beacons: list[Any],
    site_id: str = DEFAULT_SITE_ID,
    floor_hint: str | None = None,
    frozen: dict | None = None,
    min_margin_db: float = DEFAULT_FINGERPRINT_MIN_MARGIN_DB,
    exclude_fp_ids: set[str] | None = None,
    directional: bool = False,
    heading_deg: float | None = None,
    heading_softness: float = 0.0,
    sector_filter: str | None = None,
) -> tuple[FingerprintMatch | None, str | None, MatchDiagnostics]:
    """离线评估用查询：支持挂起库（排除指定 FP 点）并返回最佳候选诊断。"""
    match, reason, diagnostics = _match(
        session, pkg=pkg, beacons=beacons, site_id=site_id, floor_hint=floor_hint,
        frozen=frozen, min_margin_db=min_margin_db, exclude_fp_ids=exclude_fp_ids,
        collect_diagnostics=True, directional=directional, heading_deg=heading_deg,
        heading_softness=heading_softness, sector_filter=sector_filter)
    assert diagnostics is not None  # collect_diagnostics=True 保证非空
    return match, reason, diagnostics


def query_oracle(
    session: Session,
    *,
    pkg: Any,
    beacons: list[Any],
    site_id: str = DEFAULT_SITE_ID,
    floor_hint: str | None = None,
    frozen: dict | None = None,
    min_margin_db: float = DEFAULT_FINGERPRINT_MIN_MARGIN_DB,
    exclude_fp_ids: set[str] | None = None,
) -> tuple[FingerprintMatch | None, str | None, MatchDiagnostics, str | None]:
    """离线 oracle（上界）：强制按单个扇区向量匹配，取最佳 RMSE 的朝向。

    仅用于重放评估，回答「若朝向判断完全正确，方向信息最多值多少」，
    不参与任何在线选择，也不进入方案排名。
    """
    best: tuple[float, FingerprintMatch | None, str | None, MatchDiagnostics, str] | None = None
    for orientation in ORIENTATIONS:
        match, reason, diagnostics = query_with_diagnostics(
            session, pkg=pkg, beacons=beacons, site_id=site_id, floor_hint=floor_hint,
            frozen=frozen, min_margin_db=min_margin_db, exclude_fp_ids=exclude_fp_ids,
            directional=True, sector_filter=orientation)
        rmse = (match.rmse_db if match is not None
                else diagnostics.best["rmseDb"] if diagnostics.best
                else float("inf"))
        if best is None or rmse < best[0]:
            best = (rmse, match, reason, diagnostics, orientation)
    assert best is not None  # ORIENTATIONS 非空
    return best[1], best[2], best[3], best[4]


def fp_ids_near(session: Session, *, version: str,
                points: list[tuple[str, float, float]], radius_m: float) -> list[str]:
    """返回与给定真值点（楼层 + 坐标）距离不超过 radius_m 的 FP 点编号。

    仅用于重放时的「挂起库」，不改变生产库内容与版本。
    """
    if radius_m <= 0 or not points:
        return []
    limit = radius_m ** 2
    rows = session.scalars(
        select(FingerprintLibraryPoint).where(FingerprintLibraryPoint.version == version)
    ).all()
    return sorted({
        row.fp_id for row in rows
        if any(row.floor_id == floor and (row.x - x) ** 2 + (row.y - y) ** 2 <= limit
               for floor, x, y in points)
    })
