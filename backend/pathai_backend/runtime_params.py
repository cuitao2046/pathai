# -*- coding: utf-8 -*-
"""定位参数运行时热切换（specs/calibration-console §6.7）。

- 生效参数以数据库 `calibration_active_pointer` 为唯一真源；
- 每个 worker 最多缓存 `calibration_params_ttl_s` 秒，apply 后秒级收敛；
- 未 apply 过时回退到环境变量冻结值（`app.state.settings`），保持现有部署语义；
- 读取失败（表缺失/数据库瞬断）不得让定位接口 500，按过期缓存或环境值降级。
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import replace
from typing import Callable

from pathai_backend.config import Settings
from pathai_backend.database import session_scope
from pathai_backend.models import (
    CalibrationActivePointer,
    LocationParamVersion,
    NavPolicy,
)

#: 单场地部署（与地图包目录一致）；多站点不在本阶段范围。
DEFAULT_SITE_ID = "school-building-01"

logger = logging.getLogger(__name__)


class RuntimeParams:
    """数据库参数覆盖层。

    `base` 可以是 Settings 或返回当前 Settings 的 callable：后者让环境冻结值也能
    随 `app.state.settings` 变化（测试与热改配置场景），缓存只缓存数据库覆盖值，
    不会把旧的 base 一起缓存住。
    """

    def __init__(self, base: Settings | Callable[[], Settings]) -> None:
        self._provider: Callable[[], Settings] = base if callable(base) else (lambda: base)
        initial = self._provider()
        self._db_values: dict[str, object] | None = None
        self._param_version = initial.location_params_version
        self._grid_version: str | None = None
        self._nav_from_db = False
        self._calibration_from_db = False
        #: 最近一次读取失败的原因；非空表示本次解算可能用了环境兜底值。
        self._load_error: str | None = None
        self._loaded_at = 0.0
        self._lock = threading.Lock()

    @property
    def _base(self) -> Settings:
        return self._provider()

    @property
    def ttl_s(self) -> float:
        return max(0.0, float(self._base.calibration_params_ttl_s))

    def get(self) -> Settings:
        if self.ttl_s > 0 and (time.monotonic() - self._loaded_at) < self.ttl_s:
            return self._materialize()
        with self._lock:
            if self.ttl_s > 0 and (time.monotonic() - self._loaded_at) < self.ttl_s:
                return self._materialize()
            self._reload()
            return self._materialize()

    def _materialize(self) -> Settings:
        base = self._base
        if self._db_values is None:
            return base
        return replace(base, **self._db_values, location_params_version=self._param_version)

    def invalidate(self) -> None:
        with self._lock:
            self._loaded_at = 0.0

    def snapshot(self) -> dict[str, str | None]:
        self.get()
        return {
            "paramVersion": self._param_version,
            "gridVersion": self._grid_version,
            "source": "db" if self._calibration_from_db else "env",
            "navPolicySource": "db" if self._nav_from_db else "env",
            #: 非空表示标定库读取异常、当前解算可能未使用现场标定参数。
            "degraded": self._load_error,
        }

    def _reload(self) -> None:
        self._loaded_at = time.monotonic()
        session = None
        try:
            session = session_scope()
            pointer = session.get(CalibrationActivePointer, DEFAULT_SITE_ID)
            if pointer is None:
                self._db_values = None
                self._param_version = self._base.location_params_version
                self._grid_version = None
                self._calibration_from_db = False
                self._load_error = None
            else:
                row = session.get(LocationParamVersion, pointer.param_version)
                if row is None:
                    # 指针存在但版本行缺失：不得静默用环境兜底值，必须留下可追溯标记。
                    self._db_values = None
                    self._param_version = pointer.param_version
                    self._calibration_from_db = False
                    self._load_error = "param_version_missing"
                    logger.error(
                        "标定库指针 %s 指向的参数版本不存在，定位将使用环境兜底值",
                        pointer.param_version,
                    )
                    # 不提前 return：导航阈值与定位参数互不依赖，下方 NavPolicy 仍须加载。
                else:
                    self._db_values = {
                        "location_rssi_at_1m": row.rssi_at_1m,
                        "location_path_loss_n": row.path_loss_n,
                        "location_residual_reliable_m": row.residual_reliable_m,
                        "location_residual_degraded_m": row.residual_degraded_m,
                    }
                    self._param_version = row.version
                    self._grid_version = row.grid_version
                    self._calibration_from_db = True
                    self._load_error = None
            # 导航判定阈值与定位参数共用同一个覆盖层，二者互不依赖。
            nav = session.get(NavPolicy, DEFAULT_SITE_ID)
            if nav is not None:
                values = dict(self._db_values or {})
                values.update(
                    {
                        "nav_arrival_radius_m": nav.arrival_radius_m,
                        "nav_turn_prompt_distance_m": nav.turn_prompt_distance_m,
                    }
                )
                self._db_values = values
                self._nav_from_db = True
            else:
                self._nav_from_db = False
        except Exception:
            # 表未建/瞬断：保留上次缓存；从未加载成功则使用环境值（标记为 degraded）。
            self._load_error = "db_unavailable"
            logger.warning("读取标定库失败，按上次缓存或环境兜底值继续", exc_info=True)
            return
        finally:
            if session is not None:
                session.close()
