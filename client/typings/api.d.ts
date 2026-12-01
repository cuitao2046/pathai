/**
 * 后端契约 TS 镜像 —— 逐字段对齐 backend/pathai_backend/schemas/*.py。
 *
 * 修改后端 schema 时必须同步本文件。约定：
 * - 后端 `X | None` 且响应中可能显式为 null 的字段 → `X | null`（可选性按响应实测标注）；
 * - datetime → ISO8601 字符串（IsoDateTime）；
 * - 客户端按稳定错误码分支，不依赖 message（docs/24 §7.2）。
 */

/** ISO8601 时间字符串（后端 pydantic datetime 序列化产物）。 */
export type IsoDateTime = string;

// ---------------------------------------------------------------------------
// 枚举（schemas/common.py）
// ---------------------------------------------------------------------------

export type IntentType =
  | 'start_navigation'
  | 'query_location'
  | 'search_facility'
  | 'cancel'
  | 'end_navigation'
  | 'repeat_instruction'
  | 'unknown';

export type LocationQuality = 'reliable' | 'degraded' | 'unreliable' | 'lost';

/** 可用于驱动转向/到达判断的质量集合；unreliable/lost 必须进入恢复流程。 */
export type TrustedQuality = 'reliable' | 'degraded';

export type SessionStatus = 'active' | 'recovering' | 'arrived' | 'ended';

export type InstructionAction =
  | 'continue'
  | 'turn_left'
  | 'turn_right'
  | 'enter_elevator'
  | 'exit_elevator'
  | 'arrive'
  | 'stop'
  | 'relocalize';

export type InstructionPriority = 'normal' | 'turn' | 'safety';

export type NavEvent = 'instruction' | 'relocalizing' | 'reroute' | 'arrived';

export type EndReason = 'user_cancelled' | 'user_finished' | 'arrived' | 'system_error';

export type RouteFallbackType = 'none' | 'best_door' | 'all_doors' | 'wall_fallback';

export type UserMode = 'blind' | 'normal' | 'wheelchair';

// ---------------------------------------------------------------------------
// 错误信封（backend/pathai_backend/errors.py + docs/24 §7.2）
// ---------------------------------------------------------------------------

export interface ApiErrorBody {
  code: ApiErrorCode;
  message: string;
  retryable: boolean;
  details: Record<string, unknown>;
}

export interface ApiErrorEnvelope {
  error: ApiErrorBody;
  requestId: string;
}

/**
 * 服务端稳定错误码全集（backend/pathai_backend 各 ApiError 抛点，2026-10 盘点）；
 * 另含客户端合成码（NETWORK_ERROR/REQUEST_TIMEOUT，本地生成不发往服务端）。
 */
export type ApiErrorCode =
  // 通用
  | 'INVALID_REQUEST'
  | 'NOT_FOUND'
  | 'METHOD_NOT_ALLOWED'
  | 'PAYLOAD_TOO_LARGE'
  | 'HTTP_ERROR'
  | 'INTERNAL_ERROR'
  | 'FORBIDDEN'
  // 认证（API-01）
  | 'AUTH_CODE_INVALID'
  | 'AUTH_PROVIDER_UNAVAILABLE'
  | 'UNAUTHENTICATED'
  | 'TOKEN_EXPIRED'
  // 地图（API-02/03）
  | 'SITE_NOT_FOUND'
  | 'MAP_NOT_PUBLISHED'
  | 'MAP_VERSION_CONFLICT'
  // 意图（API-04）
  | 'PLACE_NOT_FOUND'
  // 定位（API-05）
  | 'STALE_LOCATION_BATCH'
  // 路线（API-06）
  | 'ROUTE_NOT_FOUND'
  | 'ACCESSIBLE_ROUTE_NOT_FOUND'
  | 'LOCATION_UNRELIABLE'
  // 会话（API-06..09）
  | 'SESSION_NOT_FOUND'
  | 'SESSION_NOT_ACTIVE'
  | 'STALE_NAV_UPDATE'
  | 'IDEMPOTENCY_CONFLICT'
  // 客户端合成（本地生成，不发往服务端）
  | 'NETWORK_ERROR'
  | 'REQUEST_TIMEOUT'
  | 'MAP_UNAVAILABLE'
  | 'ENDPOINT_UNRESOLVED'
  // 指纹库（版本保留 / 删除语义）
  | 'VERSION_NOT_FOUND'
  | 'VERSION_EXPIRED'
  | 'TOMBSTONE_MISMATCH'
  | 'DELETION_CONFLICT'
  | 'NO_ACTIVE_LIBRARY'
  | 'INVALID_MODE_COMBINATION';

