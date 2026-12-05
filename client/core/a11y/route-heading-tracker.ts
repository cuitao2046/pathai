/**
 * 导航方向追踪器（specs/nav-accessibility-ux §5.9 去罗盘化；纯逻辑，零 wx 依赖）。
 *
 * 室内钢筋/金属门/电梯使罗盘偏差可达 65°~180° 且随位置漂移，不再参与导航判定。
 * 新方向链路：
 * ① 人工对准：导航开始时基准角 = 首段路线方向（提示手机顶部朝行进方向）；
 * ② 陀螺积分：deviceMotion `alpha` 的相对转角累加（取最短弧；wx/HTML5 约定
 *    顺时针旋转 alpha 递减，故 heading 增量取 −Δalpha），EMA 平滑与静止冻结沿用
 *    HeadingSmoother；
 * ③ 路线重锚：每次可信定位更新时用「当前位置→路线下一段」的几何方向直接重锚
 *    基准角，周期性清零陀螺漂移（原地在两帧定位间转身会被下次重锚校正，按 spec 接受）。
 *
 * heading 语义：地图系北基顺时针（0°=+Y 北），出生即地图系，无需罗盘偏移换算。
 */
import { HeadingSmoother, normalizeDeg, shortestDelta } from './nav-arrow-angle';

export class RouteHeadingTracker {
  /** 基准角（地图系，北基顺时针）；null = 尚未锚定（等路线/可信定位）。 */
  private base: number | null = null;
  private lastAlpha: number | null = null;
  private display: number | null = null;

  constructor(private readonly smoother: HeadingSmoother = new HeadingSmoother()) {}

  /** 平滑后的当前 heading（地图系北基顺时针）；未锚定时为 null。 */
  get heading(): number | null {
    return this.display;
  }

  get anchored(): boolean {
    return this.base !== null;
  }

  /** 路线重锚：基准角直接取路线几何方向，平滑状态同步复位（重锚即真值）。 */
  anchor(bearingDeg: number): void {
    this.base = normalizeDeg(bearingDeg);
    this.lastAlpha = null; // 旧 alpha 基准作废，下一帧从 0 增量起算
    this.smoother.reset();
    this.display = this.base;
  }

  /** 陀螺回调：相对转角积分；未锚定时返回 null（调用方不推进箭头）。 */
  updateMotion(alphaDeg: number, now: number): number | null {
    if (this.base === null) {
      return null;
    }
    const alpha = normalizeDeg(alphaDeg);
    if (this.lastAlpha !== null) {
      // 顺时针旋转（向右转）时 wx alpha 递减 → heading 增量取反。
      this.base = normalizeDeg(this.base - shortestDelta(this.lastAlpha, alpha));
    }
    this.lastAlpha = alpha;
    this.display = this.smoother.update(this.base, now);
    return this.display;
  }

  reset(): void {
    this.base = null;
    this.lastAlpha = null;
    this.display = null;
    this.smoother.reset();
  }
}
