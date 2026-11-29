import type { TtsEngine } from './tts-engine';
import { getWechatSiPlugin } from './wechat-si-plugin';
import { createLogger } from '../../utils/logger';

const log = createLogger('wechat-si-tts');

/**
 * 播放失败的重试节奏：录音刚结束时 iOS 音频会话可能还没完全释放，
 * 立刻播放会报 10001；先等一拍，再等更久一次，两次都不行才判语音通道故障。
 */
const PLAYBACK_RETRY_DELAYS_MS = [300, 1200] as const;

/** 日志用：只保留地址前段，避免长签名 URL 刷屏（同时能看出是本地路径还是网络地址）。 */
function describeAudioSrc(src: string): string {
  return src.length <= 96 ? src : `${src.slice(0, 64)}…(${src.length} 字符)`;
}

/** 真机本地临时文件是 wxfile:// 或 http://tmp/，其余 http(s) 视为需要先下载的网络地址。 */
function isRemoteAudio(src: string): boolean {
  return /^https?:\/\//i.test(src) && !/^https?:\/\/tmp\//i.test(src);
}

interface Playback {
  audio: WechatMiniprogram.InnerAudioContext | null;
  /** 网络地址下载任务（下载中被打断需要 abort）。 */
  download: WechatMiniprogram.DownloadTask | null;
  /** 插件 success 可能重复回调：只允许开始一次播放。 */
  started: boolean;
  /** 已用掉的重试次数（对应 PLAYBACK_RETRY_DELAYS_MS 的下标）。 */
  retryIndex: number;
  /** 倍速播放失败后回退 1 倍速（iOS 对非 1 倍速报 CoreMediaErrorDomain -12640）。 */
  rateFallback: boolean;
  /** 本次尝试实际使用的倍速（失败日志口径）。 */
  lastRate: number;
  retryTimer: ReturnType<typeof setTimeout> | null;
  resolve: () => void;
  reject: (error: Error) => void;
}

interface PlaybackContext {
  requestedAt: number;
  synthesizedAt: number;
  onPlay?: () => void;
}

export class WechatSiTtsEngine implements TtsEngine {
  private current: Playback | null = null;
  private audioOptionReady = false;

  constructor(
    private readonly playbackRate: () => number,
    private readonly getPlugin = getWechatSiPlugin,
    private readonly createAudio = () => wx.createInnerAudioContext(),
  ) {}

  speak(text: string, onPlay?: () => void): Promise<void> {
    this.stop();
    if (text.trim() === '') return Promise.resolve();
    const requestedAt = Date.now();
    this.ensureAudioOption();
    return new Promise((resolve, reject) => {
      const session: Playback = {
        audio: null,
        download: null,
        started: false,
        retryIndex: 0,
        rateFallback: false,
        lastRate: 1,
        retryTimer: null,
        resolve,
        reject,
      };
      this.current = session;
      try {
        this.getPlugin().textToSpeech({
          lang: 'zh_CN',
          content: text,
          success: ({ retcode, filename }) => {
            if (this.current !== session || session.started) return;
            if (retcode !== 0 || !filename) {
              this.finish(session, new Error(`微信同声传译合成失败 (${retcode})`));
              return;
            }
            const synthesizedAt = Date.now();
            session.started = true;
            this.load(session, filename, { requestedAt, synthesizedAt, onPlay });
          },
          fail: ({ retcode }) => {
            this.finish(session, new Error(`微信同声传译合成失败 (${retcode ?? 'unknown'})`));
          },
        });
      } catch {
        this.finish(session, new Error('微信同声传译插件不可用'));
      }
    });
  }

  stop(): void {
    const session = this.current;
    if (session === null) return;
    // The synthesis API has no cancel handle. Invalidate its callback before stopping audio.
    this.current = null;
    const audio = session.audio;
    session.audio = null;
    try {
      session.download?.abort();
    } catch {
      // 下载已完成或任务已释放
    }
    session.download = null;
    try {
      audio?.stop();
    } catch {
      // The native handle may already have been released after an interruption.
    } finally {
      this.dispose(session);
    }
  }

  /**
   * 统一音频选项：静音开关下也发声，且与其它音频混播（iOS 录音刚结束时
   * 独占音频会话会直接报 10001）。老基础库无此接口时忽略。
   */
  private ensureAudioOption(): void {
    if (this.audioOptionReady) return;
    this.audioOptionReady = true;
    if (typeof wx === 'undefined' || typeof wx.setInnerAudioOption !== 'function') return;
    wx.setInnerAudioOption({
      obeyMuteSwitch: false,
      mixWithOther: true,
      fail: () => undefined,
    });
  }

