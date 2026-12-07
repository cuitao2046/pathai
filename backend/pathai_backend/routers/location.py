# -*- coding: utf-8 -*-
"""API-05：POST /api/v1/locations/estimate（docs/24 §8）。

- 客户端地图版本落后于最新发布 → 409 MAP_VERSION_CONFLICT（触发客户端刷新）；
- 未知版本 → 404 MAP_NOT_PUBLISHED；
- sequence 严格小于已处理值 → 409 STALE_LOCATION_BATCH；
- IMU 仅回显 heading（第一阶段不解算惯性）。
"""
from __future__ import annotations

import logging
import time
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Request
from sqlalchemy import case
from sqlalchemy.orm import Session

from pathai_backend import auth, fingerprint_library
from pathai_backend.advanced_localization import (
    CALIBRATION_FILE_NAME,
    AdvancedOptions,
    estimate_advanced,
    load_fingerprint_rows,
    load_radio_calibration,
    per_beacon_primitives,
)
from pathai_backend.config import Settings
from pathai_backend.errors import ApiError
from pathai_backend.location_solver import (
    ROBUST_RSSI_VERSION,
    BeaconInput,
    LocationParams,
    estimate_location,
)
from pathai_backend.map_repository import MapRepository
from pathai_backend.map_package.schema import MapPackage, PlaceEntry
from pathai_backend.models import LocationSequence
from pathai_backend.observation_time import (
    ADVISORY_STALE_AGE_S,
    is_sane,
    observation_age_s,
)
from pathai_backend.routers.map import get_map_repository
from pathai_backend.routers.field import (
    SITE as FIELD_SITE,
    frozen_config,
    frozen_fingerprint_directional,
    frozen_location_params,
    frozen_radio_calibration,
)
from pathai_backend.schemas.common import GeoPosition
from pathai_backend.schemas.location import (
    FingerprintMatchInfo,
    LocationEstimateRequest,
    PositionEstimateResponse,
)
from pathai_backend.surroundings import nearby_surroundings

router = APIRouter(prefix="/api/v1/locations", tags=["location"])
logger = logging.getLogger(__name__)

#: 指纹匹配置信度 ≥ 该值时按 reliable 返回，否则 degraded（两者都带坐标）。
FINGERPRINT_RELIABLE_CONFIDENCE = 0.75


def _ring_contains(ring: object, x: float, y: float) -> bool:
    if not isinstance(ring, list) or len(ring) < 3 or any(
        not isinstance(p, list) or len(p) < 2 or not all(isinstance(v, (int, float)) for v in p[:2])
        for p in ring
    ):
        return False
    inside = False
    for a, b in zip(ring, ring[1:] + ring[:1]):
        ax, ay = a[:2]
        bx, by = b[:2]
        if (ay > y) != (by > y) and x < ax + (y - ay) * (bx - ax) / (by - ay):
            inside = not inside
    return inside


def _matched_area(pkg: MapPackage, x: float, y: float, floor_id: str | None) -> PlaceEntry | None:
    """只为落在唯一地图空间内的位置报地点，走廊、门厅或重叠几何只报楼层。"""
    floor = pkg.floors.get(floor_id) if floor_id is not None else None
    if floor is None or not isinstance(rooms := (floor.geometry.model_extra or {}).get("rooms"), list):
        return None
    containing_ids: list[str] = []
    for feature in rooms:
        if not isinstance(feature, dict) or not isinstance(geometry := feature.get("geometry"), dict):
            continue
        rings = geometry.get("coordinates")
        if geometry.get("type") != "Polygon" or not isinstance(rings, list) or not rings:
            continue
        exterior, *holes = rings
        if _ring_contains(exterior, x, y) and not any(_ring_contains(hole, x, y) for hole in holes):
            props = feature.get("properties") or {}
            if not isinstance(props, dict):
                return None
            if props.get("roomType", props.get("type")) in {"corridor", "lobby", "stair_lobby", "elevator_lobby"}:
                return None
            containing_ids.append(props.get("roomId") or feature.get("id", ""))
    if len(containing_ids) != 1:
        return None
    room_id = containing_ids[0]
    node_ids = {node.id for node in floor.topology.nodes if node.roomId == room_id}
    return next((
        place for place in pkg.places
        if place.floorId == floor_id and (place.placeId == room_id or place.nodeId in node_ids)
    ), None)


def _params_source(request: Request) -> str:
    """本次解算参数的来源：db=标定库生效版本，env=库不可用时的环境兜底值。"""
    runtime = getattr(request.app.state, "runtime_params", None)
    if runtime is None:
        return "env"
    return "db" if runtime.snapshot().get("source") == "db" else "env"


