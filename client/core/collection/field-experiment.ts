export const FIELD_ORIENTATIONS = ['N', 'E', 'S', 'W'] as const;
export type FieldOrientation = typeof FIELD_ORIENTATIONS[number];
export type FieldTask = 'CAL' | 'FP' | 'ST' | 'NV' | 'UT';
export type FieldMethod = 'B' | 'C' | 'advanced';
/** T4 每朝向基准窗口：到点仍未达标则延长到 FINGERPRINT_MAX_SECONDS。 */
export const FINGERPRINT_BASE_SECONDS = 25;
/** T4 上限：延长窗口到点仍不达标即标「疑似异常」。 */
export const FINGERPRINT_MAX_SECONDS = 30;
/** 达标即停最早校验点：≥12 秒（≥6 个 2 秒扫描窗口）起逐 tick 校验，达标立即结束该朝向段。 */
export const FINGERPRINT_EARLY_STOP_SECONDS = 12;

export interface SurveyPoint {
  pointId: string;
  floorId: string;
  x: number;
  y: number;
  measuredOn: string;
  anchorA: string;
  anchorB: string;
  distanceA: number;
  distanceB: number;
  checkA: number;
  checkB: number;
  note: string;
  surveyVersion?: string;
  candidateX?: number;
  candidateY?: number;
}

export interface FieldPlan {
  planId: string;
  mapVersion: string;
  day: string;
  task: FieldTask;
  batch: string;
  points: SurveyPoint[];
}

export interface FrozenFieldConfig {
  configId: string;
  mapVersion: string;
  frozenAt: number;
  B: { paramsVersion: string };
  C: { libraryVersion: string; fallback: 'B' };
}

export interface NavExperimentSelection {
  configId: string;
  runId: string;
  planId: string;
  method: FieldMethod;
}

export function rotatedFieldMethod(dayIndex: number, completed: number): FieldMethod | undefined {
  if (!Number.isInteger(completed) || completed < 0 || completed >= 9) return undefined;
  const methods = ['B', 'C', 'advanced'] as const;
  return methods[(dayIndex + Math.floor(completed / 3) + completed % 3) % 3];
}

export interface FieldFrame { t: number; beacon: string; rssi: number }
export interface FieldCheckpoint {
  t: number;
  pointId: string;
  undo: boolean;
  /** 打点瞬间的地图系朝向（0-360，罗盘+设置偏移）；不可用时缺省。 */
  headingDeg?: number | null;
}
export interface FieldSegment {
  segmentId: string;
  runId: string;
  task: FieldTask;
  batch: string;
  planId?: string;
  pointId?: string;
  orientation?: FieldOrientation;
  part: number;
  startedAtEpoch: number;
  endedAtEpoch: number;
  mapVersion: string;
  paramsVersion: string;
  deviceId: string;
  status: 'complete' | 'suspect' | 'aborted';
  reason?: string;
  retryOf?: string;
  rssi: FieldFrame[];
  checkpoints: FieldCheckpoint[];
  method?: 'B' | 'C' | 'advanced' | 'RAW';
  configId?: string;
  navigation?: Record<string, unknown>[];
  /** 方向标签来源（spec §7.2）：manual-wall=人工对齐参照墙；历史段缺省视为 compass-legacy。 */
  headingSource?: 'manual-wall' | 'compass-legacy' | 'unknown';
  /** 罗盘静默诊断（圆均值/标准差，仅记录，不参与标签、门禁与开始条件）。 */
  compassHeading?: number | null;
  compassStd?: number | null;
  /** 采集时手机高度（m），与导航持握一致口径下固定 1.2。 */
  deviceHeightM?: number;
}

type RecordKind = 'segments' | 'notes' | 'inspections';
interface OutboxItem { kind: RecordKind; id: string; body: object; owner: string }
export interface SegmentSummary {
  planId?: string;
  task: FieldTask;
  batch: string;
  pointId?: string;
  orientation?: FieldOrientation;
  part: number;
  status: FieldSegment['status'];
  segmentId: string;
  runId: string;
  startedAtEpoch: number;
  mapVersion: string;
}

export function fieldId(): string {
  return Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 12);
}

export function fieldDay(timestamp = Date.now()): string {
  return new Date(timestamp + 8 * 3600_000).toISOString().slice(0, 10);
}

export function fieldSteps(task: FieldTask, trial = false): { part: number; orientation?: FieldOrientation; duration: number }[] {
  if (task === 'CAL') return [{ part: 1, duration: trial ? 10 : 120 }];
  if (task === 'FP' || task === 'ST') {
    const duration = trial ? 10 : task === 'FP' ? FINGERPRINT_BASE_SECONDS : 30;
    return FIELD_ORIENTATIONS.map((orientation, index) => ({ part: index + 1, orientation, duration }));
  }
  return [{ part: 1, duration: 0 }];
}

