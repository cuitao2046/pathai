import type { TtsEngine } from './tts-engine';
import { getWechatSiPlugin } from './wechat-si-plugin';
import { createLogger } from '../../utils/logger';

const log = createLogger('wechat-si-tts');
interface Playback {
  audio: WechatMiniprogram.InnerAudioContext | null;
  resolve: () => void;
  reject: (error: Error) => void;
}

export class WechatSiTtsEngine implements TtsEngine {
  private current: Playback | null = null;

  constructor(
    private readonly playbackRate: () => number,
    private readonly getPlugin = getWechatSiPlugin,
    private readonly createAudio = () => wx.createInnerAudioContext(),
  ) {}

  speak(text: string, onPlay?: () => void): Promise<void> {
    this.stop();
    if (text.trim() === '') return Promise.resolve();
    const requestedAt = Date.now();
    return new Promise((resolve, reject) => {
      const session: Playback = { audio: null, resolve, reject };
      this.current = session;
      try {
        this.getPlugin().textToSpeech({
          lang: 'zh_CN',
          content: text,
          success: ({ retcode, filename }) => {
            if (this.current !== session || session.audio !== null) return;
            if (retcode !== 0 || !filename) {
              this.finish(session, new Error(`微信同声传译合成失败 (${retcode})`));
              return;
            }
            const synthesizedAt = Date.now();
            try {
              const audio = this.createAudio();
              session.audio = audio;
              const rate = this.playbackRate();
              let started = false;
              audio.onPlay(() => {
                if (this.current !== session || started) return;
                started = true;
                log.info('playback_started', {
                  synthesisMs: synthesizedAt - requestedAt,
                  totalMs: Date.now() - requestedAt,
                });
                onPlay?.();
              });
              audio.onEnded(() => this.finish(session));
              audio.onStop(() => this.finish(session));
              audio.onError(({ errCode }) => {
                this.finish(session, new Error(`微信同声传译音频播放失败 (${errCode})`));
              });
              audio.obeyMuteSwitch = false;
              audio.playbackRate = rate;
              audio.src = filename;
              audio.play();
            } catch {
              this.finish(session, new Error('微信同声传译音频无法播放'));
            }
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
    try {
      session.audio?.stop();
    } catch {
      // The native handle may already have been released after an interruption.
    } finally {
      this.dispose(session);
    }
  }

  private finish(session: Playback, error?: Error): void {
    if (this.current !== session) return;
    this.current = null;
    if (error) log.warn(error.message);
    this.dispose(session, error);
  }

  private dispose(session: Playback, error?: Error): void {
    try {
      session.audio?.destroy();
    } catch {
      // Releasing the queue does not depend on the native handle's state.
    } finally {
      if (error) session.reject(error);
      else session.resolve();
    }
  }
}
