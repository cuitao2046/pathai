/**
 * 导出构造：schema 与独立工具严格一致（PC 侧工具链零改动）。
 * - 静态标定 = positioning_calibration_static schemaVersion 1.0（cstore.js 契约）
 * - 网格指纹 = ble_fingerprint_collection schemaVersion 1.3.0（fpstore.js 契约；含 deletions/mode，
 *   1.3.0 起信标观测带可选 n=窗口样本条数）
 * 新增可选字段（estimateAtStart/estimateAtEnd 等）仅为超集，PC 侧忽略未知字段。
 * 静态导出额外带 deployable: true，满足服务端 /calibration/samples 的样本契约。
 * 纯逻辑、不依赖 wx。
 */
import type {
  CalibrationPointRec,
  EstimateSnapshot,
  FpDeletion,
  FpRecord,
  StaticSessionRec,
} from './types';
import type { FpRecordsStore, StaticPointsStore } from './points-store';
import type { LogdistBeacon, LogdistSession, LogdistStore } from './logdist-store';

export interface CollectionExportMeta {
  venueId: string;
  venueName: string;
  operator: string;
  device: string | null;
  appVersion: string;
  mapVersion: string;
  /** 台账摘要（地图包未携带时为 null）。 */
  ledgerSha256: string | null;
}

interface StaticExportSession {
  orientation?: StaticSessionRec['orientation'];
  sessionIndex: number;
  startedAt: string;
  durationS: number;
  trafficWindow: boolean;
  observations: StaticSessionRec['observations'];
  estimateAtStart?: EstimateSnapshot;
  estimateAtEnd?: EstimateSnapshot;
}

interface StaticExportPoint {
  pointId: string;
  floor: number;
  truth: [number, number];
  scene: string;
  envNote: string;
  markType: string;
  sessions: StaticExportSession[];
  /** 超集字段：标识点位来源（预置/补标），PC 侧忽略。 */
  custom?: boolean;
}

export interface StaticExportData {
  schemaVersion: '1.0';
  type: 'positioning_calibration_static';
  /** 与服务端样本契约一致：静态标定产物可用于部署，T6 测试样本仅供评估。 */
  deployable: boolean;
  venueId: string;
  operator: string;
  device: string | null;
  appVersion: string;
  beaconLedgerSha256: string | null;
  mapVersion: string;
  windowMs: number;
  exportedAt: string;
  points: StaticExportPoint[];
}

export function buildStaticExport(
  store: StaticPointsStore,
  meta: CollectionExportMeta,
  staticTest = false,
): { data: StaticExportData; warnings: string[] } {
  const warnings: string[] = [];
  const points = store.listPoints();
  if (points.length === 0) {
    warnings.push('还没有标定点');
  }
  const sessionsByPoint = new Map<string, StaticSessionRec[]>();
  for (const s of store.allSessions()) {
    const list = sessionsByPoint.get(s.pointId);
    if (list) {
      list.push(s);
    } else {
      sessionsByPoint.set(s.pointId, [s]);
    }
  }
  const outPoints: StaticExportPoint[] = points.map((p: CalibrationPointRec) => {
    const list = (sessionsByPoint.get(p.pointId) ?? []).sort(
      (a, b) => a.sessionIndex - b.sessionIndex,
    );
    if (list.length === 0) {
      warnings.push(`${p.pointId} 还没有采样会话`);
    } else if (list.length < 3) {
      warnings.push(`${p.pointId} 仅 ${list.length} 次，建议每点 3–5 次`);
    }
    return {
      pointId: p.pointId,
      floor: Number(p.floorId),
      truth: p.truth,
      scene: p.scene,
      envNote: p.label !== p.scene ? p.label : '',
      markType: 'map_tap',
      sessions: list.map((s) => ({
        sessionIndex: s.sessionIndex,
        ...(s.orientation ? { orientation: s.orientation } : {}),
        startedAt: s.startedAt,
        durationS: s.durationS,
        trafficWindow: s.trafficWindow,
        observations: s.observations,
        ...(s.estimateAtStart ? { estimateAtStart: s.estimateAtStart } : {}),
        ...(s.estimateAtEnd ? { estimateAtEnd: s.estimateAtEnd } : {}),
      })),
      ...(p.custom ? { custom: true } : {}),
    };
  });
  return {
    data: {
      schemaVersion: '1.0',
      type: 'positioning_calibration_static',
      deployable: !staticTest,
      venueId: meta.venueId,
      operator: meta.operator,
      device: meta.device,
      appVersion: meta.appVersion,
      beaconLedgerSha256: meta.ledgerSha256,
      mapVersion: meta.mapVersion,
      windowMs: 2000,
      exportedAt: new Date().toISOString(),
      points: outPoints,
    },
    warnings,
  };
}