/**
 * 待采步骤：优先返回尚未完成的方向；整点已完成且允许重采（T4）时返回全部方向，
 * 表示现场决定「重新采集一轮」。服务端建库时同点同朝向取最新一段，故重采可覆盖旧数据。
 */
export function pendingFieldSteps<T extends { part: number }>(
  steps: T[],
  doneParts: Iterable<number>,
  allowRecollect: boolean,
): T[] {
  const done = new Set(doneParts);
  const pending = steps.filter((step) => !done.has(step.part));
  return pending.length === 0 && allowRecollect ? steps : pending;
}

/**
 * T4 朝向段窗口判定。每个 tick（250 ms）对正式 FP 段调用一次：
 * - 基准窗口内（≥12 s 起）：达标（60 条 RSSI + 3 枚有效信标）立即返回当前时刻作为结束点；
 * - 基准窗口（25 s）到点仍未达标：延长到 30 s 继续采；
 * - 30 s 到点仍不达标：返回原因，由调用方标「疑似异常」。
 * 无需任何动作时返回 null（继续采集、不改 deadline）。
 */
export function fingerprintWindow(segment: Pick<FieldSegment, 'startedAtEpoch' | 'rssi'>, deadline: number, now: number):
  { deadline: number; reason: string } | null {
  const countFailure = (end: number): string => {
    const frames = segment.rssi.filter((frame) => frame.t <= end);
    if (frames.length < 60) return 'RSSI 样本不足 60 条';
    const beacons = new Set(frames.filter((frame) => frame.rssi >= -100 && frame.rssi <= -20)
      .map((frame) => frame.beacon));
    return beacons.size < 3 ? '有效信标不足 3 枚' : '';
  };
  const earlyStopAt = segment.startedAtEpoch + FINGERPRINT_EARLY_STOP_SECONDS * 1000;
  const maximum = segment.startedAtEpoch + FINGERPRINT_MAX_SECONDS * 1000;
  if (now < deadline) {
    return now >= earlyStopAt && !countFailure(now) ? { deadline: now, reason: '' } : null;
  }
  const reason = countFailure(deadline);
  if (!reason) return { deadline, reason: '' };
  if (deadline >= maximum) return { deadline: maximum, reason };
  return { deadline: maximum, reason: now >= maximum ? countFailure(maximum) : reason };
}

export function checkpointCount(events: readonly FieldCheckpoint[]): number {
  return events.reduce((count, event) => count + (event.undo ? -1 : 1), 0);
}

const LOCAL_STATE = 'field:experiment:v1';
interface LocalState {
  deviceId: string;
  // Legacy versions stored all upload summaries under one KV key.
  summaries: SegmentSummary[];
}

export class FieldOutbox {
  private readonly fs = wx.getFileSystemManager();
  private readonly directory: string;
  private uploading: Promise<void> | null = null;
  private readonly receipts = new Map<string, SegmentSummary>();

  constructor(private readonly owner: string) {
    this.directory = `${wx.env.USER_DATA_PATH}/experiment-${owner}`;
    try { this.fs.accessSync(this.directory); }
    catch { this.fs.mkdirSync(this.directory, true); }
  }

  private get key(): string { return `${LOCAL_STATE}:${this.owner}`; }

  private state(): LocalState {
    const saved = wx.getStorageSync<LocalState | ''>(this.key);
    if (saved) return saved;
    const path = `${this.directory}/device-id`;
    try { this.fs.accessSync(path); }
    catch { this.writeAtomic(path, fieldId()); }
    return { deviceId: this.fs.readFileSync(path, 'utf8') as string, summaries: [] };
  }

  get deviceId(): string { return this.state().deviceId; }

  progress(): SegmentSummary[] {
    const records = new Map(this.state().summaries.map((record) => [record.segmentId, record]));
    for (const name of this.fs.readdirSync(this.directory)) {
      if (/^sent-segments-[A-Za-z0-9_-]+\.json$/.test(name)) {
        let receipt = this.receipts.get(name);
        if (!receipt) {
          const saved = JSON.parse(this.fs.readFileSync(`${this.directory}/${name}`, 'utf8') as string) as
            SegmentSummary | OutboxItem;
          // A receipt may still contain the full payload if it has not been compacted.
          receipt = 'body' in saved ? summary(saved.body as FieldSegment) : saved;
          if ('body' in saved) this.compactReceipt(name, receipt);
          this.receipts.set(name, receipt);
        }
        records.set(receipt.segmentId, receipt);
      } else if (/^pending-segments-[A-Za-z0-9_-]+\.json$/.test(name)) {
        const pending = summary(this.read(name).body as FieldSegment);
        if (!records.has(pending.segmentId)) records.set(pending.segmentId, pending);
      }
    }
    return [...records.values()];
  }

