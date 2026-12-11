# -*- coding: utf-8 -*-
"""评审 §19：标定版本行缺失时仍须加载 NavPolicy，不能提前 return。"""
from __future__ import annotations

from pathai_backend.database import session_scope
from pathai_backend.models import CalibrationActivePointer, NavPolicy
from pathai_backend.runtime_params import DEFAULT_SITE_ID, RuntimeParams


def test_missing_param_version_still_loads_nav_policy(app, settings):
    with session_scope() as db:
        db.add(
            CalibrationActivePointer(
                site_id=DEFAULT_SITE_ID,
                param_version="missing-version",
                grid_version="missing-grid",
                updated_at_epoch=1,
            )
        )
        db.add(
            NavPolicy(
                site_id=DEFAULT_SITE_ID,
                arrival_radius_m=3.25,
                turn_prompt_distance_m=4.5,
                updated_at_epoch=1,
                updated_by="test",
            )
        )
        db.commit()

    params = RuntimeParams(lambda: settings)
    snap = params.snapshot()
    current = params.get()

    # 定位参数仍标记为降级、来源为环境值。
    assert snap["degraded"] == "param_version_missing"
    assert snap["source"] == "env"
    # 回归点：提前 return 曾让导航阈值静默留在环境值，且 snapshot 不体现。
    assert snap["navPolicySource"] == "db"
    assert current.nav_arrival_radius_m == 3.25
    assert current.nav_turn_prompt_distance_m == 4.5
