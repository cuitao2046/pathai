/**
 * 传输层日志脱敏：URL query 可能夹带用户语音转写的地点搜索词，
 * 成功/失败日志都只允许出现 origin + path（评审 §21）。
 */
import { request, urlForLog } from '../core/http/transport';
import { ApiClientError } from '../core/http/errors';
import { wxStub } from './setup-wx';

const SECRET = '去校医室';
const URL = `https://api.example.com/api/v1/places?q=${SECRET}&floor=1`;

describe('urlForLog', () => {
  it('保留 origin + path，去掉 query 与 fragment', () => {
    expect(urlForLog(URL)).toBe('https://api.example.com/api/v1/places');
    expect(urlForLog('/api/v1/places?q=abc#top')).toBe('/api/v1/places');
  });

  it('无 query 的 URL 原样返回', () => {
    expect(urlForLog('https://api.example.com/api/v1/nav')).toBe(
      'https://api.example.com/api/v1/nav',
    );
  });
});

describe('request 日志', () => {
  it('成功日志不打印 query 中的用户原文', async () => {
    const info = jest.spyOn(console, 'info').mockImplementation(() => undefined);
    wxStub.__requestResponder = (options) =>
      options.success({ statusCode: 200, header: {}, data: { ok: true } });
    await request({ method: 'GET', url: URL });
    const logged = info.mock.calls.map((args) => args.join(' ')).join(' ');
    expect(logged).toContain('/api/v1/places');
    expect(logged).not.toContain(SECRET);
  });

  it('失败日志不打印 query 中的用户原文', async () => {
    const warn = jest.spyOn(console, 'warn').mockImplementation(() => undefined);
    wxStub.__requestResponder = (options) => options.fail({ errMsg: 'request:fail timeout' });
    await expect(request({ method: 'GET', url: URL })).rejects.toBeInstanceOf(ApiClientError);
    const logged = warn.mock.calls.map((args) => args.join(' ')).join(' ');
    expect(logged).toContain('/api/v1/places');
    expect(logged).not.toContain(SECRET);
  });
});
