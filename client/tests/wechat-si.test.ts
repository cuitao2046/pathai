import { AsrCancelledError } from '../core/asr/asr-engine';
import { WechatSiAsrEngine } from '../core/asr/wechat-si-asr';
import type { WechatSiPlugin, WechatSiRecognitionManager } from '../core/speech/wechat-si-plugin';
import { WechatSiTtsEngine } from '../core/speech/wechat-si-tts';
import { resolveVoiceProvider } from '../services/voice-provider';

function recognitionManager() {
  return {
    start: jest.fn(), stop: jest.fn(), onStart: jest.fn(),
    onRecognize: jest.fn(), onStop: jest.fn(), onError: jest.fn(),
  };
}

describe('WechatSI ASR', () => {
  it('waits for the plugin to open the microphone and only submits the final text', async () => {
    const callbacks = recognitionManager();
    const manager: WechatSiRecognitionManager = callbacks;
    const engine = new WechatSiAsrEngine(() => manager);
    const onReady = jest.fn();
    const onPartial = jest.fn();
    const recognition = engine.start({ onReady, onPartial });
    expect(callbacks.start).toHaveBeenCalledWith({ lang: 'zh_CN', duration: 20_000 });
    expect(onReady).not.toHaveBeenCalled();
    manager.onStart();
    expect(onReady).toHaveBeenCalledTimes(1);
    manager.onRecognize({ result: '带我去' });
    expect(onPartial).toHaveBeenCalledWith('带我去');
    engine.stop();
    expect(callbacks.stop).toHaveBeenCalledTimes(1);
    manager.onStop({ result: '带我去图书馆' });
    await expect(recognition).resolves.toBe('带我去图书馆');
  });

  it('stops after the microphone starts if the user released early', async () => {
    const callbacks = recognitionManager();
    const manager: WechatSiRecognitionManager = callbacks;
    const engine = new WechatSiAsrEngine(() => manager);
    const onReady = jest.fn();
    const recognition = engine.start({ onReady });
    engine.stop();
    engine.stop();
    expect(callbacks.stop).not.toHaveBeenCalled();
    manager.onStart();
    expect(callbacks.stop).toHaveBeenCalledTimes(1);
    expect(onReady).not.toHaveBeenCalled();
    manager.onStop({});
    await expect(recognition).resolves.toBe('');
  });

  it('isolates a cancelled recording until its terminal callback arrives', async () => {
    const callbacks = recognitionManager();
    const manager: WechatSiRecognitionManager = callbacks;
    const engine = new WechatSiAsrEngine(() => manager);
    const onPartial = jest.fn();
    const cancelled = engine.start({ onPartial });
    engine.cancel();
    await expect(cancelled).rejects.toBeInstanceOf(AsrCancelledError);
    await expect(engine.start({})).rejects.toThrow('占用');
    manager.onStart();
    manager.onRecognize({ result: '取消导航' });
    expect(onPartial).not.toHaveBeenCalled();
    manager.onStop({ result: '取消导航' });
    const next = engine.start({});
    manager.onStart();
    engine.stop();
    manager.onStop({ result: '我在哪' });
    await expect(next).resolves.toBe('我在哪');
  });

  it('reports start timeout without releasing the singleton before it stops', async () => {
    jest.useFakeTimers();
    try {
      const callbacks = recognitionManager();
      const manager: WechatSiRecognitionManager = callbacks;
      const engine = new WechatSiAsrEngine(() => manager);
      const recognition = engine.start({});
      jest.advanceTimersByTime(7000);
      expect(callbacks.stop).toHaveBeenCalledTimes(1);
      await expect(recognition).rejects.toThrow('启动超时');
      manager.onError({ msg: '录音已停止' });
      const next = engine.start({});
      manager.onError({ retcode: -1, msg: 'permission denied' });
      await expect(next).rejects.toThrow('permission denied');
    } finally {
      jest.useRealTimers();
    }
  });
});

interface DownloadCall {
  url: string;
  success: (res: { statusCode: number; tempFilePath: string }) => void;
  fail: (err: { errMsg: string }) => void;
  abort: jest.Mock;
}

function ttsFixture() {
  const requests: Parameters<WechatSiPlugin['textToSpeech']>[0][] = [];
  const plugin: WechatSiPlugin = {
    textToSpeech: (options) => requests.push(options),
    getRecordRecognitionManager: recognitionManager,
  };
  const audio = {
    onPlay: jest.fn(), onEnded: jest.fn(), onError: jest.fn(), onStop: jest.fn(),
    play: jest.fn(), stop: jest.fn(), destroy: jest.fn(),
    src: '', playbackRate: 1, obeyMuteSwitch: true,
  };
  const createAudio = jest.fn(() => audio as unknown as WechatMiniprogram.InnerAudioContext);
  const downloads: DownloadCall[] = [];
  (wx as unknown as { downloadFile?: unknown }).downloadFile = (
    options: Omit<DownloadCall, 'abort'>,
  ) => {
    const abort = jest.fn();
    downloads.push({ ...options, abort });
    return { abort };
  };
  const engine = new WechatSiTtsEngine(() => 1.2, () => plugin, createAudio);
  return { requests, audio, createAudio, engine, downloads };
}

