/** Only the WechatSI exports used by the app. */
export interface WechatSiRecognitionManager {
  start(options: { lang: 'zh_CN'; duration: number }): void;
  stop(): void;
  onStart: () => void;
  onRecognize: (event: { result?: string }) => void;
  onStop: (event: { result?: string }) => void;
  onError: (event: WechatSiError) => void;
}

export interface WechatSiError {
  retcode?: number;
  msg?: string;
  errMsg?: string;
}

export interface WechatSiPlugin {
  getRecordRecognitionManager(): WechatSiRecognitionManager;
  textToSpeech(options: {
    lang: 'zh_CN';
    content: string;
    success: (result: { retcode: number; filename?: string }) => void;
    fail: (error: WechatSiError) => void;
  }): void;
}

declare function requirePlugin(name: 'WechatSI'): WechatSiPlugin;

export function getWechatSiPlugin(): WechatSiPlugin {
  if (typeof requirePlugin !== 'function') {
    throw new Error('微信同声传译插件不可用');
  }
  return requirePlugin('WechatSI');
}