// ---------------------------------------------------------------------------
// 公共模型（schemas/common.py）
// ---------------------------------------------------------------------------

/** 局部米制坐标；floorId 在楼层不可靠时可为 null（docs/24 API-05 规则）。 */
export interface GeoPosition {
  x: number;
  y: number;
  floorId?: string | null;
}

/** 地标引用：只允许来自地图已发布地点，不得来自现场识别或模型生成。 */
export interface LandmarkRef {
  placeId: string;
  name: string;
  relativeDirection?: 'left' | 'right' | 'ahead' | 'behind' | null;
  distanceM?: number | null;
}

/** 指令触发条件：distance 按剩余距离、decision_point 按拓扑节点、immediate 立即。 */
export interface Trigger {
  type: 'distance' | 'decision_point' | 'immediate';
  valueM?: number | null;
  nodeId?: string | null;
}

/**
 * 结构化导航指令。instructionSequence 在会话内单调递增（去重/重播判定）；
 * expiresAt 当前恒为 null（视为不过期），但客户端保留判定逻辑。
 */
export interface NavigationInstruction {
  instructionId: string;
  instructionSequence: number;
  action: InstructionAction;
  text: string;
  distanceM?: number | null;
  landmark?: LandmarkRef | null;
  priority: InstructionPriority;
  trigger: Trigger;
  expiresAt?: IsoDateTime | null;
}

/** 意图候选/会话目的地共用的最小地点引用。 */
export interface PlaceCandidate {
  placeId: string;
  name: string;
  floorId: string;
}

// ---------------------------------------------------------------------------
// API-01 微信登录（私网阶段小程序不调用；保留契约供公网阶段恢复鉴权）
// ---------------------------------------------------------------------------

export interface WechatLoginRequest {
  code: string;
}

export interface AuthResponse {
  accessToken: string;
  tokenType: 'Bearer';
  expiresIn: number;
  /** 匿名主体 ID：anon_<hex16>。 */
  userId: string;
}

// ---------------------------------------------------------------------------
// API-02 地图版本摘要 / API-03 地点查询（schemas/map.py）
// ---------------------------------------------------------------------------

export interface CoordinateSystem {
  unit: 'm';
  originDescription: string;
  headingReference: string;
}

export interface FloorSummary {
  floorId: string;
  displayName: string;
  level: number;
}

export interface MapVersionResponse {
  siteId: string;
  mapVersion: string;
  publishedAt: IsoDateTime;
  coordinateSystem: CoordinateSystem;
  floors: FloorSummary[];
  /** 契约要求 HTTPS；本地联调由客户端重写为 API 同源（sha256 校验不关闭）。 */
  dataUrl: string;
  /** 64 位小写 hex。 */
  dataSha256: string;
}

/** API-03 地点条目：只返回已发布且可导航的地点。 */
export interface Place {
  placeId: string;
  name: string;
  spokenName: string;
  aliases: string[];
  type: string;
  floorId: string;
  nodeId: string;
  accessible: boolean;
}

export interface PlacesResponse {
  mapVersion: string;
  items: Place[];
  nextCursor?: string | null;
}

// ---------------------------------------------------------------------------
// 地图包（dataUrl 下载内容，backend/map_package/schema.py 客户端消费子集）
// ---------------------------------------------------------------------------

