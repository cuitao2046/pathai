# -*- coding: utf-8 -*-
"""阶段 A：定位优化链路开关与骨架回归（docs/37）。

验收口径：所有新开关默认关闭；关闭时 API 行为与既有链路一致；
总开关打开但子开关关闭时，advanced 编排与旧解算同解。
"""
from __future__ import annotations

import json
import math
import shutil
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from pathai_backend.advanced_localization import (
    ADVANCED_VERSION,
    AdvancedOptions,
    BeaconCalibration,
    FingerprintRow,
    RadioCalibration,
    apply_radio_calibration,
    apply_temporal_filter,
    apply_wall_constraint,
    build_live_vector,
    estimate_advanced,
    fuse_fingerprint_knn,
    load_radio_calibration,
    per_beacon_primitives,
    reset_calibration_cache,
    reset_position_state,
    reset_temporal_state,
    solve_2d_fixed_z,
)
from pathai_backend.config import Settings
from pathai_backend.location_solver import (
    BeaconInput,
    LocationEstimate,
    LocationParams,
    estimate_location,
)
from pathai_backend.map_package import MapPackage
from pathai_backend.map_repository import MapRepository
from pathai_backend.schemas.common import LocationQuality

URL = "/api/v1/locations/estimate"
SAMPLE = "2026-11-03.1"
MAPS_DATA_DIR = Path(__file__).resolve().parent.parent / "maps_data" / "school-building-01"
#: 与 test_location_api 同源的 1 层真实信标（统一安装高度 2.5 m）。
BK_A = ("BK-01-001", -30.209008, -75.08)
BK_B = ("BK-01-004", -18.777, -83.987)
BK_C = ("BK-01-005", -37.131574, -59.51)
RSSI_AT_1M = -71.0
INSTALL_HEIGHT_M = 2.5
PHONE_HEIGHT_M = 1.2
EXPECT_P = (-25.0, -68.0)


def _slant_m(p: tuple[float, float], beacon: tuple[str, float, float]) -> float:
    dz = INSTALL_HEIGHT_M - PHONE_HEIGHT_M
    return math.hypot(math.dist(p, beacon[1:]), dz)


def _rssi_for(p: tuple[float, float], beacon: tuple[str, float, float]) -> int:
    return round(RSSI_AT_1M - 20 * math.log10(_slant_m(p, beacon)))


def _observations() -> list[BeaconInput]:
    return [BeaconInput(beacon_id=b[0], rssi=_rssi_for(EXPECT_P, b)) for b in (BK_A, BK_B, BK_C)]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _payload(sequence: int = 1) -> dict:
    return {
        "siteId": "school-building-01",
        "mapVersion": "latest",
        "sequence": sequence,
        "collectedAt": _now(),
        "floorHint": "1",
        "beacons": [
            {"beaconId": b[0], "rssi": _rssi_for(EXPECT_P, b), "observedAt": _now()}
            for b in (BK_A, BK_B, BK_C)
        ],
    }


@pytest.fixture()
def maps_dir(tmp_path) -> Path:
    """固定用 2026-11-03.1（2.5 m 贴墙版），保证三信标可解算。"""
    site_dir = tmp_path / "school-building-01"
    site_dir.mkdir()
    shutil.copyfile(MAPS_DATA_DIR / f"{SAMPLE}.json", site_dir / f"{SAMPLE}.json")
    return tmp_path


@pytest.fixture()
def repo(maps_dir, app) -> MapRepository:
    loaded = MapRepository.load(map_data_dir=maps_dir, public_base_url="https://api.test")
    app.state.map_repository = loaded
    return loaded


def test_all_switches_default_off() -> None:
    settings = Settings()
    assert settings.location_advanced_enabled is False
    assert settings.location_p01_knn_enabled is False
    assert settings.location_p02_temporal_enabled is False
    assert settings.location_p03_calib_enabled is False
    assert settings.location_p1_wall_enabled is False
    assert settings.location_p1_fixed_z_enabled is False


