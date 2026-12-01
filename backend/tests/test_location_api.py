# -*- coding: utf-8 -*-
"""M7 行为测试：API-05 三点定位估计（docs/24 §8）。

mock 数据使用真实地图包 2026-11-03.1 的信标目录（1 层 52 个、2 层 9 个，
txPower=-12，全部贴墙且安装高度 2.5 m），RSSI 按真实坐标、安装高度与
RSSI@1m 参考值反推三维斜距。
"""
from __future__ import annotations

import json
import math
import shutil
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from pathai_backend.map_repository import MapRepository

URL = "/api/v1/locations/estimate"
SAMPLE = "2026-11-03.1"
#: 真实地图包目录：定位用例固定用「全部贴墙 + 安装高度 2.5 m」的新版包。
MAPS_DATA_DIR = Path(__file__).resolve().parent.parent / "maps_data" / "school-building-01"
#: 1 层三点定位用真实信标（坐标/安装高度取自地图包，局部米制；统一 2.5 m）。
BK_A = ("BK-01-001", -30.209008, -75.08)
BK_B = ("BK-01-004", -18.777, -83.987)
BK_C = ("BK-01-005", -37.131574, -59.51)
#: 部署档位（E5 3 档 -12 dBm）推算的 1m 参考 RSSI（measured power）。
RSSI_AT_1M = -71.0
#: 真实地图包统一安装高度（m）；spec 0.3.1 高度补偿模型的信标 z。
INSTALL_HEIGHT_M = 2.5
#: 手机参考高度（m）：spec 0.3.1 决策 13（成人手持工程参考）。
PHONE_HEIGHT_M = 1.2
#: 可解算的公共期望点：平面距三信标 8.8/17.2/14.6m（斜距另加 1m 垂直差），
#: 平面距离均 ≥4m（RSSI 上限内）。
EXPECT_P = (-25.0, -68.0)


def _slant_m(p: tuple[float, float], beacon: tuple[str, float, float]) -> float:
    """期望点与信标的空间斜距：平面距离与垂直差（安装高度−手机高度）合成。"""
    dz = INSTALL_HEIGHT_M - PHONE_HEIGHT_M
    return math.hypot(math.dist(p, beacon[1:]), dz)


def _rssi_for(p: tuple[float, float], beacon: tuple[str, float, float]) -> int:
    """按期望点与真实信标坐标反推整数 RSSI（对数路径损耗 n=2，斜距模型）。"""
    return round(RSSI_AT_1M - 20 * math.log10(_slant_m(p, beacon)))


