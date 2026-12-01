/**
 * FloorMapViewport / floor-geometry 单测：真实地图包 2026-10-25.1 数据驱动
 * （项目约束：mock 必须使用真实地图与信标数据）。
 */
import { FloorMapViewport } from '../core/map/floor-map-viewport';
import {
  flattenWalls,
  flatBounds,
  floorsSortedByLevel,
  floorPlaceLabels,
  flattenRoomFills,
  roomFillColor,
} from '../core/map/floor-geometry';
import { REAL_MAP } from './fixtures/real-map';

const FLOORS = REAL_MAP.floors;
const SEGS1 = flattenWalls(FLOORS, '1');
const BOUNDS1 = flatBounds(SEGS1);
const VIEW_W = 375;
const VIEW_H = 667;

function makeViewport(): FloorMapViewport {
  return new FloorMapViewport(BOUNDS1, VIEW_W, VIEW_H, '1');
}

describe('floor-geometry（真实墙体数据）', () => {
  test('1 层扁平墙段数 = 真实墙坐标段数（2436 根 2 点线段）', () => {
    const walls = FLOORS['1'].geometry.walls;
    const expected = walls.reduce(
      (acc, w) => acc + Math.max(0, w.geometry.coordinates.length - 1),
      0,
    );
    expect(walls.length).toBe(2436);
    expect(expected).toBe(2436); // 全为 2 点 LineString：段数 = 墙根数
    expect(SEGS1.length).toBe(expected * 4);
  });

  test('flatBounds 覆盖真实 1 层坐标范围', () => {
    // 真实基线：F1 x ∈ [-84.3, 13.1]、y ∈ [-89.4, 39.5]
    expect(BOUNDS1.minX).toBeLessThan(-84);
    expect(BOUNDS1.maxX).toBeGreaterThan(13);
    expect(BOUNDS1.minY).toBeLessThan(-89);
    expect(BOUNDS1.maxY).toBeGreaterThan(39);
  });

  test('floorsSortedByLevel 按 level 升序', () => {
    const list = floorsSortedByLevel(FLOORS);
    expect(list.map((f) => f.floorId)).toEqual(['1', '2']);
    expect(list[0].displayName).toBe('一楼');
    expect(list[1].displayName).toBe('二楼');
  });

  test('floorPlaceLabels 每层地点全部解析出坐标（空间语义标注）', () => {
    for (const floorId of ['1', '2']) {
      const expectedCount = REAL_MAP.places.filter((p) => p.floorId === floorId).length;
      expect(expectedCount).toBeGreaterThan(0);
      const labels = floorPlaceLabels(FLOORS, REAL_MAP.places, floorId);
      expect(labels).toHaveLength(expectedCount); // nodeId 坐标全部可解析
    }
    const f1 = floorPlaceLabels(FLOORS, REAL_MAP.places, '1');
    const resource = f1.find((l) => l.text === '资源教室');
    expect(resource).toBeDefined();
    // 真实坐标落在 1 层范围内（x ∈ [-84,13]、y ∈ [-89,40]）
    expect(resource!.x).toBeGreaterThan(-85);
    expect(resource!.x).toBeLessThan(14);
    expect(resource!.y).toBeGreaterThan(-90);
    expect(resource!.y).toBeLessThan(41);
  });
});

