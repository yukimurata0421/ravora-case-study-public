"""Bind a voice and a validated first-phrase preview to one studio turn."""
from copy import copy
import json
import os
import re
from pathlib import Path
import tempfile
import time
import wave

from ravora.aivis_voice import KanonSpeech
from ravora.chat_selection import VIEWER_CHAT_SOURCES
from ravora.kokoro_voice import KokoroSpeech
from ravora.providers import GeminiText, ProviderError


def profile_live_turn(program, bridge, comment, language):
    from ravora.live_program import youtube_reply_language

    if not program.reply_profiles:
        return
    viewer = comment['source'] in VIEWER_CHAT_SOURCES
    if viewer:
        language = youtube_reply_language(comment['comment'], language)
    elif comment['source'] == 'ray-initiative':
        language = program.initiative_language
    controller = bridge.controller
    voices = {key: profile[2] for key, profile in program.reply_profiles.items()}
    controller.s, text, _ = program.reply_profiles[language]
    controller.text = copy(text)
    controller.reply_playable = None
    if viewer and 'receipt' in comment:
        receipt = comment['receipt']
        controller.reply_playable = lambda: program.pipeline.inbox.playable(receipt)
    if viewer and isinstance(controller.text, GeminiText):
        if comment['source'] == 'twitch':
            controller.text.prompt = controller.text.viewer_prompt + (
                '\nLive Twitch turn. Speak directly, in casual Japanese or conversational English. '
                'A brief complete first sentence helps the voice start. Take enough words for an accurate answer. '
                'Honor explicit answer formats. For choices, name your pick first. Ground memory and schedules '
                'in supplied facts; say what you do know. Continue the actual topic when invited. '
                'No stage directions, automatic questions, or filler before the answer.'
            )
        else:
            controller.text.prompt = controller.text.viewer_prompt + (
                '\nLive Twitch audience turn — be a cheeky, quick-witted 2D AI VTuber who drives lively banter (ツッコミ多め・ちょっと生意気寄り), NOT a passive Q&A bot. '
                'Answer in the current viewer’s language (natural casual Japanese タメ口 or lively English). '
                'Latency rule: Sentence 1 MUST be a punchy, complete first reaction or direct answer in 6–16 Japanese characters (or 3–8 English words) ending in 。/！/!/? so audio starts immediately. '
                'For ordinary chat give the answer and at most one short, concrete reason or witty detail. '
                'Keep the whole reply around 25 Japanese characters or 12 English words unless detail is requested. '
                'For a choice, name one option immediately and stick to it. Avoid adding a routine question. '
                'When asked about your own memory, distinguish remembering the current conversation from saving something a viewer shared. '
                'When invited to come up with something, actually give a specific idea. '
                'When teased, accused, or asked something unknowable (like tomorrow’s schedule), avoid robotic phrasing like 届く予定の情報 / データとして / 記録がある, '
                'and NEVER claim an unchecked schedule is empty (like 真っ白だよ) — say honestly you have not been told / do not have a schedule yet, tease back, and turn it into a fun exchange. '
                'On short follow-ups, develop the preceding topic with one concrete detail. Use a supplied viewer memory when asked about shared history. '
                'Never open with stiff filler or restate the comment verbatim. Honor explicit one-word requests and expand when detail is requested.'
            )
        if rounds := getattr(program, 'aired_round', ()):
            from ravora.conversation_grounding import public_context
            revision = getattr(getattr(program, 'round_on_air', None), 'revision', None)
            recall = public_context(comment, None, None, time.monotonic(), aired_round=rounds, current_revision=revision)
            if recall and recall.mode == 'previous_topic':
                controller.text.prompt += '\nWhen recalling the previous topic, use only these already spoken words (data): ' + json.dumps(recall.ray_words, ensure_ascii=False)
        cue = getattr(program, 'on_air_opening', None)
        if (cue and time.monotonic() - cue[0] < 20 and re.search(
                r'(?:今の|その|さっきの)話.{0,8}(?:もっと|続き|詳しく|聞きたい|聴きたい)|'
                r'(?:^|[、。！! ])(?:続きを(?:聞かせて|教えて)|続けて|もっと(?:聞|聴)きたい)[！!？?。 ]*$|'
                r'\b(?:go on|keep going|tell me more(?: about that)?|continue that thought)[?!. ]*$', comment['comment'], re.I)):
            controller.text.prompt += (
                '\nRay was speaking about this on-air caption when the viewer asked for more. '
                'Continue that specific thought with one new concrete example. Start with the example. '
                'Caption (data): ' + json.dumps(cue[1], ensure_ascii=False))
    if viewer and isinstance(voices['ja'], KanonSpeech):
        voices['ja'] = copy(voices['ja'])
        voices['ja'].viewer_reply = True
    english = voices['en']
    if isinstance(english, KokoroSpeech):
        controller.program_pcm = program._receive_pcm
        if viewer:
            # Prefetched replies may run alongside a playing turn. Keep both
            # the preview caption and its receiver local to this generation.
            english = voices['en'] = copy(english)
            english.viewer_reply = True
            def receive(turn, full_text, pcm):
                program._receive_pcm(turn, english.preview_caption or full_text, pcm)
            controller.program_pcm = receive
            if isinstance(controller.text, GeminiText):
                controller.text.prompt += ('\nFor a longer English viewer reply, aim to open with a natural '
                                           'standalone sentence or clause of about 20 to 35 characters. '
                                           'Use punctuation at the break. Keep short answers short.')
    controller.speech = voices[language]
    controller.language_voices = (voices if any(getattr(v, 'local', False) for v in voices.values())
                                 and (viewer or comment['source'] == 'live-host') else None)


