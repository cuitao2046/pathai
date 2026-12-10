import type { PresetCalibrationPoint } from './calibration_points';
import type { SurveyRouteReference } from '../core/collection/survey-coordinates';

export interface FieldSurveyArrivalReference {
  /** 终点房间的进入门洞节点（到达判定锚点）。 */
  doorNodeId: string;
  doorTruth: [number, number];
  /** 参照点沿路线距门洞的距离。 */
  distanceM: number;
}

export interface FieldSurveyPoint extends Pick<PresetCalibrationPoint, 'pointId' | 'floorId' | 'truth' | 'scene'> {
  purpose: 'calibration' | 'static_test' | 'checkpoint';
  walls: Array<{ id: string; direction: string; distanceM: number }>;
  sharedPointId?: string;
  checkpointOnly?: boolean;
  /** T9 独立检查点：只进入反向掉头任务清单，不改变 T8 的检查点。 */
  uturnCheckpoint?: boolean;
  routeReference?: SurveyRouteReference;
  /** 终点到达参照点：不进打点清单，只用于人工过线与系统判定的对齐复核。 */
  arrivalReference?: FieldSurveyArrivalReference;
}

export interface SharedFieldSurveyPoint extends Omit<FieldSurveyPoint, 'purpose' | 'sharedPointId'> {
  calibrationId?: string;
  checkpointId?: string;
}

export const T9_SURVEY_MAP_VERSION = '2026-11-29.2';
export const T9_CHECKPOINT: FieldSurveyPoint = {
  pointId: 'UT-01', floorId: '1', truth: [-68.300, -20.546], scene: 'uturn_checkpoint',
  purpose: 'checkpoint', uturnCheckpoint: true,
  walls: [{ id: 'F1-W-1209', direction: '+X', distanceM: 26.14 },
    { id: 'F1-W-0025', direction: '+Y', distanceM: 1.05 }],
};

export const T9_PLACEMENT_MARKERS: FieldSurveyPoint[] = [
  { ...T9_CHECKPOINT, pointId: 'T9-START', truth: [-63.30, -20.546],
    walls: [{ id: 'F1-W-1209', direction: '+X', distanceM: 21.14 },
      { id: 'F1-W-0025', direction: '+Y', distanceM: 1.05 }] },
  { ...T9_CHECKPOINT, pointId: 'T9-STOP', truth: [-75.00, -20.546],
    walls: [{ id: 'F1-W-1209', direction: '+X', distanceM: 32.84 },
      { id: 'F1-W-0024', direction: '+Y', distanceM: 1.05 }] },
];

export function expandFieldSurveyPoints(points: readonly SharedFieldSurveyPoint[]): FieldSurveyPoint[] {
  return points.flatMap(({ calibrationId, checkpointId, ...point }) => {
    const sharedPointId = point.pointId;
    const entries: FieldSurveyPoint[] = [];
    if (!point.checkpointOnly) entries.push({ ...point, sharedPointId, purpose: 'static_test' });
    if (calibrationId) entries.push({ ...point, sharedPointId, pointId: calibrationId, purpose: 'calibration' });
    if (checkpointId) entries.push({ ...point, sharedPointId, pointId: checkpointId, purpose: 'checkpoint' });
    return entries;
  });
}

const T6_FOLLOW_UP_MAP_VERSION = '2026-11-29.2';
const T6_REPEAT_IDS = new Set(['ST-01', 'ST-03']);

// 一层 T6 复测放样候选，参考墙与距离基于该版本地图。
const T6_FOLLOW_UP_POINTS: SharedFieldSurveyPoint[] = [
  { pointId: 'N-ST-01', floorId: '1', truth: [-60.545, -8.500], scene: 'straight',
    walls: [{ id: 'F1-W-0923', direction: '+X', distanceM: 1.47 }, { id: 'F1-W-0224', direction: '+Y', distanceM: 10.26 }] },
  { pointId: 'N-ST-02', floorId: '1', truth: [-63.100, -20.546], scene: 'turn',
    walls: [{ id: 'F1-W-1209', direction: '+X', distanceM: 20.94 }, { id: 'F1-W-0025', direction: '+Y', distanceM: 1.05 }] },
  { pointId: 'N-ST-03', floorId: '1', truth: [-74.100, -20.546], scene: 'straight',
    walls: [{ id: 'F1-W-1209', direction: '+X', distanceM: 31.94 }, { id: 'F1-W-0224', direction: '+Y', distanceM: 22.30 }] },
  { pointId: 'N-ST-04', floorId: '1', truth: [-73.198, -18.550], scene: 'straight',
    walls: [{ id: 'F1-W-0788', direction: '+X', distanceM: 0.98 }, { id: 'F1-W-0127', direction: '-Y', distanceM: 3.14 }] },
  { pointId: 'N-ST-05', floorId: '1', truth: [-66.650, -20.546], scene: 'straight',
    walls: [{ id: 'F1-W-1209', direction: '+X', distanceM: 24.49 }, { id: 'F1-W-0025', direction: '+Y', distanceM: 1.05 }] },
  { pointId: 'N-ST-06', floorId: '1', truth: [-70.400, -20.546], scene: 'straight',
    walls: [{ id: 'F1-W-1209', direction: '+X', distanceM: 28.24 }, { id: 'F1-W-0025', direction: '+Y', distanceM: 1.05 }] },
];

