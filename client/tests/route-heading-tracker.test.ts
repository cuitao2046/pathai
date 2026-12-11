import { RouteHeadingTracker } from '../core/a11y/route-heading-tracker';
import { arrowAngle, deviationOfArrow } from '../core/a11y/nav-arrow-angle';

/** wx.onDeviceMotionChange 的 alpha 是弧度；测试按弧度喂入，断言仍用度。 */
const rad = (deg: number): number => (deg * Math.PI) / 180;

describe('RouteHeadingTracker', () => {
  it('未锚定时不产出 heading（等路线锚定）', () => {
    const tracker = new RouteHeadingTracker();
    expect(tracker.heading).toBeNull();
    expect(tracker.updateMotion(rad(30), 0)).toBeNull();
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
    expect(tracker.updateMotion(rad(350), 0)).toBe(0);
    // alpha 350 → 340（顺时针转 10°）：积分基准 0 → 10，显示值 EMA 一步 15% → 1.5。
    expect(tracker.updateMotion(rad(340), 100)).toBeCloseTo(1.5, 5);
    // alpha 回增 5°（逆时针）：基准 10 → 5，显示值继续向 5 收敛。
    const next = tracker.updateMotion(rad(345), 200)!;
    expect(next).toBeGreaterThan(1.5);
    expect(next).toBeLessThan(5);
  });

  it('alpha 跨 0° 回绕按最短弧积分', () => {
    const tracker = new RouteHeadingTracker();
    tracker.anchor(355);
    tracker.updateMotion(rad(2), 0);
    // alpha 2 → 358（顺时针 4°，跨 0° 取最短弧）：基准 355 + 4 = 359，
    // 显示值 EMA 第一步 355 + 4×0.15 = 355.6。
    expect(tracker.updateMotion(rad(358), 100)).toBeCloseTo(355.6, 5);
  });

  it('原地转身后的定位和重规划保留陀螺朝向与相对方向', () => {
    const tracker = new RouteHeadingTracker();
    tracker.anchor(0);
    tracker.updateMotion(rad(350), 0);
    tracker.updateMotion(rad(260), 100);
    const afterTurn = tracker.updateMotion(rad(260), 200)!;
    // 原地保持朝向时，定位更新无法清除偏离。
    expect(deviationOfArrow(arrowAngle(0, afterTurn))).toBeGreaterThan(15);
    tracker.anchor(0);
    expect(tracker.heading).toBe(afterTurn);
    // 重规划可改变路线方向，仍使用同一手机朝向。
    tracker.anchor(180);
    expect(arrowAngle(180, tracker.heading!)).toBeCloseTo(180 - afterTurn);
    // 保留上一帧 alpha，下一次转动继续积分。
    expect(tracker.updateMotion(rad(250), 300)).toBeCloseTo(afterTurn + (100 - afterTurn) * 0.15);
  });

  it('EMA 平滑与静止冻结沿用：静止 1s 内 ±3° 内抖动不跟随', () => {
    const tracker = new RouteHeadingTracker();
    tracker.anchor(100);
    tracker.updateMotion(rad(100), 0); // 建基准，heading 100
    tracker.updateMotion(rad(98), 500); // 顺时针 2°：静止阈值内，平滑一次 → 100.3
    expect(tracker.updateMotion(rad(97), 1000)).toBeCloseTo(100.3, 5); // 静止满 1s → 冻结
  });

  it('reset 后回到未锚定态', () => {
    const tracker = new RouteHeadingTracker();
    tracker.anchor(90);
    tracker.reset();
    expect(tracker.heading).toBeNull();
    expect(tracker.anchored).toBe(false);
    expect(tracker.updateMotion(rad(90), 0)).toBeNull();
    tracker.anchor(180);
    expect(tracker.heading).toBe(180);
  });

  it('微信弧度契约：真实转 90° 对应基准角 +90°，不是 +1.57°', () => {
    const tracker = new RouteHeadingTracker();
    tracker.anchor(0);
    tracker.updateMotion(0, 0);
    // wx 顺时针转动 alpha 递减 π/2 弧度；基准 0 → 90，EMA 一步 90×0.15 = 13.5。
    tracker.updateMotion(rad(270), 100);
    expect(tracker.heading).toBeCloseTo(13.5, 5);
  });

  it('alpha=2π 与 0 等价，不会积出 360° 假转动', () => {
    const tracker = new RouteHeadingTracker();
    tracker.anchor(0);
    tracker.updateMotion(0, 0);
    tracker.updateMotion(2 * Math.PI, 100);
    expect(tracker.heading).toBeCloseTo(0, 5);
  });
});