/** 地图包信标条目：uuid/major/minor 同现同缺（C1 契约）。 */
export interface MapBeaconEntry {
  beaconId: string;
  floorId: string;
  x: number;
  y: number;
  /** 设备广播功率档位（dBm，当前 -12）；仅描述配置，**不参与测距**。 */
  txPower?: number | null;
  installHeightM?: number | null;
  uuid?: string | null;
  major?: number | null;
  minor?: number | null;
  /** 地图包内的位置描述（对数等距页信标列表展示）。 */
  locationDesc?: string | null;
  /** 安装方式（door_frame/wall 等，仅展示）。 */
  mountType?: string | null;
  /** 语义标签（如 trilateration_route_base，仅展示）。 */
  semanticTag?: string | null;
  /**
   * 服务端离线预计算的安装墙/参考墙（随地图包下发，算法见
   * backend/scripts/beacon_deployment.py）。旧包无此字段或计算失败时为 null，
   * 客户端回退本地实时计算。
   */
  deployment?: MapBeaconDeployment | null;
}

/** 部署点位参考墙预计算结果（字段与 client/core/collection/beacon-deployment.ts 一致）。 */
export interface MapBeaconDeployment {
  installationWallId: string | null;
  installationDistanceM: number | null;
  references: Array<{
    wallId: string;
    side: 'left' | 'right';
    /** 信标点到参考墙的垂直距离（米）。 */
    distanceM: number;
    /** 参考墙上的测距点（垂足）。 */
    hit: { x: number; y: number };
  }>;
  /** 预计算口径版本。 */
  algorithmVersion?: string;
}

/** 地图包地点目录（字段与 API-03 Place 一致）。 */
export interface MapPlaceEntry {
  placeId: string;
  name: string;
  spokenName: string;
  aliases: string[];
  type: string;
  floorId: string;
  nodeId: string;
  accessible: boolean;
}

/** 墙体要素（schema geometry.walls 的 LineString 渲染子集，楼层地图首屏消费）。 */
export interface MapWallFeature {
  id?: string;
  geometry: { type: 'LineString'; coordinates: Array<[number, number]> };
  properties?: { type?: string; thickness?: number | null };
}

/** 房间面要素（schema geometry.rooms 的 Polygon 渲染子集，用于按类型着色）。 */
export interface MapRoomFeature {
  id?: string;
  geometry: { type: 'Polygon'; coordinates: Array<Array<[number, number]>> };
  properties?: {
    type?: string;
    roomType?: string;
    roomSubType?: string | null;
    label?: string;
    roomId?: string;
    floor?: number;
    /** 公共空间标记（走廊/大厅/电梯厅等），地图包 v9+ 提供。 */
    public?: boolean;
    accessible?: boolean;
  };
}

/** 拓扑节点（渲染子集：空间语义标注经 place.nodeId 查节点坐标）。 */
export interface MapNodeRef {
  id: string;
  coordinates: [number, number];
}

/**
 * 楼层数据渲染子集（镜像 schema.py FloorData，楼层地图首屏消费：
 * geometry.rooms 按房间类型填色、geometry.walls 画墙体、
 * topology.nodes 定位地点名称标注；semantic/doors 等其余图层暂不消费）。
 */
export interface MapFloorData {
  displayName: string;
  level: number;
  geometry: { walls: MapWallFeature[]; rooms?: MapRoomFeature[] };
  topology: { nodes: MapNodeRef[] };
}

/** 地图包根结构：客户端消费 siteId/mapVersion/publishedAt/places/beacons/floors。 */
export interface MapPackageRoot {
  siteId: string;
  mapVersion: string;
  publishedAt: IsoDateTime;
  places: MapPlaceEntry[];
  beacons: MapBeaconEntry[];
  floors: Record<string, MapFloorData>;
  fieldSurveyPoints?: import('../data/field-survey-points').SharedFieldSurveyPoint[];
}

// ---------------------------------------------------------------------------
// API-04 意图解析（schemas/intent.py）
// ---------------------------------------------------------------------------

export interface IntentParseRequest {
  siteId: string;
  mapVersion: string;
  text: string;
  sessionId?: string | null;
  locale?: string;
  /** 可选定位；未导航/无新鲜定位时不传（spec REQ-VOICE-12）。 */
  location?: IntentLocationPayload | null;
}

