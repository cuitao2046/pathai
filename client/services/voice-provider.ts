export const VOICE_PROVIDER_KEY = 'cfg:voiceProvider';
export const VOICE_PROVIDERS = ['wechat-si', 'xfyun'] as const;
export type VoiceProvider = typeof VOICE_PROVIDERS[number];

export const VOICE_PROVIDER_LABELS: Record<VoiceProvider, string> = {
  'wechat-si': '微信同声传译',
  xfyun: '讯飞',
};

export function resolveVoiceProvider(stored: unknown): VoiceProvider {
  return stored === 'xfyun' ? 'xfyun' : 'wechat-si';
}
