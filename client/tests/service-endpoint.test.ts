/**
 * service-endpoint：直连寻址——固定使用编译期 `API_BASE_URL`，
 * 不读发现缓存、不广播、不扫描，也不把地址改写成本机回环。
 */
import { API_BASE_URL } from '../config/env';
import type * as ServiceEndpoint from '../services/service-endpoint';
import type { createHttpStack } from '../core/http/api-client';
import { wxStub } from './setup-wx';

let discoverBusinessCandidate: jest.Mock;
let scanLanForService: jest.Mock;
let getP0Candidate: jest.Mock;

beforeEach(() => {
  jest.resetModules();
  wxStub.removeStorageSync('pathai:cfg:backend-ip');
  wxStub.removeStorageSync('pathai:cfg:backend-ip-history');
  wxStub.__envVersion = 'develop';
  wxStub.__requestLog.length = 0;
  discoverBusinessCandidate = jest.fn(async () => null);
  scanLanForService = jest.fn(async () => ({
    service: null,
    reason: 'scan-no-service',
    targetCount: 0,
    responded: 0,
  }));
  getP0Candidate = jest.fn(() => 'http://10.9.9.9:8000');
  jest.doMock('../services/business-discovery', () => ({ discoverBusinessCandidate }));
  jest.doMock('../services/http-discovery', () => ({ scanLanForService }));
  jest.doMock('../services/p0-candidate', () => ({ getP0Candidate }));
});

afterEach(() => jest.restoreAllMocks());

function load(): typeof ServiceEndpoint {
  return require('../services/service-endpoint') as typeof ServiceEndpoint;
}

test('直接返回编译期 API_BASE_URL', async () => {
  const ep = load();
  expect(await ep.ensureServiceEndpoint()).toBe(API_BASE_URL);
  expect(ep.currentServiceBaseUrl()).toBe(API_BASE_URL);
  expect(ep.resolvedServiceBaseUrl()).toBe(API_BASE_URL);
});

test('不读缓存、不广播、不扫描', async () => {
  const ep = load();
  await ep.ensureServiceEndpoint();
  expect(getP0Candidate).not.toHaveBeenCalled();
  expect(discoverBusinessCandidate).not.toHaveBeenCalled();
  expect(scanLanForService).not.toHaveBeenCalled();
});

test('解析成功后重复调用复用同一地址', async () => {
  const ep = load();
  const [first, second] = await Promise.all([
    ep.ensureServiceEndpoint(),
    ep.ensureServiceEndpoint(),
  ]);
  expect(first).toBe(API_BASE_URL);
  expect(second).toBe(API_BASE_URL);
});

test('网络变化失效后重新解析回同一地址', async () => {
  const ep = load();
  await ep.ensureServiceEndpoint();
  ep.invalidateServiceEndpoint();
  expect(ep.currentServiceBaseUrl()).toBeNull();
  expect(await ep.ensureServiceEndpoint()).toBe(API_BASE_URL);
});

test('失效地址不匹配时不清理当前地址', async () => {
  const ep = load();
  await ep.ensureServiceEndpoint();
  ep.invalidateServiceEndpoint('http://10.1.2.3:8000');
  expect(ep.currentServiceBaseUrl()).toBe(API_BASE_URL);
});

test('recoverServiceEndpoint 在地址失效后恢复', async () => {
  const ep = load();
  await ep.ensureServiceEndpoint();
  await ep.recoverServiceEndpoint(API_BASE_URL);
  expect(ep.currentServiceBaseUrl()).toBe(API_BASE_URL);
});

test('未解析前 requireServiceBaseUrl 抛 ENDPOINT_UNRESOLVED', () => {
  const ep = load();
  expect(() => ep.requireServiceBaseUrl()).toThrow(
    expect.objectContaining({ code: 'ENDPOINT_UNRESOLVED' }),
  );
});

test('直连模式下没有发现失败原因', async () => {
  const ep = load();
  await ep.ensureServiceEndpoint();
  expect(ep.lastEndpointFailure()).toBeNull();
});