def test_env_flags_parse() -> None:
    enabled = Settings.from_env(
        {
            "PATHAI_LOC_ADVANCED_ENABLED": "true",
            "PATHAI_LOC_P01_KNN_ENABLED": "1",
            "PATHAI_LOC_P02_TEMPORAL_ENABLED": "yes",
            "PATHAI_LOC_P03_CALIB_ENABLED": "TRUE",
            "PATHAI_LOC_P1_WALL_ENABLED": "on",
            "PATHAI_LOC_P1_FIXED_Z_ENABLED": "0",
        }
    )
    assert enabled.location_advanced_enabled is True
    assert enabled.location_p01_knn_enabled is True
    assert enabled.location_p02_temporal_enabled is True
    assert enabled.location_p03_calib_enabled is True
    assert enabled.location_p1_wall_enabled is False  # 仅 1/true/yes 视为开启
    assert enabled.location_p1_fixed_z_enabled is False

    disabled = Settings.from_env({})
    assert disabled.location_advanced_enabled is False


def test_options_from_settings() -> None:
    settings = replace(
        Settings(),
        location_advanced_enabled=True,
        location_p01_knn_enabled=True,
        location_p02_temporal_enabled=True,
    )
    options = AdvancedOptions.from_settings(settings, session_key="s1:site")
    assert options.p01_knn is True
    assert options.p02_temporal is True
    assert options.p03_calib is False
    assert options.session_key == "s1:site"
    assert options.any_sub_switch is True


def test_estimate_advanced_delegates_to_legacy(repo) -> None:
    pkg = repo.latest("school-building-01").pkg
    observations = _observations()
    params = LocationParams()
    legacy = estimate_location(pkg, observations, "1", params)
    advanced = estimate_advanced(pkg, observations, "1", params)
    assert advanced.estimate == legacy
    assert advanced.algorithm_version == ADVANCED_VERSION
    assert advanced.position_source == "trilateration"


# ---- P0-1：指纹 top-k 加权融合 ----

def _toy_rows() -> list[FingerprintRow]:
    return [
        FingerprintRow("FP-A", "1", 0.0, 0.0, {"1:101": -60.0, "1:102": -70.0, "1:103": -80.0}),
        FingerprintRow("FP-B", "1", 1.0, 0.0, {"1:101": -62.0, "1:102": -72.0, "1:103": -82.0}),
        FingerprintRow("FP-C", "1", 0.0, 1.0, {"1:101": -61.0, "1:102": -71.0, "1:103": -81.0}),
    ]


def test_fuse_fingerprint_knn_exact_neighbor() -> None:
    live = {"1:101": -60.0, "1:102": -70.0, "1:103": -80.0}
    fusion = fuse_fingerprint_knn(live, _toy_rows())
    assert fusion is not None
    assert fusion.best_fp_id == "FP-A"
    # top-k 加权会向近邻轻微平滑，但最优近邻权重最高，仍应贴近 FP-A。
    assert fusion.x == pytest.approx(0.0, abs=0.3)
    assert fusion.y == pytest.approx(0.0, abs=0.3)
    assert fusion.overlap == 3
    assert fusion.rmse_db == pytest.approx(0.0, abs=1e-9)
    assert fusion.confidence == pytest.approx(1.0)
    assert fusion.sigma_m >= 0.5


def test_fuse_fingerprint_knn_rejects_low_overlap_or_far() -> None:
    live = {"1:101": -60.0}
    assert fuse_fingerprint_knn(live, _toy_rows()) is None
    # 全部近邻 RMSE 超阈值（8 dB）时不得给出融合解。
    far = {"1:101": -40.0, "1:102": -50.0, "1:103": -60.0}
    assert fuse_fingerprint_knn(far, _toy_rows()) is None
    assert fuse_fingerprint_knn({}, _toy_rows()) is None