describe('floor-geometry 房间填色（真实房间面）', () => {
  test('四类房间各自成色，公共空间为白色，其余中性灰', () => {
    expect(roomFillColor('room', 'classroom')).toBe('#fbe3b4');
    expect(roomFillColor('room', 'office')).toBe('#f9d2bd');
    expect(roomFillColor('toilet', 'toilet')).toBe('#bfe4dc');
    expect(roomFillColor('room', 'lab')).toBe('#c9ddf3');
    // 走廊/大厅/楼梯厅/电梯厅 → 白
    for (const t of ['corridor', 'lobby', 'stair_lobby', 'elevator_lobby']) {
      expect(roomFillColor(t, t)).toBe('#ffffff');
    }
    // 四色互不相同，且都不与公共空间白色混淆
    const four = [
      roomFillColor('room', 'classroom'),
      roomFillColor('room', 'office'),
      roomFillColor('toilet', 'toilet'),
      roomFillColor('room', 'lab'),
    ];
    expect(new Set(four).size).toBe(4);
    expect(four).not.toContain('#ffffff');
  });

  test('1 层 81 个房间面全部填充，按色聚合（走廊/大厅/楼梯厅/电梯厅共 29 个白色）', () => {
    const rooms = FLOORS['1'].geometry.rooms ?? [];
    expect(rooms).toHaveLength(81);
    const groups = flattenRoomFills(FLOORS, '1');
    const rings = groups.reduce((n, g) => n + g.rings.length, 0);
    expect(rings).toBe(81); // 每房间单环，一个不漏

    const count = (color: string) =>
      groups.filter((g) => g.color === color).reduce((n, g) => n + g.rings.length, 0);
    expect(count('#ffffff')).toBe(29); // corridor 14 + stair_lobby 10 + lobby 4 + elevator_lobby 1
    expect(count('#fbe3b4')).toBe(11); // classroom
    expect(count('#f9d2bd')).toBe(7); // office
    expect(count('#bfe4dc')).toBe(6); // toilet
    expect(count('#c9ddf3')).toBe(0); // 1 层无实验室
  });

  test('2 层存在实验室（浅蓝）且聚合批次远少于房间数', () => {
    const groups = flattenRoomFills(FLOORS, '2');
    const lab = groups.find((g) => g.color === '#c9ddf3');
    expect(lab?.rings).toHaveLength(1);
    expect(groups.length).toBeLessThanOrEqual(10); // 每色一批，避免逐房间绘制
  });

  test('房间环为 x/y 交替的扁平坐标，且首尾不重复', () => {
    const groups = flattenRoomFills(FLOORS, '1');
    for (const group of groups) {
      for (const ring of group.rings) {
        expect(ring.length % 2).toBe(0);
        expect(ring.length).toBeGreaterThanOrEqual(6);
      }
    }
  });
});

