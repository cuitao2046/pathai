import { RouteHeadingTracker } from '../core/a11y/route-heading-tracker';

/** §5.9 去罗盘化方向追踪器：人工对准 + 陀螺相对积分 + 路线重锚。 */

describe('RouteHeadingTracker', () => {
  it('未锚定时不产出 heading（等路线锚定）', () => {
    const tracker = new RouteHeadingTracker();
    expect(tracker.heading).toBeNull();
    expect(tracker.updateMotion(30, 0)).toBeNull();
  });

  it('anchor 后 heading 即基准角（首段路线方向）', () => {
    const tracker = new RouteHeadingTracker();
    tracker.anchor(90);
    expect(tracker.heading).toBe(90);
    expect(tracker.anchored).toBe(true);
  });

  it('陀螺顺时针旋转（alpha 递减）→ heading 递增（EMA 平滑滞后跟随）', () => {
    const tracker = new RouteHeadingTracker();
    tracker.anchor(0);
    // 首帧只建立 alpha 基准，不产生增量。
    expect(tracker.updateMotion(350, 0)).toBe(0);
    // alpha 350 → 340（顺时针转 10°）：积分基准 0 → 10，显示值 EMA 一步 15% → 1.5。
    expect(tracker.updateMotion(340, 100)).toBeCloseTo(1.5, 5);
    // alpha 回增 5°（逆时针）：基准 10 → 5，显示值继续向 5 收敛。
    const next = tracker.updateMotion(345, 200)!;
    expect(next).toBeGreaterThan(1.5);
    expect(next).toBeLessThan(5);
  });

  it('alpha 跨 0° 回绕按最短弧积分', () => {
    const tracker = new RouteHeadingTracker();
    tracker.anchor(355);
    tracker.updateMotion(2, 0);
    // alpha 2 → 358（顺时针 4°，跨 0° 取最短弧）：基准 355 + 4 = 359，
    // 显示值 EMA 第一步 355 + 4×0.15 = 355.6。
    expect(tracker.updateMotion(358, 100)).toBeCloseTo(355.6, 5);
  });

  it('重锚直接取路线几何方向，并作废旧陀螺基准', () => {
    const tracker = new RouteHeadingTracker();
    tracker.anchor(0);
    tracker.updateMotion(340, 0); // 首帧建基准，heading 仍 0
    tracker.updateMotion(330, 100); // 顺时针 10° → 积分基准 10
    tracker.anchor(180); // 可信定位更新 → 重锚（显示值直接跳到路线方向）
    expect(tracker.heading).toBe(180);
    // 重锚后 alpha 基准重建：首帧不产生增量。
    expect(tracker.updateMotion(300, 200)).toBe(180);
    // 顺时针 10°：基准 190，显示值 EMA 一步 181.5。
    expect(tracker.updateMotion(290, 300)).toBeCloseTo(181.5, 5);
  });

  it('EMA 平滑与静止冻结沿用：静止 1s 内 ±3° 内抖动不跟随', () => {
    const tracker = new RouteHeadingTracker();
    tracker.anchor(100);
    tracker.updateMotion(100, 0); // 建基准，heading 100
    tracker.updateMotion(98, 500); // 顺时针 2°：静止阈值内，平滑一次 → 100.3
    expect(tracker.updateMotion(97, 1000)).toBeCloseTo(100.3, 5); // 静止满 1s → 冻结
  });

  it('reset 后回到未锚定态', () => {
    const tracker = new RouteHeadingTracker();
    tracker.anchor(90);
    tracker.reset();
    expect(tracker.heading).toBeNull();
    expect(tracker.anchored).toBe(false);
    expect(tracker.updateMotion(90, 0)).toBeNull();
  });
});
