# -*- coding: utf-8 -*-
"""P0-3 拟合器单测（docs/37 阶段 E3）：合成样本应能还原 A/n 与逐信标 bias/σ。"""
from __future__ import annotations

import json
import math
import random
import sys
from pathlib import Path

import pytest

#: 交付脚本位于仓库 src/tools，测试需把仓库根加入导入路径。
ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.tools.fit_per_beacon_calibration import (  # noqa: E402
    CalibrationSample,
    fit_radio_calibration,
    load_records_field_segments,
    samples_from_records,
)


def _synthetic_samples(
    *,
    a: float = -60.0,
    n: float = 2.6,
    biases: dict[str, float] | None = None,
    count: int = 40,
    sigma: float = 1.0,
    seed: int = 7,
) -> list[CalibrationSample]:
    rng = random.Random(seed)
    biases = biases or {"1:101": 4.0, "1:102": -3.0}
    samples: list[CalibrationSample] = []
    for key, bias in biases.items():
        for _ in range(count):
            distance = rng.uniform(1.0, 10.0)
            rssi = a - 10.0 * n * math.log10(distance) + bias + rng.gauss(0.0, sigma)
            samples.append(CalibrationSample(key=key, distance_m=distance, rssi=rssi))
    return samples


def test_fit_recovers_known_radio_and_bias() -> None:
    report = fit_radio_calibration(_synthetic_samples())
    assert report["status"] == "ok"
    radio = report["radio"]
    assert radio["rssiAt1m"] == pytest.approx(-60.0, abs=1.5)
    assert radio["pathLossN"] == pytest.approx(2.6, abs=0.3)
    assert radio["calibratedBeaconCount"] == 2

    positive = report["beacons"]["1:101"]
    negative = report["beacons"]["1:102"]
    assert positive["calibrated"] is True
    assert negative["calibrated"] is True
    # bias 经过 N/(N+10) 收缩，符号与量级仍应保留。
    assert 1.5 < positive["biasDb"] < 4.0
    assert -4.0 < negative["biasDb"] < -1.5
    assert positive["sigmaDb"] == pytest.approx(1.0, abs=0.4)


def test_fit_insufficient_data() -> None:
    report = fit_radio_calibration([])
    assert report["status"] == "insufficient_data"
    assert report["reason"] == "too_few_samples"
    assert "beacons" not in report


def test_fit_with_fixed_radio_keeps_gnss_params() -> None:
    """B 臂在线 A/n 固定时，bias 应以该模型为基准，而不是样本重拟合的 A/n。"""
    report = fit_radio_calibration(
        _synthetic_samples(a=-60.0, n=2.6), fixed_radio=(-60.0, 2.6)
    )
    assert report["status"] == "ok"
    assert report["radio"]["source"] == "fixed"
    assert report["radio"]["rssiAt1m"] == -60.0
    assert report["radio"]["pathLossN"] == 2.6
    assert report["beacons"]["1:101"]["biasDb"] == pytest.approx(4.0 * 40 / 50, abs=0.6)

    # 固定 A/n 与实际数据明显不符时，bias 会被整体拉偏，须拒绝而不是静默产出。
    mismatched = fit_radio_calibration(
        _synthetic_samples(a=-60.0, n=2.6), fixed_radio=(-20.0, 2.6)
    )
    assert mismatched["status"] == "insufficient_data"
    assert mismatched["reason"] == "implausible_fixed_radio"


def test_fit_small_sample_beacon_not_calibrated() -> None:
    rng = random.Random(11)
    samples = [
        CalibrationSample("1:201", rng.uniform(1.0, 2.0), -60.0 + rng.gauss(0, 1))
        for _ in range(5)
    ]
    samples += _synthetic_samples(count=40)
    report = fit_radio_calibration(samples)
    assert report["status"] == "ok"
    assert report["beacons"]["1:201"]["calibrated"] is False
    assert report["beacons"]["1:201"]["biasDb"] == 0.0


def test_samples_from_records_computes_slant_distance() -> None:
    catalog = {
        "1:101": {
            "beaconId": "BK-01-001",
            "floorId": "1",
            "x": 0.0,
            "y": 0.0,
            "installHeightM": 2.5,
        }
    }
    records = [
        {
            "coordinates": [3.0, 4.0],
            "beacons": [
                {"major": 1, "minor": 101, "rssi": -70.0},
                {"major": 9, "minor": 999, "rssi": -70.0},  # 未知信标：剔除
            ],
        },
        {"coordinates": [100.0, 100.0], "beacons": [{"major": 1, "minor": 101, "rssi": -80.0}]},
    ]
    samples = samples_from_records(records, catalog, phone_height_m=1.2, max_range_m=11.0)
    assert len(samples) == 1
    assert samples[0].key == "1:101"
    assert samples[0].distance_m == pytest.approx(math.hypot(5.0, 1.3))


def _field_segment_db(path: Path, rows: list[tuple[str, str, dict]]) -> Path:
    """构造最小 field_records 库（kind/record_id/payload）。"""
    import sqlite3

    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE field_records (kind TEXT, record_id TEXT, operator TEXT, payload TEXT)"
    )
    connection.executemany(
        "INSERT INTO field_records VALUES (?, ?, ?, ?)",
        [(kind, record_id, "tester", json.dumps(payload)) for kind, record_id, payload in rows],
    )
    connection.commit()
    connection.close()
    return path


def test_load_records_field_segments_rebuilds_records(tmp_path: Path) -> None:
    """active 指纹库为空时，直接从现场 FP 段重建带坐标的记录（RSSI 取中位数）。"""
    db_path = _field_segment_db(tmp_path / "field.db", [
        ("plan", "plan-FP",
         {"planId": "plan-FP", "task": "FP",
          "points": [{"pointId": "FP-00", "floorId": "1", "x": 1.0, "y": 2.0}]}),
        ("segment", "s1",
         {"segmentId": "s1", "task": "FP", "status": "complete", "planId": "plan-FP",
          "pointId": "FP-00", "orientation": "N",
          "rssi": [{"beacon": "BK-1", "rssi": -60}, {"beacon": "BK-1", "rssi": -62},
                   {"beacon": "BK-2", "rssi": -70}, {"beacon": "BK-3", "rssi": -75},
                   {"beacon": "BK-X", "rssi": -60}]}),  # 台账未登记：剔除
        ("segment", "s2",
         {"segmentId": "s2", "task": "FP", "status": "suspect", "planId": "plan-FP",
          "pointId": "FP-00", "orientation": "E",
          "rssi": [{"beacon": "BK-1", "rssi": -50}, {"beacon": "BK-2", "rssi": -50},
                   {"beacon": "BK-3", "rssi": -50}]}),  # 非 complete：跳过
    ])
    catalog = {
        f"1:{minor}": {"beaconId": f"BK-{index}", "floorId": "1", "x": 0.0, "y": 0.0,
                       "installHeightM": 2.5}
        for index, minor in ((1, 11), (2, 12), (3, 13))
    }
    records = load_records_field_segments(db_path, catalog)
    assert len(records) == 1
    assert records[0]["coordinates"] == [1.0, 2.0]
    assert [(item["minor"], item["rssi"]) for item in records[0]["beacons"]] == [
        (11, -61.0), (12, -70.0), (13, -75.0)
    ]