export interface IntentLocationPayload {
  x: number;
  y: number;
  floorId?: string | null;
  confidence: number;
  headingDeg?: number | null;
}

/** 受控动作；未提供时旧客户端按 intent/destination 执行（spec REQ-VOICE-09/12）。 */
export interface IntentAction {
  name: string;
  params: Record<string, unknown>;
  confirmationRequired: boolean;
}

export interface IntentParseResponse {
  intentId: string;
  intent: IntentType;
  confidence: number;
  needsClarification: boolean;
  destination?: PlaceCandidate | null;
  candidates: PlaceCandidate[];
  responseText: string;
  action?: IntentAction | null;
  actionVersion?: number | null;
}

// ---------------------------------------------------------------------------
// API-05 位置估计（schemas/location.py）
// ---------------------------------------------------------------------------

export interface BeaconObservation {
  beaconId: string;
  /** 接受范围 -100..-20 dBm（工程默认，现场标定后冻结）。 */
  rssi: number;
  observedAt: IsoDateTime;
}

export interface ImuSample {
  timestampMs: number;
  gyroRadS: [number, number, number];
  accelMS2: [number, number, number];
}

export interface ImuPayload {
  samples: ImuSample[];
  headingDeg?: number | null;
}

export interface LocationEstimateRequest {
  experimentConfigId?: string;
  experimentMethod?: 'B' | 'C' | 'advanced';
  siteId: string;
  mapVersion: string;
  /** 按 (subject, site) 全局单调递增，服务端拒收 <。 */
  sequence: number;
  collectedAt: IsoDateTime;
  floorHint?: string | null;
  beacons: BeaconObservation[];
  imu?: ImuPayload | null;
  /** 启用指纹库优先匹配；未开启时请求体与旧版完全一致（字段不发送）。 */
  useFingerprintDb?: boolean;
  bleAlgorithm?: 'legacy' | 'robust_rssi';
  /** 同一次响应内返回周边要素清单（查周边动作）；默认不发送，旧行为不变。 */
  includeSurroundings?: boolean;
}

/** 周边要素（服务端 schemas/location.py SurroundingElement，8m 内按距离升序）。 */
export interface SurroundingElement {
  name: string;
  elementType: string;
  /** 时钟方向：12 正前、3 正右、6 正后、9 正左。 */
  clockDirection: number;
  distanceMeters: number;
  accessibilityNote?: string | null;
}

export interface MatchedArea {
  placeId: string;
  name: string;
}

/** 指纹库命中详情（服务端 schemas/location.py FingerprintMatchInfo）。 */
export interface FingerprintMatchInfo {
  libraryVersion: string;
  fpId: string;
  floorId: string;
  confidence: number;
  rmseDb: number;
  overlap: number;
}

export interface PositionEstimateResponse {
  estimateId: string;
  sequence: number;
  mapVersion: string;
  position?: GeoPosition | null;
  headingDeg?: number | null;
  confidence: number;
  quality: LocationQuality;
  matchedArea?: MatchedArea | null;
  algorithmVersion: string;
  /** 解算参数版本（与 mapVersion/algorithmVersion 一起追溯本次结果）。 */
  paramsVersion: string;
  observedAt: IsoDateTime;
  ignoredBeaconIds: string[];
  /** 本次坐标来源；旧版服务端不返回时按 trilateration 处理。 */
  positionSource?: 'fingerprint' | 'trilateration';
  fingerprint?: FingerprintMatchInfo | null;
  /** 启用指纹库但降级到三点定位的原因（未启用时为空）。 */
  fallbackReason?: string | null;
  /** 周边要素：仅请求 includeSurroundings=true 时返回（可能为空数组）。 */
  surroundings?: SurroundingElement[] | null;
  /** 本次观测龄（秒，服务端时钟）；仅作提示，采集是否够新由客户端判断。 */
  observationAgeS?: number | null;
  /** 观测龄是否超过提示阈值（15 s）；不影响请求成功。 */
  observationStale?: boolean;
}