def _pkg_key_vector(pkg, observations) -> dict[str, float]:
    catalog = {b.beaconId: b for b in pkg.beacons}
    return {
        f"{int(catalog[o.beacon_id].major)}:{int(catalog[o.beacon_id].minor)}": float(o.rssi)
        for o in observations
    }


def test_estimate_advanced_p01_rescues_with_fingerprint(repo) -> None:
    pkg = repo.latest("school-building-01").pkg
    observations = _observations()
    vector = _pkg_key_vector(pkg, observations)
    rows = [
        FingerprintRow("FP-TRUTH", "1", EXPECT_P[0], EXPECT_P[1], vector),
        FingerprintRow("FP-EAST", "1", EXPECT_P[0] + 1.0, EXPECT_P[1], vector),
        FingerprintRow("FP-NORTH", "1", EXPECT_P[0], EXPECT_P[1] + 1.0, vector),
    ]
    legacy = estimate_location(pkg, observations, "1", LocationParams())
    advanced = estimate_advanced(
        pkg,
        observations,
        "1",
        LocationParams(),
        options=AdvancedOptions(p01_knn=True),
        fingerprint_rows=rows,
    )
    assert advanced.fingerprint is not None
    assert advanced.fingerprint.best_fp_id == "FP-TRUTH"
    assert advanced.estimate.x is not None and advanced.estimate.y is not None
    fused_err = math.dist((advanced.estimate.x, advanced.estimate.y), EXPECT_P)
    assert fused_err < 1.0
    if legacy.x is not None and legacy.y is not None:
        assert fused_err <= math.dist((legacy.x, legacy.y), EXPECT_P) + 1e-6


def test_estimate_advanced_p01_inactive_by_default(repo) -> None:
    pkg = repo.latest("school-building-01").pkg
    observations = _observations()
    params = LocationParams()
    legacy = estimate_location(pkg, observations, "1", params)
    advanced = estimate_advanced(
        pkg,
        observations,
        "1",
        params,
        options=AdvancedOptions(p01_knn=False),
        fingerprint_rows=[FingerprintRow("FP-X", "1", 0.0, 0.0, {"1:1": -60.0})],
    )
    assert advanced.estimate == legacy
    assert advanced.fingerprint is None


def test_estimate_advanced_p01_empty_library_falls_back(repo) -> None:
    pkg = repo.latest("school-building-01").pkg
    observations = _observations()
    params = LocationParams()
    legacy = estimate_location(pkg, observations, "1", params)
    advanced = estimate_advanced(
        pkg,
        observations,
        "1",
        params,
        options=AdvancedOptions(p01_knn=True),
        fingerprint_rows=[],
    )
    assert advanced.estimate == legacy
    assert advanced.fallback_reason == "fingerprint_unavailable"


def test_build_live_vector_uses_major_minor_keys(repo) -> None:
    pkg = repo.latest("school-building-01").pkg
    observations = _observations()
    live = build_live_vector(pkg, observations)
    assert len(live) == 3
    assert all(":" in key for key in live)


# ---- P0-2：时序滤波与马氏门控 ----

def _est(x: float, y: float, **kwargs) -> LocationEstimate:
    return LocationEstimate(
        x=x,
        y=y,
        floor_id="1",
        quality=kwargs.get("quality", LocationQuality.RELIABLE),
        confidence=kwargs.get("confidence", 0.9),
        ignored_beacon_ids=(),
        used_beacon_count=3,
        excluded_counts={},
        residual_m=kwargs.get("residual_m", 1.0),
    )


@pytest.fixture(autouse=True)
def _clean_temporal_state():
    reset_temporal_state()
    reset_position_state()
    yield
    reset_temporal_state()
    reset_position_state()