def _obs_at_expect_p() -> list[tuple[str, int]]:
    """三真实信标在期望点的一致观测（几何一致，解算可靠）。"""
    return [(b[0], _rssi_for(EXPECT_P, b)) for b in (BK_A, BK_B, BK_C)]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _estimate(client, headers, beacons, sequence=1, floor_hint=None, imu=None,
              map_version=SAMPLE, include_surroundings=None, ble_algorithm=None) -> dict:
    body: dict = {
        "siteId": "school-building-01",
        "mapVersion": map_version,
        "sequence": sequence,
        "collectedAt": _now(),
        "floorHint": floor_hint,
        "beacons": [
            {"beaconId": b[0], "rssi": b[1], "observedAt": _now()} for b in beacons
        ],
        "imu": imu,
    }
    if include_surroundings is not None:
        body["includeSurroundings"] = include_surroundings
    if ble_algorithm is not None:
        body["bleAlgorithm"] = ble_algorithm
    resp = client.post(URL, json=body, headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _reload(app, maps_dir: Path) -> None:
    app.state.map_repository = MapRepository.load(
        map_data_dir=maps_dir, public_base_url="https://api.test"
    )


@pytest.fixture()
def maps_dir(tmp_path) -> Path:
    """覆写 conftest 的公共夹具：定位用例固定用 2026-11-03.1（2.5 m 贴墙版）。"""
    site_dir = tmp_path / "school-building-01"
    site_dir.mkdir()
    shutil.copyfile(
        MAPS_DATA_DIR / f"{SAMPLE}.json", site_dir / f"{SAMPLE}.json"
    )
    return tmp_path


@pytest.fixture()
def rich_maps(maps_dir, app):
    """真实地图包每层自带信标（1 层 52 / 2 层 9），直接可用。"""
    _reload(app, maps_dir)
    return app


@pytest.fixture()
def two_versions(maps_dir, app):
    """发布第二版地图（基于真实包派生）：触发 MAP_VERSION_CONFLICT 与 latest 选择。

    派生版本 publishedAt 必须晚于真实包（2026-11-03T00:32:06Z），否则 latest 反转。
    """
    path = maps_dir / "school-building-01" / f"{SAMPLE}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["mapVersion"] = "2026-11-04.1"
    data["publishedAt"] = "2026-11-04T08:00:01Z"
    (maps_dir / "school-building-01" / "2026-11-04.1.json").write_text(
        json.dumps(data, ensure_ascii=False), encoding="utf-8"
    )
    _reload(app, maps_dir)
    return app


class TestAuthAndVersioning:
    @pytest.mark.parametrize('bad_field', ['collectedAt', 'observedAt'])
    def test_stale_batch_or_beacon_is_rejected(self, client, auth_headers, bad_field):
        body = {'siteId': 'school-building-01', 'mapVersion': SAMPLE, 'sequence': 1,
                'collectedAt': _now(), 'beacons': [{'beaconId': 'BK-01-001', 'rssi': -60, 'observedAt': _now()}]}
        if bad_field == 'collectedAt':
            body[bad_field] = '2000-01-01T00:00:00Z'
        else:
            body['beacons'][0][bad_field] = '2000-01-01T00:00:00Z'
        resp = client.post(URL, json=body, headers=auth_headers)
        assert resp.status_code == 422
        assert resp.json()['error']['details']['reason'] == 'observation_time_invalid'
    def test_unauthenticated_401(self, client):
        resp = client.post(URL, json={})
        assert resp.status_code == 401

    def test_unknown_site_404(self, client, auth_headers):
        resp = client.post(
            URL,
            json={"siteId": "nope", "mapVersion": SAMPLE, "sequence": 1,
                  "collectedAt": _now(), "beacons": [{"beaconId": "B", "rssi": -60, "observedAt": _now()}]},
            headers=auth_headers,
        )
        assert resp.status_code == 404
        assert resp.json()["error"]["code"] == "SITE_NOT_FOUND"

    def test_unknown_version_404(self, client, auth_headers):
        resp = client.post(
            URL,
            json={"siteId": "school-building-01", "mapVersion": "1999-01-01.1",
                  "sequence": 1, "collectedAt": _now(),
                  "beacons": [{"beaconId": "B", "rssi": -60, "observedAt": _now()}]},
            headers=auth_headers,
        )
        assert resp.status_code == 404
        assert resp.json()["error"]["code"] == "MAP_NOT_PUBLISHED"

    def test_retained_map_version_remains_usable(self, client, auth_headers, two_versions):
        resp = client.post(
            URL,
            json={"siteId": "school-building-01", "mapVersion": SAMPLE,
                  "sequence": 1, "collectedAt": _now(),
                  "beacons": [{"beaconId": "BK-01-001", "rssi": -60, "observedAt": _now()}]},
            headers=auth_headers,
        )
        assert resp.status_code == 200
        assert resp.json()["mapVersion"] == SAMPLE

    def test_latest_keyword_uses_newest_version(self, client, auth_headers, two_versions):
        body = _estimate(client, auth_headers, [(BK_A[0], -100), (BK_B[0], -100), (BK_C[0], -100)],
                         map_version="latest")
        assert body["mapVersion"] == "2026-11-04.1"


class TestTrilateration:
    def test_stale_batch_is_advisory_not_rejection(self, client, auth_headers, rich_maps):
        # 30 s 前的采集不再拒绝（采集新鲜度由客户端判断），只回带观测龄提示。
        body = {
            "siteId": "school-building-01", "mapVersion": SAMPLE, "sequence": 1,
            "collectedAt": (datetime.now(timezone.utc) - timedelta(seconds=30))
            .isoformat().replace("+00:00", "Z"),
            "beacons": [
                {"beaconId": b[0], "rssi": b[1],
                 "observedAt": (datetime.now(timezone.utc) - timedelta(seconds=30))
                 .isoformat().replace("+00:00", "Z")}
                for b in _obs_at_expect_p()
            ],
        }
        resp = client.post(URL, json=body, headers=auth_headers)
        assert resp.status_code == 200, resp.text
        payload = resp.json()
        assert payload["observationStale"] is True
        assert 29.0 <= payload["observationAgeS"] <= 40.0
        assert payload["quality"] == "reliable"

    def test_fresh_batch_reports_not_stale(self, client, auth_headers, rich_maps):
        payload = _estimate(client, auth_headers, _obs_at_expect_p())
        assert payload["observationStale"] is False
        assert payload["observationAgeS"] is not None

    def test_reliable_estimate_near_true_position(self, client, auth_headers, rich_maps):
        # 期望点 (-25,-68)：平面距三真实信标 8.8/17.2/14.6m，
        # 按 RSSI@1m=-71 斜距反推整数 RSSI 后解算偏差经真实 solver 验证 <1.5m
        obs = _obs_at_expect_p()
        # 几何前提：三观测点平面距期望点均 ≥4m（对应 RSSI 约 -83 dBm，仍高于噪声底）
        assert min(math.dist(EXPECT_P, b[1:]) for b in (BK_A, BK_B, BK_C)) >= 4.0
        body = _estimate(client, auth_headers, obs)
        assert body["quality"] == "reliable"
        assert body["position"]["floorId"] == "1"
        # 整数 RSSI 量化会引入亚米级偏差，此处只断言邻域正确
        assert abs(body["position"]["x"] - EXPECT_P[0]) < 1.5
        assert abs(body["position"]["y"] - EXPECT_P[1]) < 1.5
        assert body["confidence"] >= 0.8
        assert body["ignoredBeaconIds"] == []
        assert body["algorithmVersion"] == "location-0.3"
        assert body["paramsVersion"] == "unset"
        assert body["estimateId"].startswith("loc_")
        assert body["sequence"] == 1

    def test_unknown_beacons_reported_not_used(self, client, auth_headers, rich_maps):
        obs = [*_obs_at_expect_p(), ("GHOST-9", -40)]
        body = _estimate(client, auth_headers, obs)
        assert body["ignoredBeaconIds"] == ["GHOST-9"]
        assert body["quality"] in ("reliable", "degraded")

    def test_robust_rssi_is_opt_in_and_estimates_consistent_ranges(self, client, auth_headers, rich_maps):
        obs = _obs_at_expect_p()
        robust = _estimate(client, auth_headers, obs, ble_algorithm="robust_rssi")
        assert robust["algorithmVersion"] == "location-rssi-robust-0.1"
        assert robust["quality"] == "reliable"
        assert robust["ignoredBeaconIds"] == []
        position = robust["position"]
        assert math.dist(EXPECT_P, (position["x"], position["y"])) < 1.5
        legacy = _estimate(client, auth_headers, obs, sequence=2)
        assert legacy["algorithmVersion"] == "location-0.3"

    def test_robust_rssi_rejects_inconsistent_observations(self, client, auth_headers, rich_maps):
        obs = [(beacon[0], -53) for beacon in (BK_A, BK_B, BK_C)]
        result = _estimate(client, auth_headers, obs, ble_algorithm="robust_rssi")
        assert result["algorithmVersion"] == "location-rssi-robust-0.1"
        assert result["quality"] in ("lost", "unreliable")
        assert result["position"] is None

    def test_robust_rssi_can_reject_one_unusually_strong_beacon(self):
        from pathai_backend.location_solver import BeaconInput, LocationParams, estimate_location
        from pathai_backend.map_package.schema import MapPackage

        pkg = MapPackage.model_validate_json((MAPS_DATA_DIR / f"{SAMPLE}.json").read_bytes())
        phone = (*EXPECT_P, PHONE_HEIGHT_M)
        params = LocationParams(rssi_at_1m=-66, path_loss_n=2.37)
        anchors = sorted(
            (b for b in pkg.beacons if b.floorId == "1" and b.installHeightM is not None),
            key=lambda b: math.dist(phone, (b.x, b.y, b.installHeightM)),
        )[:6]
        outlier = anchors[4].beaconId
        observations = []
        for anchor in anchors:
            distance = math.dist(phone, (anchor.x, anchor.y, anchor.installHeightM))
            rssi = round(params.rssi_at_1m - 10 * params.path_loss_n * math.log10(distance))
            observations.append(
                BeaconInput(anchor.beaconId, rssi + (12 if anchor.beaconId == outlier else 0))
            )

        result = estimate_location(pkg, observations, "1", params, robust_rssi=True)
        assert result.quality.value in ("reliable", "degraded")
        assert result.ignored_beacon_ids == (outlier,)
        assert result.x is not None and result.y is not None
        assert math.dist(EXPECT_P, (result.x, result.y)) < 1.5

    def test_robust_rssi_rejects_collinear_anchors(self):
        from pathai_backend.location_solver import BeaconInput, estimate_location
        from pathai_backend.map_package.schema import MapPackage

        pkg = MapPackage.model_validate_json((MAPS_DATA_DIR / f"{SAMPLE}.json").read_bytes())
        anchors = [
            b.model_copy(update={"y": -70.0})
            for b in pkg.beacons if b.beaconId in {BK_A[0], BK_B[0], BK_C[0]}
        ]
        pkg = pkg.model_copy(update={"beacons": anchors})
        observations = [
            BeaconInput(b.beaconId, _rssi_for(EXPECT_P, (b.beaconId, b.x, b.y))) for b in anchors
        ]
        result = estimate_location(pkg, observations, "1", robust_rssi=True)
        assert result.quality.value in ("lost", "unreliable")
        assert result.x is None and result.y is None

    def test_floor_hint_mismatch_beacons_ignored_lost(self, client, auth_headers, rich_maps, caplog):
        obs = [("BK-02-001", -50), ("BK-02-002", -50), ("BK-02-003", -50)]
        body = _estimate(client, auth_headers, obs, floor_hint="1")
        assert body["quality"] == "lost"
        assert body["position"] is None
        assert body["ignoredBeaconIds"] == ["BK-02-001", "BK-02-002", "BK-02-003"]
        assert f"estimate_id={body['estimateId']}" in caplog.text
        assert "reason=insufficient_same_floor_beacons" in caplog.text
        assert "submitted=3 used=0" in caplog.text
        assert "'other_floor': 3" in caplog.text

    def test_auto_floor_by_majority_and_rssi(self, client, auth_headers, rich_maps):
        # 两层各 3 条观测数量并列；一层平均 RSSI 更强（二层取弱信号）→ 选一层
        obs = [
            *_obs_at_expect_p(),
            ("BK-02-001", -100), ("BK-02-002", -100), ("BK-02-003", -100),
        ]
        body = _estimate(client, auth_headers, obs)
        assert body["position"]["floorId"] == "1"

    def test_auto_floor_by_majority_count(self, client, auth_headers, rich_maps):
        # 一层 3 条、二层 2 条 → 数量多数选一层
        obs = [
            *_obs_at_expect_p(),
            ("BK-02-001", -60), ("BK-02-002", -60),
        ]
        body = _estimate(client, auth_headers, obs)
        assert body["position"]["floorId"] == "1"

    def test_fewer_than_three_beacons_lost(self, client, auth_headers, rich_maps):
        body = _estimate(client, auth_headers, [(BK_A[0], -60), (BK_B[0], -60)])
        assert body["quality"] == "lost"
        assert body["position"] is None
        assert body["confidence"] == 0.0

    def test_missing_install_height_beacons_ignored_lost(
        self, client, auth_headers, rich_maps, maps_dir
    ):
        # spec 0.3.1：缺 installHeightM 属部署数据错误——信标不参与解算、
        # 不按无高度模型静默替代；有效信标不足 3 个时 lost 且不回退 2D。
        path = maps_dir / "school-building-01" / f"{SAMPLE}.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        stripped = {BK_A[0], BK_B[0], BK_C[0]}
        for beacon in data["beacons"]:
            if beacon["beaconId"] in stripped:
                del beacon["installHeightM"]
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        _reload(rich_maps, maps_dir)

        body = _estimate(client, auth_headers, _obs_at_expect_p())
        assert body["quality"] == "lost"
        assert body["position"] is None
        assert body["ignoredBeaconIds"] == sorted(stripped)

    def test_unknown_floor_hint_lost(self, client, auth_headers, rich_maps):
        body = _estimate(client, auth_headers, [(BK_A[0], -60)], floor_hint="9")
        assert body["quality"] == "lost"
        assert body["position"] is None

    def test_heading_echo_and_normalize(self, client, auth_headers, rich_maps):
        body = _estimate(client, auth_headers, [(BK_A[0], -60)], imu={"samples": [], "headingDeg": 405.0})
        assert body["headingDeg"] == 45.0
        body = _estimate(client, auth_headers, [(BK_A[0], -60)])
        assert body["headingDeg"] is None

    def test_matched_area_is_unset_outside_named_room(self, client, auth_headers, rich_maps):
        obs = _obs_at_expect_p()
        body = _estimate(client, auth_headers, obs)
        assert body["quality"] == "reliable"
        assert body["matchedArea"] is None

    def test_matched_area_uses_the_room_polygon(self):
        from pathai_backend.map_package.schema import MapPackage
        from pathai_backend.routers.location import _matched_area

        pkg = MapPackage.model_validate_json((MAPS_DATA_DIR / f"{SAMPLE}.json").read_bytes())
        area = _matched_area(pkg, -82.20791, -13.21672, "1")
        assert area is not None and area.placeId == "F1-RM-0002"
        assert _matched_area(pkg, -59.114, -12.344, "1") is None

    def test_robust_rssi_retries_after_a_poor_initial_fit(self):
        from pathai_backend.location_solver import BeaconInput, LocationParams, estimate_location
        from pathai_backend.map_package.schema import MapPackage

        pkg = MapPackage.model_validate_json((MAPS_DATA_DIR / "2026-11-28.2.json").read_bytes())
        # 模拟走廊点上的 RSSI 扰动。最低初始损失的候选在旧版会陷入平台。
        observations = [
            BeaconInput("BK-01-014", -72), BeaconInput("BK-Q-F1-011", -76),
            BeaconInput("BK-01-002", -76), BeaconInput("BK-Q-F1-010", -86),
            BeaconInput("BK-01-022", -86), BeaconInput("BK-01-008", -86),
            BeaconInput("BK-01-009", -89),
        ]
        params = LocationParams(rssi_at_1m=-66, path_loss_n=2.37)
        result = estimate_location(pkg, observations, "1", params, robust_rssi=True)
        assert result.quality.value == "reliable"
        assert result.used_beacon_count == 6
        assert result.x is not None and result.y is not None
        assert math.dist((result.x, result.y), (-59.114, -12.344)) < 2

    def test_robust_rssi_accepts_minority_inliers(self, monkeypatch):
        """现场回归：6 枚观测只有 3 枚 inlier 时仍应给坐标。

        旧版「inlier 数 ×2 ≤ 总数」一票否决会把 3/6 的可用解判为 lost，
        2026-11-29 12:48 现场复现（submitted=6 used=3 residual_db=0.014）。
        """
        from pathai_backend import location_solver
        from pathai_backend.location_solver import BeaconInput, LocationParams, estimate_location
        from pathai_backend.map_package.schema import MapPackage

        pkg = MapPackage.model_validate_json((MAPS_DATA_DIR / "2026-11-28.2.json").read_bytes())
        params = LocationParams(rssi_at_1m=-66, path_loss_n=2.37)
        truth = (EXPECT_P[0], EXPECT_P[1], PHONE_HEIGHT_M)
        monkeypatch.setattr(location_solver, "_fit_rssi", lambda candidates, params: truth)
        anchors = sorted(
            (b for b in pkg.beacons if b.floorId == "1" and b.installHeightM is not None),
            key=lambda b: math.dist(truth, (b.x, b.y, b.installHeightM)),
        )[:6]
        observations = []
        for index, anchor in enumerate(anchors):
            distance = math.dist(truth, (anchor.x, anchor.y, anchor.installHeightM))
            rssi = round(params.rssi_at_1m - 10 * params.path_loss_n * math.log10(distance))
            # 一半观测人为偏 10 dB，超过 4 dB inlier 门限
            observations.append(BeaconInput(anchor.beaconId, rssi + (10 if index % 2 else 0)))

        result = estimate_location(pkg, observations, "1", params, robust_rssi=True)
        assert result.used_beacon_count == 3
        assert result.x is not None and result.y is not None
        assert result.quality.value in ("reliable", "degraded")

    def test_robust_rssi_falls_back_when_fit_fails(self, monkeypatch):
        """稳健拟合无解时回退非稳健三点解算，而不是直接 lost（现场 4 枚信标场景）。"""
        from pathai_backend import location_solver
        from pathai_backend.location_solver import BeaconInput, LocationParams, estimate_location
        from pathai_backend.map_package.schema import MapPackage

        pkg = MapPackage.model_validate_json((MAPS_DATA_DIR / "2026-11-28.2.json").read_bytes())
        params = LocationParams(rssi_at_1m=-66, path_loss_n=2.37)
        truth = (EXPECT_P[0], EXPECT_P[1], PHONE_HEIGHT_M)
        anchors = sorted(
            (b for b in pkg.beacons if b.floorId == "1" and b.installHeightM is not None),
            key=lambda b: math.dist(truth, (b.x, b.y, b.installHeightM)),
        )[:4]
        observations = [
            BeaconInput(b.beaconId, _rssi_for(EXPECT_P, (b.beaconId, b.x, b.y))) for b in anchors
        ]
        monkeypatch.setattr(location_solver, "_fit_rssi", lambda candidates, params: None)

        result = estimate_location(pkg, observations, "1", params, robust_rssi=True)
        assert result.failure_reason is None
        assert result.x is not None and result.y is not None
        assert result.quality.value in ("reliable", "degraded")


class TestSurroundings:
    """查周边契约：仅 includeSurroundings=true 时返回，可信定位才有清单。"""

    def test_absent_by_default_keeps_legacy_payload(self, client, auth_headers, rich_maps):
        body = _estimate(client, auth_headers, _obs_at_expect_p())
        assert body["surroundings"] is None

    def test_reliable_position_returns_sorted_nearby_elements(
        self, client, auth_headers, rich_maps
    ):
        body = _estimate(
            client,
            auth_headers,
            _obs_at_expect_p(),
            imu={"samples": [], "headingDeg": 90},
            include_surroundings=True,
        )
        assert body["quality"] == "reliable"
        items = body["surroundings"]
        assert isinstance(items, list) and items
        assert len(items) <= 8
        distances = [item["distanceMeters"] for item in items]
        assert distances == sorted(distances)
        assert all(0 < distance <= 8.0 for distance in distances)
        for item in items:
            assert set(item) == {
                "name", "elementType", "clockDirection", "distanceMeters", "accessibilityNote"
            }
            assert 1 <= item["clockDirection"] <= 12
            assert item["name"]
            assert item["elementType"]
        # 期望点附近有常开防火门；提示文案与语音链路同一口径
        doors = [i for i in items if i["elementType"] == "fire_door_normally_open"]
        assert doors and doors[0]["accessibilityNote"] == "常开防火门，可直接通行"

    def test_lost_position_returns_empty_list(self, client, auth_headers, rich_maps):
        body = _estimate(
            client,
            auth_headers,
            [(BK_A[0], -60), (BK_B[0], -60)],
            include_surroundings=True,
        )
        assert body["quality"] == "lost"
        assert body["position"] is None
        assert body["surroundings"] == []


class TestLocationParamsConfig:
    """解算参数配置注入与 fail-safe 反例（docs/28 §5.4 / §7）。"""

    def test_configured_baseline_injected_and_versioned(
        self, client, auth_headers, rich_maps, settings
    ):
        # 以 -60 dBm 为 1m 基准反推同一期望点的观测（斜距模型）；若服务端仍用默认 -71，
        # 距离会整体放大约 3.5 倍、几何不一致而降级，故 reliable 即证明配置已生效。
        rich_maps.state.settings = replace(
            settings, location_rssi_at_1m=-60.0, location_params_version="loc-test.1"
        )
        obs = [
            (b[0], round(-60.0 - 20 * math.log10(_slant_m(EXPECT_P, b))))
            for b in (BK_A, BK_B, BK_C)
        ]
        body = _estimate(client, auth_headers, obs)
        assert body["paramsVersion"] == "loc-test.1"
        assert body["quality"] == "reliable"
        assert abs(body["position"]["x"] - EXPECT_P[0]) < 1.5
        assert abs(body["position"]["y"] - EXPECT_P[1]) < 1.5

    def test_tx_power_baseline_misuse_is_unreliable(
        self, client, auth_headers, rich_maps, settings
    ):
        # 反例保护：把 1m 参考误设为广播档位（如 -10 dBm）时距离被严重低估，
        # 必须 fail-safe 为 unreliable 且不返回坐标。
        rich_maps.state.settings = replace(settings, location_rssi_at_1m=-10.0)
        body = _estimate(client, auth_headers, _obs_at_expect_p())
        assert body["quality"] == "unreliable"
        assert body["position"] is None


class TestSequenceGuard:
    def test_first_sequence_accepted_then_stale_rejected(self, client, auth_headers, rich_maps):
        obs = [("BK-01-001", -60)]
        first = _estimate(client, auth_headers, obs, sequence=5)
        assert first["sequence"] == 5
        resp = client.post(
            URL,
            json={"siteId": "school-building-01", "mapVersion": SAMPLE, "sequence": 4,
                  "collectedAt": _now(), "floorHint": None,
                  "beacons": [{"beaconId": "BK-01-001", "rssi": -60, "observedAt": _now()}]},
            headers=auth_headers,
        )
        assert resp.status_code == 409
        assert resp.json()["error"]["code"] == "STALE_LOCATION_BATCH"

    def test_equal_sequence_not_stale(self, client, auth_headers, rich_maps):
        obs = [("BK-01-001", -60)]
        _estimate(client, auth_headers, obs, sequence=5)
        again = _estimate(client, auth_headers, obs, sequence=5)
        assert again["sequence"] == 5

    def test_sequences_independent_per_site(self, client, auth_headers, rich_maps, maps_dir):
        # 其他场所无历史：同 sequence 不同 site 不受影响
        path = maps_dir / "school-building-01" / f"{SAMPLE}.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["siteId"] = "school-building-02"
        (maps_dir / "school-building-02").mkdir()
        (maps_dir / "school-building-02" / f"{SAMPLE}.json").write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8"
        )
        _reload(rich_maps, maps_dir)
        resp = client.post(
            URL,
            json={"siteId": "school-building-02", "mapVersion": SAMPLE, "sequence": 1,
                  "collectedAt": _now(), "floorHint": None,
                  "beacons": [{"beaconId": "BK-01-001", "rssi": -60, "observedAt": _now()}]},
            headers=auth_headers,
        )
        assert resp.status_code == 200

    @pytest.mark.parametrize("sequence", [0, -1])
    def test_invalid_sequence_400(self, client, auth_headers, sequence):
        resp = client.post(
            URL,
            json={"siteId": "school-building-01", "mapVersion": SAMPLE,
                  "sequence": sequence, "collectedAt": _now(),
                  "beacons": [{"beaconId": "B", "rssi": -60, "observedAt": _now()}]},
            headers=auth_headers,
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "INVALID_REQUEST"

    def test_rssi_out_of_range_400(self, client, auth_headers):
        resp = client.post(
            URL,
            json={"siteId": "school-building-01", "mapVersion": SAMPLE,
                  "sequence": 1, "collectedAt": _now(),
                  "beacons": [{"beaconId": "B", "rssi": -10, "observedAt": _now()}]},
            headers=auth_headers,
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "INVALID_REQUEST"


class TestPerBeaconCalibration:
    """逐信标 bias/σ 开关（默认关闭）：开启后 B 臂参数版本留痕。"""

    def test_switch_off_keeps_params_version(self, client, auth_headers, rich_maps):
        body = _estimate(client, auth_headers, [("BK-01-001", -60), ("BK-01-004", -62),
                                                ("BK-01-005", -64)])
        assert body["paramsVersion"] == "unset"

    def test_switch_on_applies_calibration(self, client, app, auth_headers, rich_maps,
                                           tmp_path):
        from pathai_backend.advanced_localization import reset_calibration_cache

        pkg = app.state.map_repository.latest("school-building-01").pkg
        payload = {
            "status": "ok",
            "radio": {"rssiAt1m": -71.0, "pathLossN": 2.0},
            "beacons": {
                f"{int(b.major)}:{int(b.minor)}": {
                    "biasDb": 1.5, "sigmaDb": 1.0, "samples": 30, "calibrated": True}
                for b in pkg.beacons if b.major is not None and b.minor is not None
            },
        }
        (tmp_path / "beacon_radio_params.json").write_text(
            json.dumps(payload), encoding="utf-8")
        app.state.settings = replace(
            app.state.settings,
            location_per_beacon_calib_enabled=True,
            calibration_grid_baseline_dir=tmp_path,
        )
        reset_calibration_cache()
        body = _estimate(client, auth_headers, [("BK-01-001", -60), ("BK-01-004", -62),
                                                ("BK-01-005", -64)])
        assert body["paramsVersion"] == "unset+pbcal"
