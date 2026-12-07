# -*- coding: utf-8 -*-
"""API-05 位置估计契约（docs/24 §8 API-05）。

第一阶段仅使用 BLE 快照做三点定位解算；IMU 字段为接口预留，不参与解算。
RSSI 接受范围 -100..-20 dBm 为工程默认值，现场标定后冻结。
"""
from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import Field, model_validator

from pathai_backend.schemas.common import (
    GeoPosition,
    LocationQuality,
    StrictModel,
    TRUSTED_QUALITIES,
)

#: 工程初始默认值（spec REQ-LOCATION），非现场标定结果。
RSSI_MIN_DBM = -100
RSSI_MAX_DBM = -20
#: 单批信标观测上限（契约冻结时的工程默认，防单请求过大）。
MAX_BEACONS_PER_BATCH = 200


class BeaconObservation(StrictModel):
    beaconId: str = Field(min_length=1, max_length=64)
    rssi: int = Field(ge=RSSI_MIN_DBM, le=RSSI_MAX_DBM)
    observedAt: datetime


class ImuSample(StrictModel):
    timestampMs: int = Field(ge=0)
    gyroRadS: list[float] = Field(min_length=3, max_length=3)
    accelMS2: list[float] = Field(min_length=3, max_length=3)


class ImuPayload(StrictModel):
    samples: list[ImuSample] = Field(max_length=500)
    headingDeg: float | None = None  # 设备原始朝向，不做范围约束


class LocationEstimateRequest(StrictModel):
    siteId: str = Field(min_length=1)
    mapVersion: str = Field(min_length=1)
    sequence: int = Field(ge=1)
    collectedAt: datetime
    floorHint: str | None = Field(default=None, min_length=1)
    beacons: list[BeaconObservation] = Field(
        min_length=1, max_length=MAX_BEACONS_PER_BATCH
    )
    imu: ImuPayload | None = None
    #: 是否启用指纹库优先匹配（设置页开关，默认关闭＝仅蓝牙三点定位）。
    #: 缺省字段时请求体与旧版完全一致，服务端行为不变。
    useFingerprintDb: bool = False
    #: 日常定位的 BLE 解算选择。指纹命中优先，冻结实验由实验配置决定。
    bleAlgorithm: Literal["legacy", "robust_rssi"] = "legacy"
    experimentConfigId: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,128}$")
    experimentMethod: Literal["B", "C", "advanced"] | None = None
    #: 查周边动作：同一次定位响应内附上 8m 内周边要素清单。
    #: 缺省为 False，请求体与旧版一致且不额外计算。
    includeSurroundings: bool = False


class MatchedArea(StrictModel):
    placeId: str = Field(min_length=1)
    name: str = Field(min_length=1)


class SurroundingElement(StrictModel):
    """周边关键要素（spec REQ-VOICE-02；8m 内按距离升序）。

    只暴露可播报语义，不带拓扑编号/绝对坐标；时钟方向以用户朝向为基准。
    """

    name: str = Field(min_length=1)
    elementType: str = Field(min_length=1)
    clockDirection: int = Field(ge=1, le=12)
    distanceMeters: float = Field(ge=0)
    accessibilityNote: str | None = None


class FingerprintMatchInfo(StrictModel):
    """指纹库命中详情（便于客户端/排查判断本次定位来源）。"""

    libraryVersion: str = Field(min_length=1)
    fpId: str = Field(min_length=1)
    floorId: str = Field(min_length=1)
    confidence: float = Field(ge=0, le=1)
    rmseDb: float = Field(ge=0)
    overlap: int = Field(ge=1)


class PositionEstimateResponse(StrictModel):
    estimateId: str = Field(min_length=1)
    sequence: int = Field(ge=1)
    mapVersion: str = Field(min_length=1)
    position: GeoPosition | None = None
    headingDeg: float | None = Field(default=None, ge=0, lt=360)
    confidence: float = Field(ge=0, le=1)
    quality: LocationQuality
    matchedArea: MatchedArea | None = None
    algorithmVersion: str = Field(min_length=1)
    #: 解算参数版本（docs/28 §5.4）：与 mapVersion/algorithmVersion 一起追溯本次结果
    paramsVersion: str = Field(min_length=1)
    #: 参数来源：db=标定库生效版本（正常路径）；env=库不可用时的环境兜底值。
    #: env 意味着本次结果未使用现场标定参数，统计时必须单列。
    paramsSource: str = Field(default="env", pattern="^(db|env)$")
    observedAt: datetime
    ignoredBeaconIds: list[str] = Field(default_factory=list)
    #: 本次坐标来源：指纹库命中 / 蓝牙三点定位（默认，与旧版行为一致）。
    positionSource: str = Field(default="trilateration", pattern="^(fingerprint|trilateration)$")
    #: 指纹库命中详情；positionSource=trilateration 时恒为 None。
    fingerprint: FingerprintMatchInfo | None = None
    #: 请求启用指纹库但降级到三点定位的原因（未启用时为 None）。
    fallbackReason: str | None = None
    #: 周边要素：仅请求 includeSurroundings=true 时返回（可信定位下可能为空数组）。
    surroundings: list[SurroundingElement] | None = None
    #: 本次观测龄（秒，按服务端时钟）。仅作提示：采集是否够新由客户端判断。
    observationAgeS: float | None = None
    #: 观测龄是否已超过提示阈值（默认 15 s）。不会导致请求失败。
    observationStale: bool = False

    @model_validator(mode="after")
    def _check_position_trust(self) -> "PositionEstimateResponse":
        if self.quality in TRUSTED_QUALITIES and self.position is None:
            raise ValueError("quality=reliable/degraded 时必须返回 position")
        return self