def test_temporal_filter_smooths_jitter() -> None:
    raw = [0.5, -0.5, 0.5, -0.5, 0.5, -0.5, 0.5, -0.5, 0.5, -0.5, 0.5, -0.5]
    outputs = [
        apply_temporal_filter("smooth", _est(x, 0.0), float(t))
        for t, x in enumerate(raw)
    ]
    filtered = [item.x for item in outputs[-6:]]
    assert max(filtered) - min(filtered) < 0.5


def test_temporal_filter_rejects_single_outlier() -> None:
    for t in range(5):
        apply_temporal_filter("outlier", _est(0.0, 0.0), float(t))
    result = apply_temporal_filter("outlier", _est(50.0, 0.0), 5.0)
    assert result.x is not None and abs(result.x) < 2.0
    assert result.quality == LocationQuality.DEGRADED


def test_temporal_filter_resets_after_persistent_jump() -> None:
    for t in range(5):
        apply_temporal_filter("jump", _est(0.0, 0.0), float(t))
    result = None
    for t in (5.0, 6.0, 7.0):
        result = apply_temporal_filter("jump", _est(50.0, 0.0), t)
    assert result is not None
    assert result.x == pytest.approx(50.0)


def test_temporal_filter_resets_after_gap() -> None:
    for t in range(5):
        apply_temporal_filter("gap", _est(0.0, 0.0), float(t))
    # 断档 5 s：旧速度不可信，直接以当前观测重建。
    result = apply_temporal_filter("gap", _est(50.0, 0.0), 10.0)
    assert result.x == pytest.approx(50.0)


def test_temporal_filter_without_timestamp_is_noop() -> None:
    estimate = _est(1.0, 2.0)
    assert apply_temporal_filter("noop", estimate, None) == estimate


# ---- P0-3：统一 A/n + 逐信标 bias/σ ----

def _model_observations() -> list[BeaconInput]:
    """按合成无线模型（A=-52, n=3.5）生成观测，与解算端默认 -71/2.0 构成模型失配。"""
    dz = INSTALL_HEIGHT_M - PHONE_HEIGHT_M
    out = []
    for beacon in (BK_A, BK_B, BK_C):
        distance = math.hypot(math.dist(EXPECT_P, beacon[1:]), dz)
        rssi = round(-52.0 - 10.0 * 3.5 * math.log10(distance))
        out.append(BeaconInput(beacon_id=beacon[0], rssi=rssi))
    return out


def _beacon_keys(pkg) -> dict[str, str]:
    catalog = {b.beaconId: b for b in pkg.beacons}
    return {
        name: f"{int(catalog[name].major)}:{int(catalog[name].minor)}"
        for name in (BK_A[0], BK_B[0], BK_C[0])
    }


def test_apply_radio_calibration_rewrites_params_and_bias(repo) -> None:
    pkg = repo.latest("school-building-01").pkg
    observations = _model_observations()
    keys = _beacon_keys(pkg)
    calibration = RadioCalibration(
        rssi_at_1m=-52.0,
        path_loss_n=3.5,
        per_beacon={
            keys[BK_A[0]]: BeaconCalibration(5.0, 2.0, 20, True),
            keys[BK_B[0]]: BeaconCalibration(5.0, 2.0, 4, False),  # 样本不足：不生效
        },
    )
    params, adjusted = apply_radio_calibration(
        pkg, observations, LocationParams(params_version="v1"), calibration
    )
    assert params.rssi_at_1m == -52.0
    assert params.path_loss_n == 3.5
    assert params.params_version == "v1+cal"
    by_id = {item.beacon_id: item.rssi for item in adjusted}
    assert by_id[BK_A[0]] == observations[0].rssi - 5
    assert by_id[BK_B[0]] == observations[1].rssi