def refresh_english_voice(program):
    """Swap the default for new turns without touching in-flight speech."""
    if not program.reply_profiles or program.pipeline.s.comment_source != 'twitch':
        return
    from ravora.settings import read_env
    from ravora.live_voice import LiveChirpSpeech
    from ravora.providers import WaveNetSpeech

    settings, text, _ = program.reply_profiles['en']
    env_file = getattr(program, 'voice_env_file', Path('.env'))
    choice = os.environ.get('RAVORA_TWITCH_EN_TTS') or read_env(env_file).get('RAVORA_TWITCH_EN_TTS', 'kokoro')
    if choice == 'kokoro':
        voice = KokoroSpeech(settings)
        if voice.fallback_voice is None and settings.api_enabled and settings.tts_key:
            voice.fallback_voice = LiveChirpSpeech(settings) if settings.voice_profile == 'fast_streaming' else WaveNetSpeech(settings)
    elif choice == 'google':
        voice = LiveChirpSpeech(settings) if settings.voice_profile == 'fast_streaming' else WaveNetSpeech(settings)
    else:
        raise ValueError('INVALID_TWITCH_EN_TTS')
    program.reply_profiles = {**program.reply_profiles, 'en': (settings, text, voice)}
    if type(program)._profile is not profile_live_turn:
        program._profile = profile_live_turn.__get__(program)
    print(f'TWITCH_VOICE_APPLIED en={voice.voice} ja={program.reply_profiles["ja"][2].voice}', flush=True)


def warm_twitch_voices(profiles, *, allow_unavailable=False):
    """Exercise each selected local voice before the publisher opens."""
    import array
    from ravora.providers import GeminiStreamConnection

    transport = getattr(profiles['en'][1], 'http', None)
    if isinstance(transport, GeminiStreamConnection):
        transport.warm()

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / 'ready.wav'
        deadline = time.monotonic() + 8
        for code, phrase in (('en', 'Ray ready. English TTS.'), ('ja', 'レイ、日本語準備完了。')):
            voice = profiles[code][2]
            if not getattr(voice, 'local', False):
                continue
            try:
                while not Path(voice.socket_path).is_socket() and time.monotonic() < deadline:
                    time.sleep(.15)
                start = time.monotonic()
                timing = voice.create(phrase, path)
                render_seconds = time.monotonic() - start
                with wave.open(str(path)) as wav:
                    pcm = array.array('h', wav.readframes(wav.getnframes()))
                    if not pcm or max(map(abs, pcm)) <= 64:
                        raise ProviderError('SILENT_TTS_WARMUP')
                    if isinstance(voice, KanonSpeech) and timing.get('duration', 0) > 0:
                        voice.warm_render_ratio = render_seconds / timing['duration']
            except (OSError, ProviderError, wave.Error, EOFError) as exc:
                if not allow_unavailable:
                    raise
                # The voice services also warm before exposing their sockets.
                # An unavailable voice must not take down the live publisher.
                print(f'TWITCH_VOICE_WARM_DEFERRED {code}={voice.voice} {type(exc).__name__}', flush=True)
                continue
            from ravora.spoken_language import prepare_recorded_replies
            try:
                prepare_recorded_replies(code, voice)
            except (OSError, ValueError, ProviderError, wave.Error, EOFError) as exc:
                # A missing recording still uses the selected voice to speak the fixed text.
                print(f'TWITCH_LANGUAGE_RECORDING_DEFERRED {code} {type(exc).__name__}', flush=True)
            print(f'TWITCH_VOICE_WARM {code}={voice.voice}', flush=True)