export function t6SurveyPoints(points: FieldSurveyPoint[], mapVersion: string | null): FieldSurveyPoint[] {
  if (mapVersion !== T6_FOLLOW_UP_MAP_VERSION) return points;
  return [...points.filter((point) => point.purpose === 'static_test' && T6_REPEAT_IDS.has(point.pointId)),
    ...expandFieldSurveyPoints(T6_FOLLOW_UP_POINTS)];
}

// Source: docs/field-survey-candidates.csv. Coordinates and walls are provisional until T2.
// 路线（2026-11-29 调整）：F1-TI-0072 → 南 8m → 西 15.6m → 南至 F1-TD-0014，约 26.3m；
// T3/T6 各 8 点同位置，T8 检查点 6 点（与 ST 同位置），T9 掉头点 1 个。
export const FIELD_SURVEY_POINTS: FieldSurveyPoint[] = [
  { pointId: 'CAL-01', floorId: '1', truth: [-60.541, -12.546], scene: 'route_sample', purpose: 'calibration',
    walls: [{ id: 'F1-W-0758', direction: '-X', distanceM: 14.25 }, { id: 'F1-W-0224', direction: '+Y', distanceM: 14.30 }] },
  { pointId: 'CAL-02', floorId: '1', truth: [-60.541, -15.546], scene: 'route_sample', purpose: 'calibration',
    walls: [{ id: 'F1-W-0924', direction: '+X', distanceM: 1.47 }, { id: 'F1-W-0224', direction: '+Y', distanceM: 17.30 }] },
  { pointId: 'CAL-03', floorId: '1', truth: [-60.541, -19.000], scene: 'route_sample', purpose: 'calibration',
    walls: [{ id: 'F1-W-0924', direction: '+X', distanceM: 1.47 }, { id: 'F1-W-0224', direction: '+Y', distanceM: 20.30 }] },
  { pointId: 'CAL-04', floorId: '1', truth: [-60.541, -20.546], scene: 'route_sample', purpose: 'calibration',
    walls: [{ id: 'F1-W-1209', direction: '+X', distanceM: 18.38 }, { id: 'F1-W-0224', direction: '+Y', distanceM: 22.30 }] },
  { pointId: 'CAL-05', floorId: '1', truth: [-64.445, -20.546], scene: 'route_sample', purpose: 'calibration',
    walls: [{ id: 'F1-W-1209', direction: '+X', distanceM: 22.29 }, { id: 'F1-W-0025', direction: '+Y', distanceM: 1.05 }] },
  { pointId: 'CAL-06', floorId: '1', truth: [-68.349, -20.546], scene: 'route_sample', purpose: 'calibration',
    walls: [{ id: 'F1-W-1209', direction: '+X', distanceM: 26.19 }, { id: 'F1-W-0025', direction: '+Y', distanceM: 1.05 }] },
  { pointId: 'CAL-07', floorId: '1', truth: [-72.254, -20.546], scene: 'route_sample', purpose: 'calibration',
    walls: [{ id: 'F1-W-1209', direction: '+X', distanceM: 30.10 }, { id: 'F1-W-0127', direction: '-Y', distanceM: 1.15 }] },
  { pointId: 'CAL-08', floorId: '1', truth: [-76.158, -20.546], scene: 'route_sample', purpose: 'calibration',
    walls: [{ id: 'F1-W-1209', direction: '+X', distanceM: 34.00 }, { id: 'F1-W-0024', direction: '+Y', distanceM: 1.05 }] },
  { pointId: 'ST-01', floorId: '1', truth: [-60.541, -12.546], scene: 'turn', purpose: 'static_test',
    walls: [{ id: 'F1-W-0758', direction: '-X', distanceM: 14.25 }, { id: 'F1-W-0224', direction: '+Y', distanceM: 14.30 }] },
  { pointId: 'ST-02', floorId: '1', truth: [-60.541, -15.546], scene: 'straight', purpose: 'static_test',
    walls: [{ id: 'F1-W-0924', direction: '+X', distanceM: 1.47 }, { id: 'F1-W-0224', direction: '+Y', distanceM: 17.30 }] },
  { pointId: 'ST-03', floorId: '1', truth: [-60.541, -19.000], scene: 'straight', purpose: 'static_test',
    walls: [{ id: 'F1-W-0924', direction: '+X', distanceM: 1.47 }, { id: 'F1-W-0224', direction: '+Y', distanceM: 20.30 }] },
  { pointId: 'ST-04', floorId: '1', truth: [-60.541, -20.546], scene: 'turn', purpose: 'static_test',
    walls: [{ id: 'F1-W-1209', direction: '+X', distanceM: 18.38 }, { id: 'F1-W-0224', direction: '+Y', distanceM: 22.30 }] },
  { pointId: 'ST-05', floorId: '1', truth: [-64.445, -20.546], scene: 'straight', purpose: 'static_test',
    walls: [{ id: 'F1-W-1209', direction: '+X', distanceM: 22.29 }, { id: 'F1-W-0025', direction: '+Y', distanceM: 1.05 }] },
  { pointId: 'ST-06', floorId: '1', truth: [-68.349, -20.546], scene: 'straight', purpose: 'static_test',
    walls: [{ id: 'F1-W-1209', direction: '+X', distanceM: 26.19 }, { id: 'F1-W-0025', direction: '+Y', distanceM: 1.05 }] },
  { pointId: 'ST-07', floorId: '1', truth: [-72.254, -20.546], scene: 'straight', purpose: 'static_test',
    walls: [{ id: 'F1-W-1209', direction: '+X', distanceM: 30.10 }, { id: 'F1-W-0127', direction: '-Y', distanceM: 1.15 }] },
  { pointId: 'ST-08', floorId: '1', truth: [-76.158, -20.546], scene: 'turn', purpose: 'static_test',
    walls: [{ id: 'F1-W-1209', direction: '+X', distanceM: 34.00 }, { id: 'F1-W-0024', direction: '+Y', distanceM: 1.05 }] },
  { pointId: 'CP-01', floorId: '1', truth: [-60.541, -12.546], scene: 'route_checkpoint', purpose: 'checkpoint',
    walls: [{ id: 'F1-W-0758', direction: '-X', distanceM: 14.25 }, { id: 'F1-W-0224', direction: '+Y', distanceM: 14.30 }] },
  { pointId: 'CP-02', floorId: '1', truth: [-60.541, -15.546], scene: 'route_checkpoint', purpose: 'checkpoint',
    walls: [{ id: 'F1-W-0924', direction: '+X', distanceM: 1.47 }, { id: 'F1-W-0224', direction: '+Y', distanceM: 17.30 }] },
  { pointId: 'CP-03', floorId: '1', truth: [-60.541, -20.546], scene: 'route_checkpoint', purpose: 'checkpoint',
    walls: [{ id: 'F1-W-1209', direction: '+X', distanceM: 18.38 }, { id: 'F1-W-0224', direction: '+Y', distanceM: 22.30 }] },
  { pointId: 'CP-04', floorId: '1', truth: [-68.349, -20.546], scene: 'route_checkpoint', purpose: 'checkpoint',
    walls: [{ id: 'F1-W-1209', direction: '+X', distanceM: 26.19 }, { id: 'F1-W-0025', direction: '+Y', distanceM: 1.05 }] },
  { pointId: 'CP-05', floorId: '1', truth: [-72.254, -20.546], scene: 'route_checkpoint', purpose: 'checkpoint',
    walls: [{ id: 'F1-W-1209', direction: '+X', distanceM: 30.10 }, { id: 'F1-W-0127', direction: '-Y', distanceM: 1.15 }] },
  { pointId: 'CP-06', floorId: '1', truth: [-76.158, -20.546], scene: 'route_checkpoint', purpose: 'checkpoint',
    walls: [{ id: 'F1-W-1209', direction: '+X', distanceM: 34.00 }, { id: 'F1-W-0024', direction: '+Y', distanceM: 1.05 }] },
  { pointId: 'CP-END', floorId: '1', truth: [-76.158, -21.237], scene: 'arrival_checkpoint', purpose: 'checkpoint',
    checkpointOnly: true,
    arrivalReference: { doorNodeId: 'F1-TD-0014', doorTruth: [-76.162, -23.237], distanceM: 2.0 },
    walls: [{ id: 'F1-W-0024', direction: '+Y', distanceM: 1.742 }],
    routeReference: { pointId: 'F1-TD-0014', direction: '+Y', distanceM: 2.0 } },
];