def test_estimate_advanced_p03_recovers_model_mismatch(repo) -> None:
    pkg = repo.latest("school-building-01").pkg
    observations = _model_observations()
    keys = _beacon_keys(pkg)
    calibration = RadioCalibration(
        rssi_at_1m=-52.0,
        path_loss_n=3.5,
        per_beacon={
            key: BeaconCalibration(0.0, 1.0, 30, True) for key in keys.values()
        },
    )
    legacy = estimate_location(pkg, observations, "1", LocationParams())
    calibrated = estimate_advanced(
        pkg,
        observations,
        "1",
        LocationParams(),
        options=AdvancedOptions(p03_calib=True),
        radio_calibration=calibration,
    )
    assert calibrated.params_version == "unset+cal"
    assert calibrated.estimate.x is not None and calibrated.estimate.y is not None
    calibrated_err = math.dist((calibrated.estimate.x, calibrated.estimate.y), EXPECT_P)
    assert calibrated_err < 1.0
    if legacy.x is not None and legacy.y is not None:
        assert calibrated_err < math.dist((legacy.x, legacy.y), EXPECT_P)


def test_load_radio_calibration_reads_ok_and_ignores_insufficient(tmp_path) -> None:
    reset_calibration_cache()
    ok_path = tmp_path / "ok.json"
    ok_path.write_text(
        json.dumps(
            {
                "status": "ok",
                "radio": {"rssiAt1m": -55.5, "pathLossN": 3.1},
                "beacons": {
                    "1:101": {
                        "biasDb": 2.5,
                        "sigmaDb": 1.4,
                        "samples": 20,
                        "calibrated": True,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    calibration = load_radio_calibration(ok_path)
    assert calibration is not None
    assert calibration.rssi_at_1m == -55.5
    assert calibration.per_beacon["1:101"].bias_db == 2.5
    assert calibration.per_beacon["1:101"].calibrated is True

    bad_path = tmp_path / "bad.json"
    bad_path.write_text(json.dumps({"status": "insufficient_data"}), encoding="utf-8")
    assert load_radio_calibration(bad_path) is None
    assert load_radio_calibration(tmp_path / "missing.json") is None
    reset_calibration_cache()


def test_estimate_advanced_p03_without_calibration_file_is_noop(repo) -> None:
    pkg = repo.latest("school-building-01").pkg
    observations = _model_observations()
    params = LocationParams()
    legacy = estimate_location(pkg, observations, "1", params)
    advanced = estimate_advanced(
        pkg,
        observations,
        "1",
        params,
        options=AdvancedOptions(p03_calib=True),
        radio_calibration=None,
    )
    assert advanced.estimate == legacy


# ---- P1：固定 z 的 2D 解算 + 墙体约束 ----

def _toy_pkg() -> MapPackage:
    return MapPackage.model_validate(
        {
            "siteId": "toy",
            "mapVersion": "v1",
            "publishedAt": "2026-01-01T00:00:00Z",
            "coordinateSystem": {
                "name": "local_meters",
                "originDescription": "toy",
                "headingReference": "+X",
            },
            "floors": {
                "1": {
                    "displayName": "1F",
                    "level": 1,
                    "topology": {
                        "nodes": [{"id": "n1", "type": "intersection", "coordinates": [0.0, 0.0]}],
                        "edges": [],
                    },
                    "geometry": {
                        "walls": [
                            {
                                "geometry": {
                                    "type": "LineString",
                                    "coordinates": [[0.0, -5.0], [0.0, 5.0]],
                                },
                                "properties": {"material": "brick"},
                            }
                        ],
                        "rooms": [
                            {
                                "id": "r1",
                                "geometry": {
                                    "type": "Polygon",
                                    "coordinates": [
                                        [[-5.0, -5.0], [-0.5, -5.0], [-0.5, 5.0], [-5.0, 5.0], [-5.0, -5.0]]
                                    ],
                                },
                                "properties": {"roomId": "r1", "public": False},
                            },
                            {
                                "id": "r2",
                                "geometry": {
                                    "type": "Polygon",
                                    "coordinates": [
                                        [[0.5, -5.0], [5.0, -5.0], [5.0, 5.0], [0.5, 5.0], [0.5, -5.0]]
                                    ],
                                },
                                "properties": {"roomId": "r2", "public": False},
                            },
                        ],
                    },
                    "semantic": {"rooms": []},
                }
            },
        }
    )


def test_solve_2d_fixed_z_recovers_point(repo) -> None:
    pkg = repo.latest("school-building-01").pkg
    observations = _model_observations()
    solved = solve_2d_fixed_z(
        pkg, observations, "1", LocationParams(rssi_at_1m=-52.0, path_loss_n=3.5)
    )
    assert solved is not None
    x, y, rms = solved
    assert math.dist((x, y), EXPECT_P) < 1.0
    assert rms < 1.5


def test_solve_2d_fixed_z_requires_three_beacons(repo) -> None:
    pkg = repo.latest("school-building-01").pkg
    observations = _model_observations()[:2]
    assert solve_2d_fixed_z(pkg, observations, "1", LocationParams()) is None


def test_wall_constraint_clamps_cross_room_jump() -> None:
    pkg = _toy_pkg()
    estimate = _est(2.0, 0.0)
    constrained = apply_wall_constraint(pkg, estimate, (-2.0, 0.0))
    assert constrained.x == pytest.approx(0.0, abs=0.3)
    assert constrained.y == pytest.approx(0.0, abs=0.3)
    assert constrained.quality == LocationQuality.DEGRADED
    assert constrained.confidence <= 0.5


def test_wall_constraint_ignores_same_room_and_corridor() -> None:
    pkg = _toy_pkg()
    estimate = _est(2.0, 0.0)
    same_room = apply_wall_constraint(pkg, estimate, (1.5, 0.0))
    assert same_room == estimate
    corridor_prev = apply_wall_constraint(pkg, estimate, (6.0, 0.0))
    assert corridor_prev == estimate


def test_api_default_off_keeps_legacy(client, auth_headers, repo) -> None:
    resp = client.post(URL, json=_payload(sequence=1), headers=auth_headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["algorithmVersion"] == "location-0.3"
    assert body["quality"] in ("reliable", "degraded")
    assert body["position"] is not None


def test_api_master_on_uses_advanced_chain(app, client, auth_headers, settings, repo) -> None:
    legacy = client.post(URL, json=_payload(sequence=1), headers=auth_headers).json()
    app.state.settings = replace(settings, location_advanced_enabled=True)
    advanced = client.post(URL, json=_payload(sequence=2), headers=auth_headers).json()
    assert advanced["algorithmVersion"] == ADVANCED_VERSION
    # 子开关全关：总开关打开也与旧链路同解。
    assert advanced["position"] == legacy["position"]
    assert advanced["quality"] == legacy["quality"]


def test_api_all_switches_on_returns_advanced(app, client, auth_headers, settings, repo) -> None:
    app.state.settings = replace(
        settings,
        location_advanced_enabled=True,
        location_p01_knn_enabled=True,
        location_p02_temporal_enabled=True,
        location_p03_calib_enabled=True,
        location_p1_wall_enabled=True,
        location_p1_fixed_z_enabled=True,
    )
    resp = client.post(URL, json=_payload(sequence=1), headers=auth_headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["algorithmVersion"] == ADVANCED_VERSION
    # 测试库无指纹数据：P0-1 回退三点解算并回带原因。
    assert body["fallbackReason"] == "fingerprint_unavailable"


# ---- 逐信标 bias/σ 注入三点解算（独立开关，默认关闭） ----

def _biased_observations() -> list[BeaconInput]:
    """在模型自洽观测上给 BK-01-001 叠加 -6 dB 遮挡偏差（实测偏弱）。"""
    return [
        BeaconInput(obs.beacon_id, obs.rssi - 6 if obs.beacon_id == BK_A[0] else obs.rssi)
        for obs in _observations()
    ]


def test_estimate_location_applies_per_beacon_bias(repo) -> None:
    pkg = repo.latest("school-building-01").pkg
    observations = _biased_observations()
    legacy = estimate_location(pkg, observations, "1", LocationParams())
    calibrated = estimate_location(
        pkg, observations, "1", LocationParams(), beacon_bias_db={BK_A[0]: -6.0}
    )
    assert legacy.x is not None and calibrated.x is not None
    legacy_err = math.dist((legacy.x, legacy.y), EXPECT_P)
    calibrated_err = math.dist((calibrated.x, calibrated.y), EXPECT_P)
    assert calibrated_err < legacy_err
    # 模型自洽 + bias 正确扣除后应基本回到真值（三信标几何残差留 ~0.7 m 余量）。
    assert calibrated_err < 1.0


def test_estimate_location_equal_sigma_matches_legacy(repo) -> None:
    """σ 全相同 ⇒ 可靠度乘子恒为 1，权重与旧链路逐位一致。"""
    pkg = repo.latest("school-building-01").pkg
    observations = _observations()
    legacy = estimate_location(pkg, observations, "1", LocationParams())
    uniform = estimate_location(
        pkg, observations, "1", LocationParams(),
        beacon_sigma_db={name: 1.7 for name in (BK_A[0], BK_B[0], BK_C[0])},
    )
    assert uniform == legacy


def test_reliability_multiplier_normalizes_and_clips() -> None:
    from pathai_backend import location_solver

    assert location_solver._reliability_by_beacon({}) == {}
    # 低于门槛/非正的 σ 不参与（避免除零）。
    assert location_solver._reliability_by_beacon({"a": 0.0}) == {}
    weights = location_solver._reliability_by_beacon({"a": 1.0, "b": 2.0, "c": 0.05})
    assert weights["a"] == pytest.approx(1.0)
    assert weights["b"] == pytest.approx(0.25)
    # 极小 σ 的权重被裁剪到上限，避免单枚信标权重发散。
    assert weights["c"] == pytest.approx(4.0)


def test_per_beacon_primitives_skip_uncalibrated(repo) -> None:
    pkg = repo.latest("school-building-01").pkg
    keys = _beacon_keys(pkg)
    calibration = RadioCalibration(
        rssi_at_1m=RSSI_AT_1M,
        path_loss_n=2.0,
        per_beacon={
            keys[BK_A[0]]: BeaconCalibration(2.0, 1.5, 30, True),
            keys[BK_B[0]]: BeaconCalibration(2.0, 1.5, 4, False),  # 样本不足
            keys[BK_C[0]]: BeaconCalibration(0.0, None, 30, True),  # 无 σ
        },
    )
    bias, sigma = per_beacon_primitives(pkg, calibration)
    assert bias == {BK_A[0]: 2.0}
    assert sigma == {BK_A[0]: 1.5}


def test_estimate_advanced_per_beacon_calib_switch(repo) -> None:
    pkg = repo.latest("school-building-01").pkg
    observations = _biased_observations()
    keys = _beacon_keys(pkg)
    calibration = RadioCalibration(
        rssi_at_1m=RSSI_AT_1M,
        path_loss_n=2.0,
        per_beacon={keys[BK_A[0]]: BeaconCalibration(-6.0, 1.0, 30, True)},
    )
    legacy = estimate_location(pkg, observations, "1", LocationParams())
    # 开关关闭：即使传入标定也不生效，与旧链路同解、参数版本不变。
    off = estimate_advanced(
        pkg, observations, "1", LocationParams(),
        options=AdvancedOptions(per_beacon_calib=False),
        radio_calibration=calibration,
    )
    assert off.estimate == legacy
    assert off.params_version == "unset"
    on = estimate_advanced(
        pkg, observations, "1", LocationParams(),
        options=AdvancedOptions(per_beacon_calib=True),
        radio_calibration=calibration,
    )
    assert on.params_version == "unset+pbcal"
    assert on.estimate.x is not None
    assert (math.dist((on.estimate.x, on.estimate.y), EXPECT_P)
            < math.dist((legacy.x, legacy.y), EXPECT_P))