export interface LogdistExportMeta {
  operator: string;
  device: string | null;
  appVersion: string;
  /** 地图包版本未加载时为 null（导出仍可用）。 */
  mapVersion: string | null;
}

interface LogdistExportStop {
  stopId: string;
  horizontalDistanceM: number;
  slantDistanceM: number;
  sessions: LogdistSession[];
}

export interface LogdistExportSummary {
  stopCount: number;
  sessionCount: number;
  observationCount: number;
}

/** 单枚信标的分组：一次导出的数据按采集时的 beaconId 归组。 */
export interface LogdistExportBeaconGroup {
  beacon: {
    beaconId: string;
    /** 仅当前选中信标带 uuid/major/minor（store 只保留最后一次选择）。 */
    uuid: string | null;
    major: number | null;
    minor: number | null;
  };
  installHeightM: number;
  stops: LogdistExportStop[];
  summary: LogdistExportSummary;
}

export interface LogdistExportData {
  schemaVersion: '1.0';
  type: 'positioning_calibration_logdist';
  /** 阶段一专用：永远不可部署。 */
  deployable: false;
  exportedAt: string;
  appVersion: string;
  operator: string;
  device: string | null;
  mapVersion: string | null;
  /** 旧字段：仅在只采到一枚信标且带完整三元组时填充，其余为 null。 */
  beacon: LogdistBeacon | null;
  installHeightM: number;
  phoneHeightM: number;
  model: { form: 'log_distance'; expression: string };
  /** 旧字段：与 beacon 同时填充；多点导出时为 []，以 beacons 为准。 */
  stops: LogdistExportStop[];
  /** 多点采集：按信标分组的档位会话（拟合工具优先读这里）。 */
  beacons: LogdistExportBeaconGroup[];
  summary: LogdistExportSummary;
}

/**
 * 对数等距导出：与静态标定完全独立 schema，deployable 恒为 false。
 * 斜距直接取会话观测里的 truthDistanceM（采集时按档位与安装高度快照计算）。
 * 一次导出包含全部已采信标：按会话的 beaconId 归组到 beacons[]，
 * 拟合工具据此做全局 A/n + 每信标分组对比；只采到一枚信标时同时填充
 * 旧字段 beacon/stops，保持单信标文件的向后兼容。
 */
export function buildLogdistExport(
  store: LogdistStore,
  meta: LogdistExportMeta,
): { data: LogdistExportData; warnings: string[] } {
  const warnings: string[] = [];
  const total = store.stats();
  if (total.sessionCount === 0) {
    warnings.push('还没有任何档位会话');
  }

  const selected = store.beacon;
  const views = store.views();
  const grouped = new Map<string, LogdistExportStop[]>();
  for (const rec of store.allStops()) {
    const view = views.find((v) => v.horizontalDistanceM === rec.horizontalDistanceM);
    const slantDistanceM = view?.slantDistanceM ?? 0;
    const byBeacon = new Map<string, LogdistSession[]>();
    for (const session of rec.sessions) {
      const beaconId = session.beaconId || selected?.beaconId || '';
      const list = byBeacon.get(beaconId) ?? [];
      list.push(session);
      byBeacon.set(beaconId, list);
    }
    for (const [beaconId, sessions] of byBeacon) {
      const stops = grouped.get(beaconId) ?? [];
      stops.push({
        stopId: rec.stopId,
        horizontalDistanceM: rec.horizontalDistanceM,
        slantDistanceM,
        sessions,
      });
      grouped.set(beaconId, stops);
    }
  }

  const beacons: LogdistExportBeaconGroup[] = [...grouped.entries()]
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([beaconId, stops]) => {
      const ordered = [...stops].sort((a, b) => a.horizontalDistanceM - b.horizontalDistanceM);
      return {
        beacon: {
          beaconId,
          uuid: selected?.beaconId === beaconId ? selected.uuid : null,
          major: selected?.beaconId === beaconId ? selected.major : null,
          minor: selected?.beaconId === beaconId ? selected.minor : null,
        },
        installHeightM: store.installHeightM,
        stops: ordered,
        summary: summarizeStops(ordered),
      };
    });

  const summary = beacons.reduce<LogdistExportSummary>(
    (acc, group) => ({
      stopCount: acc.stopCount + group.summary.stopCount,
      sessionCount: acc.sessionCount + group.summary.sessionCount,
      observationCount: acc.observationCount + group.summary.observationCount,
    }),
    { stopCount: 0, sessionCount: 0, observationCount: 0 },
  );

  for (const group of beacons) {
    const id = group.beacon.beaconId;
    if (group.summary.stopCount < 3) {
      warnings.push(`信标 ${id} 已采档位 ${group.summary.stopCount} 个，少于 3 个，A/n 拟合不稳定`);
    }
    if (group.summary.sessionCount < group.summary.stopCount * 3) {
      warnings.push(`信标 ${id} 部分档位会话少于 3 次，建议每档 3 次以上`);
    }
  }

  // 向后兼容：只有一枚信标且带完整三元组时才填旧字段。
  const single =
    beacons.length === 1 && beacons[0].beacon.uuid !== null
      ? beacons[0]
      : null;

  return {
    data: {
      schemaVersion: '1.0',
      type: 'positioning_calibration_logdist',
      deployable: false,
      exportedAt: new Date().toISOString(),
      appVersion: meta.appVersion,
      operator: meta.operator,
      device: meta.device,
      mapVersion: meta.mapVersion,
      beacon:
        single === null
          ? null
          : {
              beaconId: single.beacon.beaconId,
              uuid: single.beacon.uuid as string,
              major: single.beacon.major as number,
              minor: single.beacon.minor as number,
            },
      installHeightM: store.installHeightM,
      phoneHeightM: store.phoneHeightM,
      model: {
        form: 'log_distance',
        expression: 'RSSI = A - 10 * n * log10(d)',
      },
      stops: single === null ? [] : single.stops,
      beacons,
      summary,
    },
    warnings,
  };
}

