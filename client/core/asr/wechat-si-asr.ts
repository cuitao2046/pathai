import { AsrCancelledError, type AsrEngine, type AsrHandlers } from './asr-engine';
import { getWechatSiPlugin, type WechatSiRecognitionManager } from '../speech/wechat-si-plugin';
import { createLogger } from '../../utils/logger';

const log = createLogger('wechat-si-asr');
const START_TIMEOUT_MS = 7000;
// VoiceInteraction owns the 15-second UI limit. Leave room for its normal stop().
const PLUGIN_RECORD_LIMIT_MS = 20000;

interface Recognition {
  handlers: AsrHandlers;
  resolve: (text: string) => void;
  reject: (error: Error) => void;
  startTimer: ReturnType<typeof setTimeout>;
  startedAt: number;
  stopRequestedAt: number | null;
  ready: boolean;
  ending: boolean;
  stopSent: boolean;
  discarded: boolean;
}

export class WechatSiAsrEngine implements AsrEngine {
  private manager: WechatSiRecognitionManager | null = null;
  private current: Recognition | null = null;

  constructor(
    private readonly getManager = () => getWechatSiPlugin().getRecordRecognitionManager(),
  ) {}

  start(handlers: AsrHandlers): Promise<string> {
    if (this.current !== null) {
      return Promise.reject(new Error('麦克风仍被上一轮录音占用'));
    }
    const manager = this.manager ?? this.bindManager();
    return new Promise((resolve, reject) => {
      const session: Recognition = {
        handlers, resolve, reject,
        startTimer: setTimeout(() => {
          if (session.discarded) this.stopRecording(session);
          else this.discard(session, new Error('麦克风启动超时，请重试'));
        }, START_TIMEOUT_MS),
        startedAt: Date.now(), stopRequestedAt: null,
        ready: false, ending: false, stopSent: false, discarded: false,
      };
      this.current = session;
      try {
        manager.start({ lang: 'zh_CN', duration: PLUGIN_RECORD_LIMIT_MS });
      } catch (error) {
        this.release()?.reject(error instanceof Error ? error : new Error('录音打开失败'));
      }
    });
  }

  stop(): void {
    const session = this.current;
    if (session === null || session.ending) return;
    session.ending = true;
    session.stopRequestedAt = Date.now();
    if (session.ready) this.stopRecording(session);
  }

  cancel(): void {
    const session = this.current;
    if (session !== null) this.discard(session, new AsrCancelledError());
  }

  private bindManager(): WechatSiRecognitionManager {
    const manager = this.getManager();
    manager.onStart = () => {
      const session = this.current;
      if (session === null) return;
      clearTimeout(session.startTimer);
      session.ready = true;
      if (session.ending) {
        this.stopRecording(session);
      } else {
        log.info('mic_ready', { elapsedMs: Date.now() - session.startedAt });
        session.handlers.onReady?.();
      }
    };
    manager.onRecognize = ({ result }) => {
      const session = this.current;
      if (session !== null && !session.ending && result) session.handlers.onPartial?.(result);
    };
    manager.onStop = ({ result }) => {
      const session = this.release();
      if (session !== null && !session.discarded) {
        log.info('recognition_finished', {
          elapsedMs: Date.now() - (session.stopRequestedAt ?? session.startedAt),
          empty: !result?.trim(),
        });
        session.resolve(result ?? '');
      }
    };
    manager.onError = ({ retcode, msg, errMsg }) => {
      const session = this.release();
      if (session !== null && !session.discarded) {
        session.reject(new Error(errMsg || msg || `微信同声传译识别失败 (${retcode ?? 'unknown'})`));
      }
    };
    this.manager = manager;
    return manager;
  }

  private discard(session: Recognition, error: Error): void {
    if (this.current !== session || session.discarded) return;
    session.discarded = true;
    session.ending = true;
    session.reject(error);
    // The singleton callbacks carry no session ID. Keep this slot until a terminal event.
    if (session.ready || !(error instanceof AsrCancelledError)) this.stopRecording(session);
  }

  private stopRecording(session: Recognition): void {
    if (session.stopSent) return;
    session.stopSent = true;
    try {
      this.manager?.stop();
    } catch {
      session.stopSent = false;
      if (!session.discarded) {
        session.discarded = true;
        session.reject(new Error('录音结束失败，请重新打开小程序'));
      }
    }
  }

  private release(): Recognition | null {
    const session = this.current;
    this.current = null;
    if (session !== null) clearTimeout(session.startTimer);
    return session;
  }
}
