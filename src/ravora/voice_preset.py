"""開発用会話の試験条件。課金上限・認証・記憶の設定は変えない。"""
from dataclasses import replace


PRESETS = ('configured', 'trial', 'responsive', 'responsive_no_delivery')


def apply_preset(settings, name, route=None):
    if name not in PRESETS:
        raise ValueError('INVALID_VOICE_PRESET')
    route = route or {}
    if name == 'configured':
        return replace(settings, voice_ja_tts=route.get('voice_ja_tts', settings.voice_ja_tts),
                       voice_speculative=route.get('voice_speculative', settings.voice_speculative)).validate()
    # 12/20 の比較条件。単発ファイルの上限は変更しない。
    classify = name != 'responsive_no_delivery'
    return replace(settings, voice_profile='fast_streaming', voice_input_language='ja-JP',
                   voice_ja_tts='irodori', voice_speculative=True, voice_parallel_delivery=classify,
                   voice_classify_delivery=classify, voice_local_overlap=True, voice_cohost_preview=True,
                   voice_adaptive_preview=name != 'trial', voice_resume=name != 'trial',
                   voice_tail_check=False, voice_hedge_ms=900, voice_stream_max_seconds=60,
                   stt_timeout=max(75, settings.stt_timeout)).validate()