  /**
   * 播放入口：合成返回的是网络地址（ae.weixin.qq.com 临时链接），
   * 先下载成本地临时文件再播——iOS 直接播该地址会被 CoreMedia 判为格式错误（-12640）。
   * 本地路径（含真机 http://tmp/）直接播。
   */
  private load(session: Playback, filename: string, context: PlaybackContext): void {
    if (!isRemoteAudio(filename)) {
      this.play(session, filename, context);
      return;
    }
    try {
      session.download = wx.downloadFile({
        url: filename,
        success: (res) => {
          if (this.current !== session) return;
          session.download = null;
          if (res.statusCode === 200 && res.tempFilePath) {
            this.play(session, res.tempFilePath, context);
            return;
          }
          this.scheduleRetry(session, `微信同声传译音频下载失败 (${res.statusCode})`, filename, context);
        },
        fail: (err) => {
          if (this.current !== session) return;
          session.download = null;
          this.scheduleRetry(session, `微信同声传译音频下载失败 (${err.errMsg ?? 'unknown'})`, filename, context);
        },
      });
    } catch {
      this.scheduleRetry(session, '微信同声传译音频下载失败', filename, context);
    }
  }

  private play(session: Playback, src: string, context: PlaybackContext): void {
    let audio: WechatMiniprogram.InnerAudioContext;
    try {
      audio = this.createAudio();
    } catch {
      this.scheduleRetry(session, '微信同声传译音频无法播放', src, context);
      return;
    }
    const rate = session.rateFallback ? 1 : this.playbackRate();
    session.lastRate = rate;
    session.audio = audio;
    let playStarted = false;
    audio.onPlay(() => {
      if (this.current !== session || session.audio !== audio || playStarted) return;
      playStarted = true;
      log.info('playback_started', {
        synthesisMs: context.synthesizedAt - context.requestedAt,
        totalMs: Date.now() - context.requestedAt,
        rate,
      });
      context.onPlay?.();
    });
    audio.onEnded(() => this.finishIfCurrent(session, audio));
    audio.onStop(() => this.finishIfCurrent(session, audio));
    audio.onError(({ errCode, errMsg }) => this.handlePlaybackError(session, audio, { errCode, errMsg }, src, context));
    audio.obeyMuteSwitch = false;
    audio.playbackRate = rate;
    // 合成返回的地址可能带中文/空格，iOS 上直接播放会失败
    audio.src = encodeURI(src);
    audio.play();
  }

  private handlePlaybackError(
    session: Playback,
    audio: WechatMiniprogram.InnerAudioContext,
    error: { errCode: number; errMsg?: string },
    src: string,
    context: PlaybackContext,
  ): void {
    if (this.current !== session || session.audio !== audio) return;
    session.audio = null;
    this.destroyAudio(audio);
    // iOS 上非 1 倍速播放可能直接报 CoreMediaErrorDomain -12640：回退原速再试
    const configuredRate = this.playbackRate();
    if (!session.rateFallback && configuredRate !== 1) {
      session.rateFallback = true;
      log.warn('音频倍速播放失败，回退 1 倍速重试', `rate=${configuredRate}`);
    }
    const detail = `${error.errCode}${error.errMsg ? ` ${error.errMsg}` : ''}`;
    this.scheduleRetry(session, `微信同声传译音频播放失败 (${detail})`, src, context);
  }

  /** 统一重试：按 PLAYBACK_RETRY_DELAYS_MS 再来一次 load；用尽才按语音通道故障上报。 */
  private scheduleRetry(
    session: Playback,
    reason: string,
    src: string,
    context: PlaybackContext,
  ): void {
    const delayMs = PLAYBACK_RETRY_DELAYS_MS[session.retryIndex];
    log.warn(
      reason,
      `delayMs=${delayMs ?? 'none'}`,
      `rate=${session.lastRate}`,
      `src=${describeAudioSrc(src)}`,
    );
    if (delayMs === undefined) {
      this.finish(session, new Error(reason));
      return;
    }
    session.retryIndex += 1;
    session.retryTimer = setTimeout(() => {
      session.retryTimer = null;
      if (this.current !== session) return;
      this.load(session, src, context);
    }, delayMs);
  }

  /** 只处理当前会话、当前播放器的结束/停止回调，重试换下的旧播放器不再影响会话。 */
  private finishIfCurrent(
    session: Playback,
    audio: WechatMiniprogram.InnerAudioContext,
  ): void {
    if (this.current !== session || session.audio !== audio) return;
    this.finish(session);
  }

  private finish(session: Playback, error?: Error): void {
    if (this.current !== session) return;
    this.current = null;
    if (error) log.warn(error.message);
    this.dispose(session, error);
  }

  private dispose(session: Playback, error?: Error): void {
    if (session.retryTimer !== null) {
      clearTimeout(session.retryTimer);
      session.retryTimer = null;
    }
    const audio = session.audio;
    session.audio = null;
    this.destroyAudio(audio);
    if (error) session.reject(error);
    else session.resolve();
  }

  private destroyAudio(audio: WechatMiniprogram.InnerAudioContext | null): void {
    if (audio === null) return;
    try {
      audio.destroy();
    } catch {
      // Releasing the queue does not depend on the native handle's state.
    }
  }
}