// ---------------------------------------------------------------------------
// 指纹库（schemas/fingerprint_db.py）
// ---------------------------------------------------------------------------

/** 入库/版本摘要：每次有效入库产生一个不可变版本。 */
export interface FingerprintLibraryVersionSummary {
  version: string;
  siteId: string;
  recordCount: number;
  fpCount: number;
  insertedCount: number;
  /** 同键内容变化（本批为准）。 */
  updatedCount: number;
  /** 兼容旧字段：数值等于 updatedCount。 */
  conflictCount: number;
  /** 墓碑/整层替换删除的条数。 */
  deletedCount: number;
  /** 从上一版本原样保留的条数。 */
  retainedCount: number;
  /** 上一 active 版本条数（recordCount = previous - deleted + inserted + updated）。 */
  previousCount: number;
  mode: 'merge' | 'replaceFloor';
  replaceFloors: string[];
  operator?: string | null;
  device?: Record<string, unknown> | null;
  appVersion?: string | null;
  mapVersion?: string | null;
  gridVersion?: string | null;
  paramsVersion?: string | null;
  sourceFileName: string;
  createdAt: IsoDateTime;
  active: boolean;
  duplicated: boolean;
  /** 墓碑重放/无变化入库：未产生新版本。 */
  noChanges: boolean;
  /** 明细已被保留策略裁剪（摘要行仍在，不可回滚/查询）。 */
  detailsPruned: boolean;
  prunedAt?: IsoDateTime | null;
}

/** 入库响应额外带本次被裁剪明细的版本号。 */
export interface FingerprintIngestResponse extends FingerprintLibraryVersionSummary {
  prunedVersions?: string[];
}

export interface FingerprintIngestRequest {
  fileName: string;
  /** 导出 JSON 原文（服务端负责 schema/语义校验）。 */
  content: string;
  operator?: string;
}

export interface FingerprintActiveResponse {
  active: FingerprintLibraryVersionSummary | null;
}

/** 保留策略与存储占用（按每版本约 5.2MB 估算）。 */
export interface FingerprintRetentionInfo {
  keepVersions: number;
  versionCount: number;
  detailVersions: number;
  prunedVersions: number;
  estimatedBytesPerVersion: number;
  estimatedDetailBytes: number;
}

export interface FingerprintVersionsResponse {
  active: FingerprintLibraryVersionSummary | null;
  items: FingerprintLibraryVersionSummary[];
  retention: FingerprintRetentionInfo;
}

/** 对账清单条目。 */
export interface FingerprintManifestItem {
  fpId: string;
  collectedAt: string;
  floorId: string;
  contentSha256: string;
}

export interface FingerprintManifestResponse {
  version: string | null;
  siteId: string;
  floor: string | null;
  recordCount: number;
  items: FingerprintManifestItem[];
}

export interface FingerprintRollbackRequest {
  version: string;
  operator?: string;
}

// ---------------------------------------------------------------------------
// API-06..09 导航会话（schemas/nav.py）
// ---------------------------------------------------------------------------

/** 危险层状态；非 ok 表示数据不可用，路线未规避危险区域。 */
export type HazardLayerStatus = 'ok' | 'missing' | 'invalid' | 'version_mismatch' | 'unknown';

/** 与路线相关的危险区域：onRoute=路线命中，avoided=已绕开。 */
export interface RouteHazard {
  hazardId: string;
  level: 'block' | 'avoid' | 'notice';
  type: string;
  reason: string;
  spokenText?: string | null;
  edgeIds: string[];
  onRoute: boolean;
  avoided: boolean;
  penaltyM?: number | null;
}

/** 路线及按决策点组织的指令序列；首条指令即 segments[0]。 */
export interface RouteInfo {
  routeId: string;
  mapVersion: string;
  routeRulesVersion: string;
  distanceM: number;
  /** 后端当前恒为 null。 */
  estimatedDurationSec?: number | null;
  polyline: GeoPosition[];
  segments: NavigationInstruction[];
  fallbackType: RouteFallbackType;
  safeForBlind: boolean;
  riskNotices: string[];
  hazards?: RouteHazard[];
  hazardLayerStatus?: HazardLayerStatus;
  hazardLayerVersion?: string | null;
  hazardLayerNotice?: string | null;
}