def _check_sequence(
    db: Session, subject_id: int, site_id: str, sequence: int
) -> None:
    row = db.get(LocationSequence, {"subject_id": subject_id, "site_id": site_id})
    if row is not None and sequence < row.last_sequence:
        raise ApiError(
            409,
            "STALE_LOCATION_BATCH",
            f"定位批次已过期：sequence={sequence} < {row.last_sequence}",
            details={"lastSequence": row.last_sequence},
        )


def _advance_sequence(
    db: Session, subject_id: int, site_id: str, sequence: int
) -> None:
    # A single database statement owns both initial insertion and monotonic advance.
    # Reading a row before writing cannot guarantee this under concurrent requests.
    dialect = db.get_bind().dialect.name
    if dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
    elif dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        raise RuntimeError(f"Unsupported location sequence dialect: {dialect}")
    table = LocationSequence.__table__
    statement = insert(table).values(
        subject_id=subject_id, site_id=site_id, last_sequence=sequence,
        updated_at_epoch=int(time.time()),
    )
    newer = statement.excluded.last_sequence > table.c.last_sequence
    statement = statement.on_conflict_do_update(
        index_elements=[table.c.subject_id, table.c.site_id],
        set_={
            "last_sequence": case((newer, statement.excluded.last_sequence), else_=table.c.last_sequence),
            "updated_at_epoch": case((newer, statement.excluded.updated_at_epoch), else_=table.c.updated_at_epoch),
        },
    )
    db.execute(statement)
    db.commit()
    # Authentication/check_sequence may already have loaded this row into the identity map.
    db.expire_all()