function summarizeStops(stops: LogdistExportStop[]): LogdistExportSummary {
  return stops.reduce<LogdistExportSummary>(
    (acc, stop) => ({
      stopCount: acc.stopCount + 1,
      sessionCount: acc.sessionCount + stop.sessions.length,
      observationCount:
        acc.observationCount +
        stop.sessions.reduce((n, session) => n + session.observations.length, 0),
    }),
    { stopCount: 0, sessionCount: 0, observationCount: 0 },
  );
}

export interface FpExportData {
  schemaVersion: '1.3.0';
  type: 'ble_fingerprint_collection';
  venueId: string;
  venueName: string;
  dataset: string;
  exportedAt: string;
  appVersion: string;
  operator: string;
  device: string | null;
  beaconConfig: { uuid: string; majors: number[] };
  exportScope: 'all';
  zones: unknown[];
  recordCount: number;
  fpCount: number;
  records: FpRecord[];
  /** 显式删除墓碑：仅本地真实删除的记录，服务端据此生成新版本。 */
  deletions: FpDeletion[];
  /** 入库模式：merge（默认，只增改）/ replaceFloor（显式整层重采）。 */
  mode: 'merge' | 'replaceFloor';
  /** replaceFloor 的作用楼层（mode=merge 时缺省）。 */
  replaceFloors?: string[];
}

export function buildFpExport(
  store: FpRecordsStore,
  meta: CollectionExportMeta,
  opts: {
    dataset?: string;
    beaconUuid: string;
    majors?: number[];
    /** 待提交的删除墓碑（默认无）。 */
    deletions?: FpDeletion[];
    /** 缺省 merge：普通入库永远不推断删除。 */
    mode?: 'merge' | 'replaceFloor';
    replaceFloors?: string[];
  },
): { data: FpExportData; warnings: string[] } {
  const records = store.allRecords();
  const warnings: string[] = [];
  if (records.length === 0) {
    warnings.push('还没有指纹记录');
  }
  const fpSet = new Set(records.map((r) => r.fpId));
  const mode = opts.mode ?? 'merge';
  // 服务端契约：replaceFloor 是整层作用域，已含删除语义，不接受同时提交 deletions
  // （fingerprint_library._parse_content → INVALID_MODE_COMBINATION）。
  // 墓碑仍留在本地，下次 merge 入库时再提交，不做静默丢弃。
  const deletions = mode === 'replaceFloor' ? [] : (opts.deletions ?? []);
  return {
    data: {
      schemaVersion: '1.3.0',
      type: 'ble_fingerprint_collection',
      venueId: meta.venueId,
      venueName: meta.venueName,
      dataset: opts.dataset ?? 'routes',
      exportedAt: new Date().toISOString(),
      appVersion: meta.appVersion,
      operator: meta.operator,
      device: meta.device,
      beaconConfig: { uuid: opts.beaconUuid, majors: opts.majors ?? [1, 2] },
      exportScope: 'all',
      zones: [],
      recordCount: records.length,
      fpCount: fpSet.size,
      records,
      deletions,
      mode,
      ...(mode === 'replaceFloor' ? { replaceFloors: opts.replaceFloors ?? [] } : {}),
    },
    warnings,
  };
}