export interface OriginPosition {
  x: number;
  y: number;
  floorId?: string | null;
  confidence: number;
  observedAt: IsoDateTime;
}

/** API-06 请求：仅在用户确认目的地后调用，须带 Idempotency-Key 请求头。 */
export interface CreateSessionRequest {
  siteId: string;
  mapVersion: string;
  origin: OriginPosition;
  destinationId: string;
  /** 缺省按最安全的 blind 模式（跨层强制电梯）。 */
  userMode?: UserMode;
  locale?: string;
  experiment?: { configId: string; runId: string; planId: string; method: 'B' | 'C' | 'advanced' };
}

export interface CreateSessionResponse {
  sessionId: string;
  status: SessionStatus;
  mapVersion: string;
  /** 会话创建时固化的定位参数版本。 */
  paramsVersion: string;
  destination: PlaceCandidate;
  route: RouteInfo;
  /** 兼容字段：概要已前移到 API-10 预览阶段，建会话恒为 null。 */
  overviewText?: string | null;
  createdAt: IsoDateTime;
  /** 起点观测龄（秒，服务端时钟）；仅作提示，不阻断建会话。 */
  originObservationAgeS?: number | null;
  /** 起点是否超过提示阈值（15 s）；客户端可提示重新定位，会话仍有效。 */
  originObservationStale?: boolean;
}

/** API-10 路线预览请求：只读规划，不创建会话（body 与 API-06 同构）。 */
export interface PreviewRouteRequest {
  siteId: string;
  mapVersion: string;
  origin: OriginPosition;
  destinationId: string;
  userMode?: UserMode;
  locale?: string;
}

export interface PreviewRouteResponse {
  mapVersion: string;
  destination: PlaceCandidate;
  route: RouteInfo;
  /** 大模型生成的概要；失败/超时为 null（客户端用模板兜底，概要必播）。 */
  overviewText?: string | null;
  /** 起点观测龄（秒，服务端时钟）；仅作提示，不阻断预览。 */
  originObservationAgeS?: number | null;
  /** 起点是否超过提示阈值（15 s）；起点新鲜度仍由客户端判断。 */
  originObservationStale?: boolean;
}

/** 导航更新中的位置；不可信质量允许缺坐标，可信质量必须携带。 */
export interface LocationUpdate {
  x?: number | null;
  y?: number | null;
  floorId?: string | null;
  confidence: number;
  quality: LocationQuality;
  observedAt: IsoDateTime;
}

/** API-07 请求：每次提交一个已完成位置估计，sequence 按会话单调递增。 */
export interface NavUpdateRequest {
  sequence: number;
  location: LocationUpdate;
}

/** API-07 响应：instruction 可为 null，客户端必须处理。 */
export interface NavUpdateResponse {
  sessionId: string;
  status: SessionStatus;
  event: NavEvent;
  instruction: NavigationInstruction | null;
  routeChanged: boolean;
  processedSequence: number;
  route?: RouteInfo | null;
}

/** API-08 currentInstruction 的只读摘要。 */
export interface CurrentInstructionSummary {
  instructionId: string;
  text: string;
  action: InstructionAction;
}

export interface SessionQueryResponse {
  sessionId: string;
  status: SessionStatus;
  siteId: string;
  mapVersion: string;
  paramsVersion: string;
  destination: PlaceCandidate;
  currentInstruction?: CurrentInstructionSummary | null;
  lastProcessedSequence?: number | null;
  updatedAt: IsoDateTime;
  endedAt?: IsoDateTime | null;
  endReason?: EndReason | null;
}

/** API-09 请求；reason=arrived 仅保留枚举兼容，到达判定权在服务端（客户端从不发送）。 */
export interface EndSessionRequest {
  reason: EndReason;
}

export interface EndSessionResponse {
  sessionId: string;
  status: 'ended';
  reason: EndReason;
  endedAt: IsoDateTime;
}