  private files(): string[] {
    return this.fs.readdirSync(this.directory)
      .filter((name) => /^pending-[a-z]+-[A-Za-z0-9_-]+\.json$/.test(name))
      .sort();
  }

  private read(name: string): OutboxItem {
    return JSON.parse(this.fs.readFileSync(`${this.directory}/${name}`, 'utf8') as string) as OutboxItem;
  }

  pendingCount(): number { return this.files().length; }

  private path(kind: RecordKind, id: string): string {
    if (!/^[A-Za-z0-9_-]+$/.test(id)) throw new Error('无效记录编号');
    return `${this.directory}/pending-${kind}-${id}.json`;
  }

  enqueue(kind: RecordKind, id: string, body: object): void {
    const path = this.path(kind, id);
    const serialized = JSON.stringify({ kind, id, body, owner: this.owner });
    let existing: string | ArrayBuffer | undefined;
    try { this.fs.accessSync(path); existing = this.fs.readFileSync(path, 'utf8'); }
    catch (error) {
      if (existing !== undefined) throw error;
    }
    if (existing !== undefined) {
      if (existing !== serialized) throw new Error('本机已存在同编号的不同记录');
      return;
    }
    this.writeAtomic(path, serialized);
  }

  private writeAtomic(path: string, data: string): void {
    const tmp = `${path}.tmp`;
    try {
      this.fs.writeFileSync(tmp, data, 'utf8');
      this.fs.renameSync(tmp, path);
    } catch (error) {
      try { this.fs.unlinkSync(tmp); } catch { /* The last committed file is still usable. */ }
      throw error;
    }
  }

  private compactReceipt(name: string, receipt: SegmentSummary): void {
    try { this.writeAtomic(`${this.directory}/${name}`, JSON.stringify(receipt)); }
    catch { /* The full receipt remains readable and is already out of the queue. */ }
  }

  saveDraft(segment: FieldSegment): void {
    this.writeAtomic(`${this.directory}/draft.json`, JSON.stringify(segment));
  }

  recoverDraft(): FieldSegment | null {
    const path = `${this.directory}/draft.json`;
    try { this.fs.accessSync(path); } catch { return null; }
    return JSON.parse(this.fs.readFileSync(path, 'utf8') as string) as FieldSegment;
  }

  clearDraft(): void {
    const path = `${this.directory}/draft.json`;
    try { this.fs.accessSync(path); } catch { return; }
    this.fs.unlinkSync(path);
  }

  flush(post: (kind: RecordKind, body: object) => Promise<unknown>): Promise<void> {
    if (this.uploading) return this.uploading;
    this.uploading = (async () => {
      let error: unknown;
      for (const name of this.files()) {
        try {
          const item = this.read(name);
          if (item.owner !== this.owner) throw new Error('待补传记录的账号不匹配');
          await post(item.kind, item.body);
          if (item.kind === 'segments') {
            // The server has committed the raw data. Rename the pending file
            // before compacting so acknowledgement itself needs no payload write.
            const receiptName = `sent-segments-${item.id}.json`;
            const receiptPath = `${this.directory}/${receiptName}`;
            this.fs.renameSync(this.path(item.kind, item.id), receiptPath);
            const receipt = summary(item.body as FieldSegment);
            this.receipts.set(receiptName, receipt);
            this.compactReceipt(receiptName, receipt);
          } else {
            this.fs.unlinkSync(this.path(item.kind, item.id));
          }
        } catch (failure) {
          error ??= failure;
          // Network/auth failures apply to all subsequent rows. A rejected payload
          // stays queued for inspection while other rows can still be delivered.
          const status = (failure as { statusCode?: number | null } | null)?.statusCode;
          if (status === undefined || status === null || status === 401 || status === 403 || status >= 500) break;
        }
      }
      if (error) throw error;
    })().finally(() => { this.uploading = null; });
    return this.uploading;
  }
}

function summary(segment: FieldSegment): SegmentSummary {
  const { planId, task, batch, pointId, orientation, part, status, segmentId, runId, startedAtEpoch, mapVersion } = segment;
  return { planId, task, batch, pointId, orientation, part, status, segmentId, runId, startedAtEpoch, mapVersion };
}
