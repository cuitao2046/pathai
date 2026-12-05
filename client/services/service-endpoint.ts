/**
 * 运行时服务端根地址（单一来源）。
 *
 * 启动时读取用户保存的后端 IP，未配置时使用 `API_BASE_URL`。
 * 整个启动周期使用同一个根地址，网络变化时也不切到刚保存的下一次地址。
 *
 * `ensureServiceEndpoint()` 恒返回该地址；网络变化后 `currentServiceBaseUrl()`
 * 为 null，`requireServiceBaseUrl()` 抛 ENDPOINT_UNRESOLVED，调用方需先
 * `ensureServiceEndpoint()` 再发请求。
 */
import { API_BASE_URL, isReleaseBuild, SERVICE_PORT } from '../config/env';
import type { EndpointFailureReason } from '../core/discovery/failure';
import { ApiClientError } from '../core/http/errors';
import { createLogger } from '../utils/logger';

export type { EndpointFailureReason } from '../core/discovery/failure';

const log = createLogger('endpoint');
const BACKEND_IP_KEY = 'pathai:cfg:backend-ip';
const BACKEND_IP_HISTORY_KEY = 'pathai:cfg:backend-ip-history';
/** 历史后端 IP 保留条数（最近保存在前）。 */
export const BACKEND_IP_HISTORY_LIMIT = 10;

function parseBackendIp(value: string): string | null {
  const ip = value.trim();
  const octets = ip.split('.');
  if (octets.length !== 4 || octets.some((part) =>
    !/^(0|[1-9]\d{0,2})$/.test(part) || Number(part) > 255,
  )) return null;
  const first = Number(octets[0]);
  return first > 0 && first < 224 ? ip : null;
}

export function getBackendIpSetting(): string {
  try {
    const value: unknown = wx.getStorageSync(BACKEND_IP_KEY);
    return typeof value === 'string' ? parseBackendIp(value) ?? '' : '';
  } catch {
    return '';
  }
}

/** 历史保存成功过的后端 IP，最近的在前；损坏项/重复项自动剔除。 */
export function getBackendIpHistory(): string[] {
  try {
    const value: unknown = wx.getStorageSync(BACKEND_IP_HISTORY_KEY);
    if (!Array.isArray(value)) return [];
    const list: string[] = [];
    for (const item of value) {
      if (typeof item !== 'string') continue;
      const ip = parseBackendIp(item);
      if (ip !== null && !list.includes(ip)) list.push(ip);
    }
    return list.slice(0, BACKEND_IP_HISTORY_LIMIT);
  } catch {
    return [];
  }
}

/** 记住一次成功保存的 IP（置顶去重）；历史写入失败不影响主设置。 */
function rememberBackendIp(ip: string): void {
  const list = [ip, ...getBackendIpHistory().filter((item) => item !== ip)];
  try {
    wx.setStorageSync(BACKEND_IP_HISTORY_KEY, list.slice(0, BACKEND_IP_HISTORY_LIMIT));
  } catch {
    /* 历史清单只是输入便利，失败时静默降级 */
  }
}

/** 空值恢复默认地址。仅在持久化成功时返回 saved。 */
export function saveBackendIpSetting(value: string): 'saved' | 'invalid' | 'storage-error' {
  const ip = value.trim() === '' ? '' : parseBackendIp(value);
  if (ip === null) return 'invalid';
  try {
    wx.setStorageSync(BACKEND_IP_KEY, ip);
  } catch {
    return 'storage-error';
  }
  if (ip !== '') rememberBackendIp(ip);
  return 'saved';
}

export const canConfigureBackendIp = !isReleaseBuild();
const startupIp = canConfigureBackendIp ? getBackendIpSetting() : '';
export const startupServiceBaseUrl = startupIp ? `http://${startupIp}:${SERVICE_PORT}` : API_BASE_URL;

let current: string | null = null;

/** 网络变化时清掉已解析地址，下一次请求重新走一次直连解析。 */
export function invalidateServiceEndpoint(expected?: string): void {
  if (expected !== undefined && current !== expected) return;
  current = null;
}

export async function recoverServiceEndpoint(failedBase: string): Promise<void> {
  invalidateServiceEndpoint(failedBase);
  await ensureServiceEndpoint();
}

/** 当前生效的业务根地址；网络变化失效后为 null。 */
export function currentServiceBaseUrl(): string | null {
  return current;
}

/**
 * 已解析的业务根地址；未解析直接抛 ENDPOINT_UNRESOLVED。
 * 供“必须在发出请求前失败”的调用方使用（HTTP 栈统一走这里）。
 */
export function requireServiceBaseUrl(): string {
  if (current === null) {
    throw new ApiClientError({
      code: 'ENDPOINT_UNRESOLVED',
      message: '服务端地址未解析',
      retryable: true,
    });
  }
  return current;
}

/** 本轮已解析出的地址（未解析返回 null，供页面区分“已就绪”与“未就绪”）。 */
export function resolvedServiceBaseUrl(): string | null {
  return current;
}

/** 直连模式下没有发现失败原因，恒为 null（保留接口供页面统一展示）。 */
export function lastEndpointFailure(): EndpointFailureReason | null {
  return null;
}

/**
 * 直接采用本次启动确定的根地址。
 * 连接是否可达由后续业务请求自身反馈。
 */
export async function ensureServiceEndpoint(): Promise<string | null> {
  if (current === null) {
    log.info('服务地址已确定', startupServiceBaseUrl, startupIp ? '来源=本地设置' : '来源=默认配置');
  }
  current = startupServiceBaseUrl;
  return current;
}
