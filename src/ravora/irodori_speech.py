"""配信用の 02 調整版。24 kHz の会話用プレビューを経由せず、48 kHz で受け取る。"""
from copy import copy
from hashlib import sha256
import io
from pathlib import Path
import time
import wave

from ravora.irodori_protocol import VOICE, endpoint, render
from ravora.adapters.errors import ProviderError
from ravora.spoken_language import RecordedReply, can_stream_reply_parts

# 試聴していない声を増やさず、表情・間と区別して合成演技を選ぶ。
ALIASES = {'irritated': 'ironic', 'angry': 'serious', 'quiet_anger': 'serious',
           'disappointed': 'weary', 'shy': 'warm', 'sulky': 'weary', 'aside': 'warm'}
REPLIES = Path('state/tts/irodori02')


def recording_key(text):
    return sha256((VOICE + '\n' + text).encode()).hexdigest()


class IrodoriSpeech:
    local = True
    studio_02 = True
    streams_program_pcm = True
    host_pcm_only = True
    voice = VOICE
    sample_rate = 48000
    ray_v2 = False
    acting = 'normal'
    close_up = False
    pause_deadline = None
    pace_factor = 1.
    viewer_reply = False
    warm_render_ratio = None
    tail_socket = None
    fallback_voice = None

    def __init__(self, settings, socket_path=None):
        self.socket_path = str(socket_path or endpoint())
        self.timeout = settings.timeout

    def enable_ray_v2(self):
        self.ray_v2 = True

    def with_pace(self, factor):
        voice = copy(self)
        voice.pace_factor = factor
        return voice

    def can_release_lead(self, parts):
        return len(parts) == 2 and can_stream_reply_parts(parts, self.warm_render_ratio)

    def recorded(self, text):
        if self.pace_factor != 1. or self.acting != 'normal':
            return self
        # 台詞と声の版の両方が一致したものだけ。旧話者の音声は参照しない。
        key = recording_key(text)
        try:
            # An optional, operator-created catalogue belongs to this voice only.
            import json
            checksum = json.loads((REPLIES / 'digests.json').read_bytes())[key]
            path = REPLIES/(key+'.wav')
            if path.stat().st_size > self.sample_rate * 20 + 44:
                return self
            data = path.read_bytes()
            if sha256(data).hexdigest() != checksum:
                return self
            with wave.open(io.BytesIO(data)) as f:
                n = f.getnframes()
                if (f.getframerate(), f.getsampwidth(), f.getnchannels()) != (self.sample_rate, 2, 1) or not n:
                    return self
                return RecordedReply(self.voice, text, data, n/self.sample_rate)
        except (ValueError, TypeError, KeyError, OSError, EOFError, wave.Error):
            return self

    def create(self, text, output, *, on_pcm=None):
        import numpy as np
        from ravora.ray_acting import BEATS
        acting = ALIASES.get(self.acting, self.acting)
        pcm = bytearray()
        beat = BEATS.get(self.acting, 0.)
        pause = 0
        published = 0
        audible = False

        def publish(packet):
            nonlocal pause, published, audible
            if not packet or len(packet) % 2 or len(pcm) + len(packet) > 120*self.sample_rate:
                raise ProviderError('INVALID_TTS_RESULT')
            pcm.extend(packet)
            if not audible:
                samples = np.frombuffer(packet, dtype='<i2')
                audible = samples.max() >= 33 or samples.min() <= -33
            if not on_pcm or not audible:
                return
            if not published and beat and self.pause_deadline and time.monotonic()+beat <= self.pause_deadline:
                # 最初の送出で演技の間を固定。WAV完成時にずらさない。
                pause = round(self.sample_rate*beat)
                if len(pcm) + 2*pause <= 120*self.sample_rate:
                    pcm[:0] = bytes(2*pause)
                else:
                    pause = 0
            on_pcm(bytes(pcm[published:]))
            published = len(pcm)

        try:
            render(text, acting, publish, rate=self.sample_rate, path=self.socket_path,
                   timeout=self.timeout, pace=self.pace_factor)
        except (ValueError, OSError) as exc:
            raise ProviderError('LOCAL_TTS_CONNECTION_FAILED' if isinstance(exc, OSError)
                                else 'INVALID_TTS_RESULT') from exc
        n = len(pcm) // 2
        if not audible:
            raise ProviderError('INVALID_TTS_RESULT')
        # 試聴時のピッチ・EQに花音用の補正を重ねない。演技の間は従来どおり期限内だけ。
        if (not on_pcm and beat and self.pause_deadline and time.monotonic()+beat <= self.pause_deadline
                and n + round(self.sample_rate*beat) <= 60*self.sample_rate):
            pause = round(self.sample_rate*beat)
            pcm = bytes(2*pause) + pcm
        with wave.open(str(output), 'wb') as f:
            f.setparams((1, 2, self.sample_rate, 0, 'NONE', ''))
            f.writeframes(pcm)
        result = dict(source='local-irodori-cuda', voice=VOICE, duration=len(pcm)/(2*self.sample_rate),
                      lip_sync='decoded-waveform-spectral-heuristic', mouth_plan=[], voice_acting=acting)
        if self.ray_v2 and self.acting != 'normal':
            result.update(acting=self.acting, close_up=self.close_up, pause_ms=round(1000*pause/self.sample_rate))
            if self.acting == 'aside':
                result['native_whisper'] = False
        return result