describe('WechatSI TTS', () => {
  it('downloads the synthesized URL and reports the actual start only once', async () => {
    const { requests, audio, engine, downloads } = ttsFixture();
    const onPlay = jest.fn();
    const playback = engine.speak('前方是图书馆', onPlay);
    expect(requests[0]).toMatchObject({ lang: 'zh_CN', content: '前方是图书馆' });
    requests[0].success({ retcode: 0, filename: 'https://audio.example/clip.mp3' });
    expect(downloads[0].url).toBe('https://audio.example/clip.mp3');
    expect(audio.play).not.toHaveBeenCalled();
    downloads[0].success({ statusCode: 200, tempFilePath: 'http://tmp/clip.mp3' });
    expect(audio.play).toHaveBeenCalledTimes(1);
    expect(audio.playbackRate).toBe(1.2);
    expect(audio.src).toBe('http://tmp/clip.mp3');
    expect(onPlay).not.toHaveBeenCalled();
    audio.onPlay.mock.calls[0][0]();
    audio.onPlay.mock.calls[0][0]();
    expect(onPlay).toHaveBeenCalledTimes(1);
    audio.onEnded.mock.calls[0][0]();
    await expect(playback).resolves.toBeUndefined();
    expect(audio.destroy).toHaveBeenCalledTimes(1);
  });

  it('ignores a late synthesis result after playback is interrupted', async () => {
    const { requests, audio, createAudio, engine, downloads } = ttsFixture();
    const interrupted = engine.speak('继续直行');
    engine.stop();
    await expect(interrupted).resolves.toBeUndefined();
    const replacement = engine.speak('导航已暂停');
    requests[0].success({ retcode: 0, filename: 'https://audio.example/stale.mp3' });
    expect(createAudio).not.toHaveBeenCalled();
    expect(downloads).toHaveLength(0);
    requests[1].success({ retcode: 0, filename: 'https://audio.example/current.mp3' });
    expect(downloads).toHaveLength(1);
    engine.stop();
    expect(downloads[0].abort).toHaveBeenCalledTimes(1);
    expect(audio.stop).not.toHaveBeenCalled();
    await expect(replacement).resolves.toBeUndefined();
  });

  it('rejects plugin service errors', async () => {
    const { requests, engine } = ttsFixture();
    const serviceFailure = engine.speak('请重试');
    requests[0].success({ retcode: -10008 });
    await expect(serviceFailure).rejects.toThrow('-10008');
  });

  it('retries a failed audio download', async () => {
    jest.useFakeTimers();
    try {
      const { requests, audio, engine, downloads } = ttsFixture();
      const playback = engine.speak('请重试');
      requests[0].success({ retcode: 0, filename: 'https://audio.example/clip.mp3' });
      downloads[0].fail({ errMsg: 'downloadFile:fail url not in domain list' });
      jest.advanceTimersByTime(300);
      expect(downloads).toHaveLength(2);
      downloads[1].success({ statusCode: 200, tempFilePath: 'http://tmp/clip.mp3' });
      audio.onPlay.mock.calls[0][0]();
      audio.onEnded.mock.calls[0][0]();
      await expect(playback).resolves.toBeUndefined();
    } finally {
      jest.useRealTimers();
    }
  });

  it('falls back to normal rate when a sped-up playback fails', async () => {
    jest.useFakeTimers();
    try {
      const { requests, audio, createAudio, engine, downloads } = ttsFixture();
      const playback = engine.speak('请重试');
      requests[0].success({ retcode: 0, filename: 'https://audio.example/clip.mp3' });
      downloads[0].success({ statusCode: 200, tempFilePath: 'http://tmp/clip.mp3' });
      expect(audio.playbackRate).toBe(1.2);
      audio.onError.mock.calls[0][0]({
        errCode: 10001,
        errMsg: 'INNERERRCODE:-12640, ERRMSG:CoreMediaErrorDomain错误-12640',
      });
      expect(createAudio).toHaveBeenCalledTimes(1);
      jest.advanceTimersByTime(300);
      expect(createAudio).toHaveBeenCalledTimes(2);
      expect(audio.playbackRate).toBe(1);
      audio.onEnded.mock.calls[1][0]();
      await expect(playback).resolves.toBeUndefined();
    } finally {
      jest.useRealTimers();
    }
  });

  it('rejects only after both playback retries fail', async () => {
    jest.useFakeTimers();
    try {
      const { requests, audio, createAudio, engine, downloads } = ttsFixture();
      const playback = engine.speak('请重试');
      requests[0].success({ retcode: 0, filename: 'https://audio.example/clip.mp3' });
      downloads[0].success({ statusCode: 200, tempFilePath: 'http://tmp/clip.mp3' });
      audio.onError.mock.calls[0][0]({ errCode: 10001, errMsg: 'errCode:602,err:error' });
      jest.advanceTimersByTime(300);
      audio.onError.mock.calls[1][0]({ errCode: 10001 });
      expect(createAudio).toHaveBeenCalledTimes(2);
      jest.advanceTimersByTime(1200);
      expect(createAudio).toHaveBeenCalledTimes(3);
      audio.onError.mock.calls[2][0]({ errCode: 10001, errMsg: 'errCode:602,err:error' });
      await expect(playback).rejects.toThrow('10001 errCode:602,err:error');
    } finally {
      jest.useRealTimers();
    }
  });

  it('mixes with other audio so playback survives the just-finished recording session', () => {
    const setInnerAudioOption = jest.fn();
    (wx as unknown as { setInnerAudioOption?: unknown }).setInnerAudioOption = setInnerAudioOption;
    const { requests, engine } = ttsFixture();
    engine.speak('前方是图书馆');
    expect(setInnerAudioOption).toHaveBeenCalledWith(
      expect.objectContaining({ obeyMuteSwitch: false, mixWithOther: true }),
    );
    requests[0].success({ retcode: 0, filename: 'https://audio.example/clip.mp3' });
    engine.stop();
  });
});

it('defaults online voice to WechatSI and accepts a saved Xfyun selection', () => {
  expect(resolveVoiceProvider(undefined)).toBe('wechat-si');
  expect(resolveVoiceProvider('xfyun')).toBe('xfyun');
});