describe('FloorMapViewport', () => {
  test('fit 后 bounds 中心映射到视口中心', () => {
    const vp = makeViewport();
    const cx = (BOUNDS1.minX + BOUNDS1.maxX) / 2;
    const cy = (BOUNDS1.minY + BOUNDS1.maxY) / 2;
    const { sx, sy } = vp.toScreen(cx, cy);
    expect(sx).toBeCloseTo(VIEW_W / 2, 6);
    expect(sy).toBeCloseTo(VIEW_H / 2, 6);
    // fit 后整层落在视口内（含 padding）
    expect(vp.toScreen(BOUNDS1.minX, BOUNDS1.maxY).sx).toBeGreaterThanOrEqual(0);
    expect(vp.toScreen(BOUNDS1.maxX, BOUNDS1.minY).sy).toBeLessThanOrEqual(VIEW_H);
  });

  test('toScreen / fromScreen 往返恒等', () => {
    const vp = makeViewport();
    vp.zoomAt(100, 200, 3.5);
    vp.panBy(37, -52);
    const back = vp.fromScreen(vp.toScreen(-40.5, -77.25).sx, vp.toScreen(-40.5, -77.25).sy);
    expect(back.x).toBeCloseTo(-40.5, 9);
    expect(back.y).toBeCloseTo(-77.25, 9);
  });

  test('zoomAt 锚点世界坐标不变', () => {
    const vp = makeViewport();
    const anchor = vp.fromScreen(120, 300);
    vp.zoomAt(120, 300, 2);
    const after = vp.fromScreen(120, 300);
    expect(after.x).toBeCloseTo(anchor.x, 9);
    expect(after.y).toBeCloseTo(anchor.y, 9);
    expect(vp.scale).toBeCloseTo(vp.minScale * 2, 9);
  });

  test('scale 被夹紧在 [fitScale, fitScale×8]', () => {
    const vp = makeViewport();
    const min = vp.minScale;
    vp.zoomAt(0, 0, 0.001); // 远低于下限
    expect(vp.scale).toBeCloseTo(min, 9);
    vp.zoomAt(0, 0, 1e9); // 远高于上限
    expect(vp.scale).toBeCloseTo(vp.maxScale, 9);
    expect(vp.maxScale).toBeCloseTo(min * 8, 9);
  });

  test('极端平移后包围盒仍与视口相交（整层拖不丢）', () => {
    const vp = makeViewport();
    vp.panBy(1e7, 1e7);
    const l = vp.toScreen(BOUNDS1.minX, BOUNDS1.maxY);
    const r = vp.toScreen(BOUNDS1.maxX, BOUNDS1.minY);
    const EPS = 1e-6; // clamp 拉回边缘的浮点误差
    expect(r.sx).toBeGreaterThanOrEqual(-EPS); // 右缘不完全离开左侧
    expect(l.sy).toBeLessThanOrEqual(VIEW_H + EPS); // 下缘不完全离开顶部
    vp.panBy(-1e7, -1e7);
    const l2 = vp.toScreen(BOUNDS1.maxX, BOUNDS1.minY);
    expect(l2.sx).toBeLessThanOrEqual(VIEW_W + EPS);
  });

  test('setFloor 保持 scale，按新层 fitScale 夹紧', () => {
    const vp = makeViewport();
    vp.zoomAt(188, 300, 4); // 放大到 4×fit
    const scaleBefore = vp.scale;
    const offBefore = { x: vp.offsetX, y: vp.offsetY };
    const segs2 = flattenWalls(FLOORS, '2');
    vp.setFloor('2', flatBounds(segs2));
    expect(vp.floorId).toBe('2');
    expect(vp.scale).toBeCloseTo(scaleBefore, 6); // 视口保持
    expect(vp.offsetX).toBe(offBefore.x);
    expect(vp.offsetY).toBe(offBefore.y);

    // 若新层 fitScale 高于当前 scale（新层更小/更集中），scale 被抬到下限
    vp.zoomAt(0, 0, 1e9); // 上限
    vp.setFloor('1', BOUNDS1);
    vp.setFloor('2', flatBounds(segs2));
    expect(vp.scale).toBeGreaterThanOrEqual(vp.minScale - 1e-9);
    expect(vp.scale).toBeLessThanOrEqual(vp.maxScale + 1e-9);
  });

  test('restore 还原缩放与平移（重建地图后视图不变）', () => {
    const vp = makeViewport();
    vp.zoomAt(120, 300, 4);
    vp.panBy(-30, 24);
    const snapshot = { scale: vp.scale, x: vp.offsetX, y: vp.offsetY };
    // 新视口默认是全图适配，恢复后应与快照一致
    const fresh = makeViewport();
    expect(fresh.scale).not.toBeCloseTo(snapshot.scale, 3);
    fresh.restore(snapshot.scale, snapshot.x, snapshot.y);
    expect(fresh.scale).toBeCloseTo(snapshot.scale, 6);
    expect(fresh.offsetX).toBeCloseTo(snapshot.x, 6);
    expect(fresh.offsetY).toBeCloseTo(snapshot.y, 6);
  });

  test('restore 对越界快照按 bounds 夹紧', () => {
    const vp = makeViewport();
    vp.restore(vp.minScale / 10, 1e7, -1e7);
    expect(vp.scale).toBeCloseTo(vp.minScale, 9);
    const l = vp.toScreen(BOUNDS1.minX, BOUNDS1.maxY);
    const r = vp.toScreen(BOUNDS1.maxX, BOUNDS1.minY);
    const EPS = 1e-6;
    expect(r.sx).toBeGreaterThanOrEqual(-EPS);
    expect(l.sy).toBeLessThanOrEqual(VIEW_H + EPS);
  });

  test('resize 重新适配且居中', () => {
    const vp = makeViewport();
    vp.zoomAt(50, 50, 6);
    vp.resize(812, 375);
    const cx = (BOUNDS1.minX + BOUNDS1.maxX) / 2;
    const cy = (BOUNDS1.minY + BOUNDS1.maxY) / 2;
    expect(vp.toScreen(cx, cy).sx).toBeCloseTo(812 / 2, 6);
    expect(vp.toScreen(cx, cy).sy).toBeCloseTo(375 / 2, 6);
  });
});