test('保存后保留本次地址，下次启动的导航请求直连保存的 IP', async () => {
  const current = load();
  await current.ensureServiceEndpoint();
  expect(current.saveBackendIpSetting(' 192.168.1.28 ')).toBe('saved');
  expect(current.getBackendIpSetting()).toBe('192.168.1.28');
  current.invalidateServiceEndpoint();
  expect(await current.ensureServiceEndpoint()).toBe(API_BASE_URL);

  jest.resetModules();
  const next = load();
  const { createHttpStack: createStack } = require('../core/http/api-client') as {
    createHttpStack: typeof createHttpStack;
  };
  const { client } = createStack(next.currentServiceBaseUrl, {
    recovery: { prepare: next.ensureServiceEndpoint, failed: next.recoverServiceEndpoint },
  });
  await client.request({ method: 'GET', path: '/api/v1/nav/sessions/example' });
  expect(wxStub.__requestLog[0]?.url).toBe('http://192.168.1.28:8000/api/v1/nav/sessions/example');
  await next.recoverServiceEndpoint('http://192.168.1.28:8000');
  expect(next.currentServiceBaseUrl()).toBe('http://192.168.1.28:8000');
});

test('保存成功的 IP 进入历史清单（最近在前、去重、上限 10 条）', () => {
  const ep = load();
  expect(ep.getBackendIpHistory()).toEqual([]);
  expect(ep.saveBackendIpSetting('192.168.1.28')).toBe('saved');
  expect(ep.saveBackendIpSetting('192.168.1.29')).toBe('saved');
  expect(ep.getBackendIpHistory()).toEqual(['192.168.1.29', '192.168.1.28']);
  // 重复保存同一条：置顶且不重复
  expect(ep.saveBackendIpSetting('192.168.1.28')).toBe('saved');
  expect(ep.getBackendIpHistory()).toEqual(['192.168.1.28', '192.168.1.29']);
  for (let i = 1; i <= 12; i += 1) {
    expect(ep.saveBackendIpSetting(`10.0.0.${i}`)).toBe('saved');
  }
  const history = ep.getBackendIpHistory();
  expect(history).toHaveLength(ep.BACKEND_IP_HISTORY_LIMIT);
  expect(history[0]).toBe('10.0.0.12');
  expect(history).not.toContain('192.168.1.29');
});

test('历史清单忽略损坏项；恢复默认与保存失败都不写历史', () => {
  wxStub.setStorageSync('pathai:cfg:backend-ip-history', ['192.168.1.28', 'bad', 42, '192.168.1.28'] as unknown as string);
  const ep = load();
  expect(ep.getBackendIpHistory()).toEqual(['192.168.1.28']);

  expect(ep.saveBackendIpSetting('')).toBe('saved');
  expect(ep.getBackendIpHistory()).toEqual(['192.168.1.28']);

  jest.spyOn(wx, 'setStorageSync').mockImplementationOnce(() => { throw new Error('storage unavailable'); });
  expect(ep.saveBackendIpSetting('192.168.1.30')).toBe('storage-error');
  expect(ep.getBackendIpHistory()).toEqual(['192.168.1.28']);
});

test('错误格式和保存失败不覆盖已保存 IP', () => {
  const ep = load();
  expect(ep.saveBackendIpSetting('192.168.1.28')).toBe('saved');
  for (const invalid of ['http://192.168.1.28', '192.168.1.28:8000', '192.168.1.256', '0.0.0.0']) {
    expect(ep.saveBackendIpSetting(invalid)).toBe('invalid');
  }
  jest.spyOn(wx, 'setStorageSync').mockImplementationOnce(() => { throw new Error('storage unavailable'); });
  expect(ep.saveBackendIpSetting('192.168.1.29')).toBe('storage-error');
  expect(ep.getBackendIpSetting()).toBe('192.168.1.28');
});

test('恢复默认在下次启动生效', async () => {
  wxStub.setStorageSync('pathai:cfg:backend-ip', '172.20.10.2');
  const ep = load();
  expect(ep.saveBackendIpSetting('')).toBe('saved');
  expect(await ep.ensureServiceEndpoint()).toBe('http://172.20.10.2:8000');
  jest.resetModules();
  expect(await load().ensureServiceEndpoint()).toBe(API_BASE_URL);
});

test('正式版使用默认配置，损坏的本地地址也回退到默认配置', async () => {
  wxStub.__envVersion = 'release';
  wxStub.setStorageSync('pathai:cfg:backend-ip', '192.168.1.28');
  expect(load().canConfigureBackendIp).toBe(false);
  expect(await load().ensureServiceEndpoint()).toBe(API_BASE_URL);
  jest.resetModules();
  wxStub.__envVersion = 'trial';
  wxStub.setStorageSync('pathai:cfg:backend-ip', 'malformed');
  expect(await load().ensureServiceEndpoint()).toBe(API_BASE_URL);
});
