# -*- coding: utf-8 -*-
"""应用配置。

规则（specs/phase-1-indoor-navigation/spec.md §4）：
- 本地开发默认 SQLite 文件数据库（backend/.local/pathai.db，不入库）；
- Demo 必须显式配置 PATHAI_DATABASE_URL（托管 PostgreSQL），缺失时启动失败，
  不得静默回退 SQLite；
- 密钥（微信 AppSecret、openid 盐）由环境变量注入，禁止提交仓库或写日志。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from math import isfinite
from pathlib import Path

LOCAL_ENV = "local"
DEMO_ENV = "demo"
DEFAULT_FINGERPRINT_MIN_MARGIN_DB = 3.0
#: 三点定位三枚策略取值域（见 Settings.location_trio_policy）。
TRIO_POLICIES = ("always", "never", "inside")

# 本地默认数据库文件位置：backend/.local/pathai.db
_LOCAL_DB_FILE = Path(__file__).resolve().parent.parent / ".local" / "pathai.db"

_SQLITE_SCHEMES = ("sqlite",)
_POSTGRES_SCHEMES = ("postgresql", "postgresql+psycopg")


@dataclass(frozen=True)
class Settings:
    env: str = LOCAL_ENV
    database_url: str = ""
    wechat_appid: str = field(default="", repr=False)
    wechat_secret: str = field(default="", repr=False)
    openid_salt: str = field(default="", repr=False)
    # 讯飞开放平台（live 语音 ASR/TTS）：appid 两服务共用，key/secret 按服务分列
    xfyun_appid: str = field(default="", repr=False)
    xfyun_iat_api_key: str = field(default="", repr=False)
    xfyun_iat_api_secret: str = field(default="", repr=False)
    xfyun_tts_api_key: str = field(default="", repr=False)
    xfyun_tts_api_secret: str = field(default="", repr=False)
    #: 超拟人合成控制台接入地址，形如 wss://cbm01.cn-huabei-1.xf-yun.com/v1/private/xxx
    xfyun_tts_url: str = ""
    # LLM（OpenAI 兼容）：语音 Agent 意图解析；缺任一字段即视为未启用并降级规则解析
    llm_base_url: str = ""
    llm_api_key: str = field(default="", repr=False)
    llm_model: str = ""
    #: 实测火山方舟首 token 1.5~5.1s，8s 会误判超时；15s 为工程默认值
    llm_timeout_s: float = 15.0
    #: 结构化输出模式：json_object（DeepSeek/Qwen 通用）或 json_schema（OpenAI 系）
    llm_structured_mode: str = "json_object"
    #: 完整 LLM trace（原文 prompt + 结构化响应原文）；私有局域网调试期默认关闭
    llm_trace: bool = False
    token_ttl_seconds: int = 7200
    #: 请求体大小上限（字节）：客户端直连部署无反代兜底，服务端自行防超大 body 耗尽内存。
    #: 现有最大消费者是指纹库导入（8MB 校验），默认 10MB 覆盖之。
    max_body_bytes: int = 10 * 1024 * 1024
    # 本地联调假微信客户端开关：仅 env=local 允许开启（任意非空 code 均可换取稳定 openid）
    wechat_fake: bool = False
    # 地图包目录：约定 backend/maps_data/<siteId>/<mapVersion>.json
    map_data_dir: Path = Path(__file__).resolve().parent.parent / "maps_data"
    # 危险层目录：约定 backend/hazards_data/<siteId>.json（独立于地图包）
    hazard_data_dir: Path = Path(__file__).resolve().parent.parent / "hazards_data"
    # 对外可访问基地址：拼接 API-02 dataUrl；必须 HTTPS（契约校验强制）
    public_base_url: str = "https://localhost"
    local_discovery_port: int = 0
    local_business_port: int = 0
    local_pairing_admin_token: str = field(default="", repr=False)
    # 定位解算参数（docs/28 §5.4）：默认值均为工程占位，现场标定后冻结。
    # rssi_at_1m 是 1 m 处 measured power，不是信标广播档位 txPower。
    location_rssi_at_1m: float = -71.0
    location_path_loss_n: float = 2.0
    location_residual_reliable_m: float = 1.5
    #: 残差超过该值即不给坐标（failure_reason=residual_exceeded）。
    #: 2026-12-07 由 4.0 上调至 6.0：T4 430 段扫描显示 4~6 m 段误差中位 2.29 m、
    #: 与 ≤4 m 段无实质差异；6 m 以上的 8 段误差全部 >10 m，分界在 6 m。
    location_residual_degraded_m: float = 6.0
    #: 参数版本号（写入 API-05 响应与导航会话，便于跨版本追溯）
    location_params_version: str = "unset"
    # 定位算法优化开关（docs/37）：全部默认关闭，关闭时走既有 location_solver 链路。
    #: 总开关；为 False 时 advanced_localization 完全不参与请求。
    location_advanced_enabled: bool = False
    #: P0-1 指纹 top-k 加权坐标与三点逆方差融合。
    location_p01_knn_enabled: bool = False
    #: P0-2 α-β/CV-EKF 时序滤波与马氏门控。
    location_p02_temporal_enabled: bool = False
    #: P0-3 逐信标 bias/σ 标定应用。
    location_p03_calib_enabled: bool = False
    #: P1 墙体穿墙约束与投影。
    location_p1_wall_enabled: bool = False
    #: P1 固定 z 的 2D 加权解算。
    location_p1_fixed_z_enabled: bool = False
    #: 四向指纹方向模式（默认关闭）：开启后 C 与 advanced 的指纹匹配按地图系
    #: heading 选最近扇区；heading 缺失/边界时回退池化。是否启用由 T6 静态对比判定。
    location_fp_directional_enabled: bool = False
    #: 三点定位的三枚策略：always（只用几何最优三枚）/ never（用全部入选信标）/
    #: inside（三枚解落在三角形内才采信，否则退回全解）。1 m 密网格近场下 inside
    #: 兼得两者：T4 中位 2.41 m（全解 2.36）、T6 中位 1.68 m（纯三枚 1.79、全解 2.17）。
    location_trio_policy: str = "inside"
    #: 逐信标 bias/σ 进入三点解算（默认关闭）：开启后 B 臂（含 C 回退）在解算前扣除
    #: 逐信标 bias，并按 σ 相对可靠度加权；是否给 C 臂正式启用由 T6 静态对比判定。
    location_per_beacon_calib_enabled: bool = False
    fingerprint_min_margin_db: float = DEFAULT_FINGERPRINT_MIN_MARGIN_DB
    # 导航判定阈值（docs/现场测试方案.md 冻结值）：可在小程序设置页由测试人员修改，
    # 修改后写入 nav_policy 表并覆盖环境值；此处为环境冻结默认值。
    #: 距目的地节点小于该半径即判定到达
    nav_arrival_radius_m: float = 2.0
    #: 路口转向的提前播报距离（剩余距离降到该值时切换为转向指令）
    nav_turn_prompt_distance_m: float = 3.0
    # 标定控制台（specs/calibration-console）：样本/网格产物目录与运行时热切换 TTL
    calibration_data_dir: Path = Path(__file__).resolve().parent.parent / ".local" / "calibration"
    #: 网格基线（geo/台账/路线/虚拟信标）所在目录；缺失时 ready 判定为不可计算
    calibration_grid_baseline_dir: Path = Path(__file__).resolve().parent.parent.parent / "result"
    #: 多 worker 从库中读取生效参数的最长缓存时间（秒）
    calibration_params_ttl_s: float = 2.0

    def __post_init__(self) -> None:
        if not isfinite(self.fingerprint_min_margin_db) or self.fingerprint_min_margin_db < 0:
            raise ValueError("PATHAI_FINGERPRINT_MIN_MARGIN_DB 必须是有限的非负数")
        if self.location_trio_policy not in TRIO_POLICIES:
            raise ValueError(
                f"PATHAI_LOC_TRIO_POLICY 必须是 {'/'.join(TRIO_POLICIES)} 之一"
            )

    @classmethod
    def from_env(cls, environ: dict[str, str] | None = None) -> "Settings":
        env = environ if environ is not None else dict(os.environ)
        map_data_dir = env.get("PATHAI_MAP_DATA_DIR")
        hazard_data_dir = env.get("PATHAI_HAZARD_DATA_DIR")
        margin = env.get("PATHAI_FINGERPRINT_MIN_MARGIN_DB", str(DEFAULT_FINGERPRINT_MIN_MARGIN_DB))
        try:
            fingerprint_min_margin_db = float(margin)
        except ValueError as exc:
            raise ValueError("PATHAI_FINGERPRINT_MIN_MARGIN_DB 必须是有限的非负数") from exc
        return cls(
            env=env.get("PATHAI_ENV", LOCAL_ENV),
            database_url=env.get("PATHAI_DATABASE_URL", ""),
            wechat_appid=env.get("PATHAI_WECHAT_APPID", ""),
            wechat_secret=env.get("PATHAI_WECHAT_SECRET", ""),
            openid_salt=env.get("PATHAI_OPENID_SALT", ""),
            xfyun_appid=env.get("PATHAI_XFYUN_APPID", ""),
            xfyun_iat_api_key=env.get("PATHAI_XFYUN_IAT_API_KEY", ""),
            xfyun_iat_api_secret=env.get("PATHAI_XFYUN_IAT_API_SECRET", ""),
            xfyun_tts_api_key=env.get("PATHAI_XFYUN_TTS_API_KEY", ""),
            xfyun_tts_api_secret=env.get("PATHAI_XFYUN_TTS_API_SECRET", ""),
            xfyun_tts_url=env.get("PATHAI_XFYUN_TTS_URL", ""),
            llm_base_url=env.get("PATHAI_LLM_BASE_URL", ""),
            llm_api_key=env.get("PATHAI_LLM_API_KEY", ""),
            llm_model=env.get("PATHAI_LLM_MODEL", ""),
            llm_timeout_s=float(env.get("PATHAI_LLM_TIMEOUT_S", "15")),
            llm_structured_mode=env.get("PATHAI_LLM_STRUCTURED_MODE", "json_object"),
            llm_trace=env.get("PATHAI_LLM_TRACE", "").lower() in ("1", "true", "yes"),
            token_ttl_seconds=int(env.get("PATHAI_TOKEN_TTL", "7200")),
            max_body_bytes=int(env.get("PATHAI_MAX_BODY_BYTES", str(10 * 1024 * 1024))),
            wechat_fake=env.get("PATHAI_WECHAT_FAKE", "").lower() in ("1", "true", "yes"),
            map_data_dir=Path(map_data_dir) if map_data_dir else cls._default_map_data_dir(),
            hazard_data_dir=(
                Path(hazard_data_dir) if hazard_data_dir else cls._default_hazard_data_dir()
            ),
            public_base_url=env.get("PATHAI_PUBLIC_BASE_URL", "https://localhost"),
            local_discovery_port=int(env.get("PATHAI_LOCAL_DISCOVERY_PORT", "39001" if env.get("PATHAI_ENV", LOCAL_ENV) == LOCAL_ENV else "0")),
            local_business_port=int(env.get("PATHAI_LOCAL_BUSINESS_PORT", "8000" if env.get("PATHAI_ENV", LOCAL_ENV) == LOCAL_ENV else "0")),
            local_pairing_admin_token=env.get("PATHAI_LOCAL_PAIRING_ADMIN_TOKEN", ""),
            location_rssi_at_1m=float(env.get("PATHAI_LOCATION_RSSI_AT_1M", "-71")),
            location_path_loss_n=float(env.get("PATHAI_LOCATION_PATH_LOSS_N", "2.0")),
            location_residual_reliable_m=float(
                env.get("PATHAI_LOCATION_RESIDUAL_RELIABLE_M", "1.5")
            ),
            location_residual_degraded_m=float(
                env.get("PATHAI_LOCATION_RESIDUAL_DEGRADED_M", "6.0")
            ),
            location_params_version=env.get("PATHAI_LOCATION_PARAMS_VERSION", "unset"),
            location_advanced_enabled=_flag(env, "PATHAI_LOC_ADVANCED_ENABLED"),
            location_p01_knn_enabled=_flag(env, "PATHAI_LOC_P01_KNN_ENABLED"),
            location_p02_temporal_enabled=_flag(env, "PATHAI_LOC_P02_TEMPORAL_ENABLED"),
            location_p03_calib_enabled=_flag(env, "PATHAI_LOC_P03_CALIB_ENABLED"),
            location_p1_wall_enabled=_flag(env, "PATHAI_LOC_P1_WALL_ENABLED"),
            location_p1_fixed_z_enabled=_flag(env, "PATHAI_LOC_P1_FIXED_Z_ENABLED"),
            location_fp_directional_enabled=_flag(env, "PATHAI_LOC_FP_DIRECTIONAL_ENABLED"),
            location_trio_policy=env.get("PATHAI_LOC_TRIO_POLICY", "inside").strip().lower(),
            location_per_beacon_calib_enabled=_flag(env, "PATHAI_LOC_PER_BEACON_CALIB_ENABLED"),
            fingerprint_min_margin_db=fingerprint_min_margin_db,
            nav_arrival_radius_m=float(env.get("PATHAI_NAV_ARRIVAL_RADIUS_M", "2.0")),
            nav_turn_prompt_distance_m=float(
                env.get("PATHAI_NAV_TURN_PROMPT_DISTANCE_M", "3.0")
            ),
            calibration_data_dir=Path(
                env.get(
                    "PATHAI_CALIBRATION_DATA_DIR",
                    str(cls._default_calibration_data_dir()),
                )
            ),
            calibration_grid_baseline_dir=Path(
                env.get(
                    "PATHAI_GRID_BASELINE_DIR",
                    str(cls._default_grid_baseline_dir()),
                )
            ),
            calibration_params_ttl_s=float(
                env.get("PATHAI_CALIBRATION_PARAMS_TTL_S", "2.0")
            ),
        )

    @staticmethod
    def _default_map_data_dir() -> Path:
        return Path(__file__).resolve().parent.parent / "maps_data"

    @staticmethod
    def _default_hazard_data_dir() -> Path:
        return Path(__file__).resolve().parent.parent / "hazards_data"

    @staticmethod
    def _default_calibration_data_dir() -> Path:
        return Path(__file__).resolve().parent.parent / ".local" / "calibration"

    @staticmethod
    def _default_grid_baseline_dir() -> Path:
        return Path(__file__).resolve().parent.parent.parent / "result"

    @property
    def resolved_database_url(self) -> str:
        """按环境规则解析数据库连接串；Demo 缺显式配置时启动失败。"""
        return resolve_database_url(env=self.env, explicit_url=self.database_url)

    @property
    def llm_configured(self) -> bool:
        """LLM 三要素齐备才启用；缺一即降级为规则解析（不阻启动）。"""
        return bool(self.llm_base_url and self.llm_api_key and self.llm_model)


def _flag(env: dict[str, str], name: str) -> bool:
    """布尔开关解析：仅 1/true/yes 视为开启，缺省与其余值均为关闭。"""
    return env.get(name, "").strip().lower() in ("1", "true", "yes")


def resolve_database_url(env: str, explicit_url: str) -> str:
    if explicit_url:
        _validate_scheme(explicit_url, env)
        return explicit_url
    if env == DEMO_ENV:
        raise RuntimeError(
            "PATHAI_ENV=demo 需要显式配置 PATHAI_DATABASE_URL（托管 PostgreSQL），"
            "禁止静默回退 SQLite"
        )
    _LOCAL_DB_FILE.parent.mkdir(parents=True, exist_ok=True)
    return f"sqlite:///{_LOCAL_DB_FILE.as_posix()}"


def _validate_scheme(url: str, env: str) -> None:
    scheme = url.split(":", 1)[0].lower()
    if scheme in _SQLITE_SCHEMES:
        return  # 本地/测试显式使用 SQLite 是允许的
    if scheme.startswith(_POSTGRES_SCHEMES):
        return
    raise RuntimeError(f"不支持的数据库 URL scheme：{scheme}（env={env}）")