@router.post("/estimate", response_model=PositionEstimateResponse)
def estimate(
    body: LocationEstimateRequest,
    request: Request,
    user: auth.AuthenticatedUser = Depends(auth.get_current_user),
    db: Session = Depends(auth.get_db_session),
    repo: MapRepository = Depends(get_map_repository),
    settings: Settings = Depends(auth.get_settings),
) -> PositionEstimateResponse:
    now = datetime.now(timezone.utc)
    request_id = request.state.request_id
    # 只拦截明显非法的时钟数据；收藏是否够新由客户端判断，服务端回带观测龄作提示。
    invalid_beacon_times = sum(not is_sane(beacon.observedAt, now) for beacon in body.beacons)
    collected_age_s = observation_age_s(body.collectedAt, now)
    if not is_sane(body.collectedAt, now) or invalid_beacon_times:
        logger.warning(
            "location_rejected request_id=%s sequence=%s map_version=%s reason=observation_time_invalid "
            "observation_age_s=%s invalid_beacon_times=%s submitted=%s",
            request_id, body.sequence, body.mapVersion, collected_age_s, invalid_beacon_times, len(body.beacons),
        )
        raise ApiError(422, 'LOCATION_UNRELIABLE', '定位观测时间戳不可用，请校准设备时间后重新采集', details={'reason': 'observation_time_invalid'})
    if not repo.is_known_site(body.siteId):
        raise ApiError(404, "SITE_NOT_FOUND", f"场所不存在：{body.siteId}")
    latest = repo.latest(body.siteId)
    published = (
        latest
        if body.mapVersion == "latest"
        else repo.get(body.siteId, body.mapVersion)
    )
    if published is None:
        raise ApiError(
            404, "MAP_NOT_PUBLISHED", f"地图版本未发布：{body.siteId}@{body.mapVersion}"
        )
    # Explicit retained versions remain valid; only "latest" follows publication.


    _check_sequence(db, user.subject_id, body.siteId, body.sequence)

    params = LocationParams(
        rssi_at_1m=settings.location_rssi_at_1m,
        path_loss_n=settings.location_path_loss_n,
        residual_reliable_m=settings.location_residual_reliable_m,
        residual_degraded_m=settings.location_residual_degraded_m,
        params_version=settings.location_params_version,
    )
    config = None
    if body.experimentConfigId or body.experimentMethod:
        if not body.experimentConfigId or not body.experimentMethod or body.siteId != FIELD_SITE:
            raise ApiError(422, "INVALID_FIELD_CONFIG", "需要指定冻结配置和实验方法")
        config = frozen_config(db, body.experimentConfigId, published.map_version)
        params = frozen_location_params(config, body.experimentMethod)

    # 实际参与解算的参数版本（P0-3 标定生效时由 advanced 链路覆盖）。
    params_version = params.params_version

    # 指纹库优先：命中阈值（重叠/RMSE/置信度/与次优差距）由服务层判定；
    # 未启用开关时完全不触达指纹库，行为与旧版一致。
    # 方向模式（默认关闭）：四向全匹配（§7.2/D17），候选点四扇区距离取最小，
    # 不再按 heading 选扇区；heading 仅作为朝向软约束实验项的输入（默认 λ=0 不启用）。
    directional = (frozen_fingerprint_directional(config) if config is not None
                   else settings.location_fp_directional_enabled)
    heading_deg = None
    if body.imu is not None and body.imu.headingDeg is not None:
        heading_deg = float(body.imu.headingDeg) % 360.0
    # advanced 的指纹向量源保持池化：方向全匹配只作用于指纹命中链路，
    # 停用 sector_for_heading 在线筛选（预实验后再统一 advanced 的方向口径）。
    fingerprint_orientation = None
    fp_match: fingerprint_library.FingerprintMatch | None = None
    estimate = None
    fallback_reason: str | None = None
    if body.experimentMethod == "C" or (config is None and body.useFingerprintDb):
        try:
            fp_match, fallback_reason = fingerprint_library.query(
                db,
                pkg=published.pkg,
                beacons=body.beacons,
                site_id=body.siteId,
                floor_hint=body.floorHint,
                frozen=config["C"] if config else None,
                min_margin_db=settings.fingerprint_min_margin_db,
                directional=directional,
                heading_deg=heading_deg,
            )
        except Exception:  # 指纹库异常不得影响定位主链路：降级三点定位
            logger.exception("指纹库查询失败，降级为三点定位")
            fp_match, fallback_reason = None, "library_unavailable"

    # 冻结实验保持配置指定的算法，日常定位可通过客户端设置切换 BLE 解算。
    robust_rssi = config is None and body.bleAlgorithm == "robust_rssi"
    if fp_match is not None:
        position = GeoPosition(x=fp_match.x, y=fp_match.y, floorId=fp_match.floor_id)
        confidence = fp_match.confidence
        quality = (
            "reliable"
            if fp_match.confidence >= FINGERPRINT_RELIABLE_CONFIDENCE
            else "degraded"
        )
        ignored_beacon_ids: list[str] = []
        algorithm_version = "fingerprint-0.1"
        floor_id = fp_match.floor_id
        used_beacon_count = fp_match.overlap
    else:
        observations = [BeaconInput(beacon_id=b.beaconId, rssi=b.rssi) for b in body.beacons]
        # 冻结实验的 advanced 臂：固定 P0-1+P0-2，使用冻结指纹库版本，保证可复现。
        experiment_advanced = config is not None and body.experimentMethod == "advanced"
        # 优化链路总开关（docs/37）：关闭时完全走既有解算，行为与旧版一致。
        # 冻结实验的 B/C 臂保持配置指定的算法，不进入优化链路。
        if experiment_advanced or (settings.location_advanced_enabled and config is None):
            if experiment_advanced:
                radio_calibration = frozen_radio_calibration(config)
                options = AdvancedOptions(
                    p01_knn=True,
                    p02_temporal=True,
                    session_key=f"{user.subject_id}:{body.siteId}:{config['configId']}",
                    per_beacon_calib=radio_calibration is not None,
                )
                fingerprint_rows = load_fingerprint_rows(
                    db,
                    site_id=body.siteId,
                    floor_id=body.floorHint,
                    version=config["C"]["libraryVersion"],
                    orientation=fingerprint_orientation,
                )
            else:
                options = AdvancedOptions.from_settings(
                    settings, session_key=f"{user.subject_id}:{body.siteId}"
                )
                fingerprint_rows = None
                radio_calibration = (
                    load_radio_calibration(
                        settings.calibration_grid_baseline_dir / CALIBRATION_FILE_NAME
                    )
                    if (
                        settings.location_p03_calib_enabled
                        or settings.location_per_beacon_calib_enabled
                    )
                    else None
                )
            advanced = estimate_advanced(
                pkg=published.pkg,
                observations=observations,
                floor_hint=body.floorHint,
                params=params,
                robust_rssi=robust_rssi,
                options=options,
                db=db,
                site_id=body.siteId,
                fingerprint_rows=fingerprint_rows,
                fingerprint_orientation=fingerprint_orientation,
                timestamp_s=body.collectedAt.timestamp(),
                radio_calibration=radio_calibration,
            )
            estimate = advanced.estimate
            algorithm_version = advanced.algorithm_version
            if advanced.params_version is not None:
                params_version = advanced.params_version
            # P0-1 未命中时给出与旧链路一致的三点解，并回带降级原因。
            if advanced.fallback_reason is not None:
                fallback_reason = advanced.fallback_reason
        else:
            # 逐信标标定（默认关闭）：开启后 B 臂（含 C 臂未命中回退）在解算前扣除
            # 逐信标 bias，并按 σ 相对可靠度加权；关闭时与旧链路逐位一致。
            # 冻结实验（config 非空）保持配置指定的算法，不随生产开关漂移。
            per_bias = per_sigma = None
            if config is None and settings.location_per_beacon_calib_enabled:
                calibration = load_radio_calibration(
                    settings.calibration_grid_baseline_dir / CALIBRATION_FILE_NAME
                )
                if calibration is not None:
                    per_bias, per_sigma = per_beacon_primitives(published.pkg, calibration)
                    if per_bias or per_sigma:
                        params_version = f"{params_version}+pbcal"
            estimate = estimate_location(
                pkg=published.pkg,
                observations=observations,
                floor_hint=body.floorHint,
                params=params,
                robust_rssi=robust_rssi,
                beacon_bias_db=per_bias,
                beacon_sigma_db=per_sigma,
                optimal_trio=settings.location_trio_policy,
            )
            algorithm_version = ROBUST_RSSI_VERSION if robust_rssi else "location-0.3"
        position = (
            GeoPosition(x=estimate.x, y=estimate.y, floorId=estimate.floor_id)
            if estimate.x is not None and estimate.y is not None
            else None
        )
        confidence = estimate.confidence
        quality = estimate.quality
        ignored_beacon_ids = list(estimate.ignored_beacon_ids)
        floor_id = estimate.floor_id
        used_beacon_count = estimate.used_beacon_count

    area = (
        _matched_area(published.pkg, position.x, position.y, position.floorId)
        if position is not None and quality == "reliable"
        else None
    )

    _advance_sequence(db, user.subject_id, body.siteId, body.sequence)

    heading = body.imu.headingDeg if body.imu is not None else None
    if heading is not None:
        heading = heading % 360.0

    surroundings = None
    if body.includeSurroundings:
        try:
            surroundings = nearby_surroundings(published, position, quality, heading)
        except (KeyError, TypeError, ValueError):
            # 周边清单是附加信息：构建失败不得影响本次定位主链路。
            logger.exception("查周边构建失败，返回空清单")
            surroundings = []

    estimate_id = f"loc_{uuid.uuid4().hex}"
    failure_reason = estimate.failure_reason if estimate is not None else None
    residual_m = estimate.residual_m if estimate is not None else None
    residual_db = estimate.residual_db if estimate is not None else None
    log_result = logger.info if failure_reason else logger.debug
    log_result(
        "location_estimate request_id=%s estimate_id=%s sequence=%s map_version=%s params_version=%s "
        "algorithm=%s quality=%s reason=%s floor_hint=%s floor=%s observation_age_s=%s "
        "submitted=%s used=%s excluded_counts=%s residual_m=%s residual_db=%s degraded_limit_m=%s fingerprint_fallback=%s",
        request_id, estimate_id, body.sequence, published.map_version, params_version,
        algorithm_version, quality, failure_reason, body.floorHint, floor_id,
        collected_age_s, len(body.beacons), used_beacon_count,
        estimate.excluded_counts if estimate is not None else None,
        round(residual_m, 3) if residual_m is not None else None,
        round(residual_db, 3) if residual_db is not None else None,
        None if robust_rssi or fp_match is not None else params.residual_degraded_m, fallback_reason,
    )
    if position is not None:
        logger.debug(
            "location_position request_id=%s estimate_id=%s floor=%s x=%s y=%s matched_area=%s",
            request_id, estimate_id, position.floorId, position.x, position.y,
            area.placeId if area is not None else None,
        )
    return PositionEstimateResponse(
        estimateId=estimate_id,
        sequence=body.sequence,
        mapVersion=published.map_version,
        position=position,
        headingDeg=heading,
        confidence=confidence,
        quality=quality,
        matchedArea=None
        if area is None
        else {"placeId": area.placeId, "name": area.name},
        algorithmVersion=algorithm_version,
        paramsVersion=params_version,
        paramsSource=_params_source(request),
        observedAt=body.collectedAt,
        ignoredBeaconIds=ignored_beacon_ids,
        positionSource="fingerprint" if fp_match is not None else "trilateration",
        fingerprint=None
        if fp_match is None
        else FingerprintMatchInfo(
            libraryVersion=fp_match.library_version,
            fpId=fp_match.fp_id,
            floorId=fp_match.floor_id,
            confidence=fp_match.confidence,
            rmseDb=fp_match.rmse_db,
            overlap=fp_match.overlap,
        ),
        fallbackReason=fallback_reason,
        surroundings=surroundings,
        observationAgeS=None if collected_age_s is None else round(collected_age_s, 1),
        observationStale=collected_age_s is not None and collected_age_s > ADVISORY_STALE_AGE_S,
    )
