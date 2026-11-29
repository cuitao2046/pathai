/**
 * 扫描信标雷达波纹的 canvas 绘制（与 core/map/radar-blips.ts 的纯逻辑解耦）。
 *
 * 导航地图页与现场实验巡检地图页共用同一套画法，保证两处波纹视觉一致：
 * 两圈错相扩散环 + 实心信号核，按信号强度分色、随样本老化衰减。调用方只需把
 * 当前视口、扫描状态与信标台账注入，绘制本身零 wx 依赖、不持有任何状态。
 */
import type { MapBeaconEntry } from '../../typings/api';
import { radarBlips, type ScannedBeaconState } from './radar-blips';

type Canvas2d = WechatMiniprogram.CanvasRenderingContext.CanvasRenderingContext2D;

export interface RadarDrawSource {
  /** beaconId → 最近 RSSI/时刻（radar-blips 口径）。 */
  scannedBeacons: ReadonlyMap<string, ScannedBeaconState>;
  /** 地图台账信标（用于按 beaconId 取坐标与楼层）。 */
  beacons: ReadonlyArray<MapBeaconEntry>;
  /** 世界坐标 → 画布 CSS 像素（直接传 FloorMapViewport 即可）。 */
  toScreen(x: number, y: number): { sx: number; sy: number };
  /** 当前绘制楼层：只画该层扫到的信标。 */
  floorId: string;
  /** 画布 CSS 像素尺寸（用于越界裁剪）。 */
  size: { w: number; h: number };
  /** 仅 live 实扫绘制；mock/demo 与导航页同口径不显示波纹。 */
  live: boolean;
}

/**
 * 画扫描信标的扩散波纹：两圈错相，按信号强度配色，随样本老化衰减。
 * 无扫描样本 / 非 live / 当前层无命中时直接返回，不触碰 ctx 状态。
 */
export function drawRadarBlips(ctx: Canvas2d, src: RadarDrawSource): void {
  if (!src.live || src.scannedBeacons.size === 0) {
    return;
  }
  const blips = radarBlips(src.scannedBeacons, Date.now());
  if (blips.length === 0) {
    return;
  }
  const { w, h } = src.size;
  for (const blip of blips) {
    const beacon = src.beacons.find((item) => item.beaconId === blip.beaconId);
    if (beacon === undefined || beacon.floorId !== src.floorId) {
      continue;
    }
    const { sx, sy } = src.toScreen(beacon.x, beacon.y);
    if (sx < -40 || sy < -40 || sx > w + 40 || sy > h + 40) {
      continue;
    }
    const color =
      blip.strength >= 0.66 ? '#059669' : blip.strength >= 0.33 ? '#f59e0b' : '#94a3b8';
    const core = 3 + blip.strength * 2;
    ctx.strokeStyle = color;
    ctx.lineWidth = 2;
    for (let ring = 0; ring < 2; ring += 1) {
      const phase = (blip.phase + ring * 0.5) % 1;
      ctx.globalAlpha = (1 - phase) * blip.fade * 0.85;
      ctx.beginPath();
      ctx.arc(sx, sy, core + 4 + phase * 22, 0, Math.PI * 2);
      ctx.stroke();
    }
    ctx.globalAlpha = blip.fade;
    ctx.beginPath();
    ctx.arc(sx, sy, core + 1.5, 0, Math.PI * 2);
    ctx.fillStyle = color;
    ctx.fill();
    ctx.globalAlpha = 1;
  }
}
