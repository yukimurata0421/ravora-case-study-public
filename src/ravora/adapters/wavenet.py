"""Google音声合成の速度調整とWAV検証。"""

import base64
import hashlib
import io
import wave
from copy import copy
from dataclasses import replace
from pathlib import Path

from ravora.adapters.transport import ProviderError, Transport


class ConfiguredSpeechRate:
    """Cloud adapters consume speaking_rate from their own immutable settings."""

    def adjusted_rate(self, factor):
        return max(0.5, min(1.5, self.s.speaking_rate * factor))

    def with_pace(self, factor):
        voice = copy(self)
        voice.s = replace(self.s, speaking_rate=self.adjusted_rate(factor))
        return voice


class WaveNetSpeech(ConfiguredSpeechRate):
    @property
    def voice(self):
        return self.s.voice

    def __init__(self, settings, transport=None):
        self.s = settings
        self.http = transport or Transport(settings.timeout, enabled=settings.api_enabled)

    def headers(self):
        headers = {}
        if self.s.gcp_access_token:
            headers['Authorization'] = 'Bearer ' + self.s.gcp_access_token
        else:
            headers['x-goog-api-key'] = self.s.tts_key
        if self.s.quota_project:
            headers['x-goog-user-project'] = self.s.quota_project
        return headers

    def voices(self):
        reply = self.http.json(
            'https://texttospeech.googleapis.com/v1/voices?languageCode=' + self.s.language, self.headers()
        )
        return [
            v
            for v in reply.get('voices', [])
            if '-Wavenet-' in v.get('name', '') and v.get('ssmlGender') == 'FEMALE'
        ]

    def create(self, text, output: Path):
        if not isinstance(text, str) or not text.strip() or len(text.encode()) > 4500:
            raise ProviderError('INVALID_TTS_TEXT')
        payload = {
            'input': {'text': text},
            'voice': {'languageCode': self.s.language, 'name': self.s.voice},
            'audioConfig': {
                'audioEncoding': 'LINEAR16',
                'sampleRateHertz': 48000,
                'speakingRate': self.s.speaking_rate,
                'pitch': self.s.pitch,
            },
        }
        reply = self.http.json(
            'https://texttospeech.googleapis.com/v1/text:synthesize', self.headers(), payload
        )
        duration, data = self.save_wave(reply, output)
        # Plain synthesis returns no phoneme/viseme timings.
        return {
            'source': 'google-wavenet-waveform',
            'voice': self.s.voice,
            'duration': duration,
            'audio_sha256': hashlib.sha256(data).hexdigest(),
            'visemes': [],
            'lip_sync': 'decoded-waveform-spectral-heuristic',
        }

    def create_marked(self, text, output: Path, reference):
        from ravora.marked_speech import marked_input, retime_reference

        ssml, tokens = marked_input(text)
        payload = {
            'input': {'ssml': ssml},
            'voice': {'languageCode': self.s.language, 'name': self.s.voice},
            'audioConfig': {
                'audioEncoding': 'LINEAR16',
                'sampleRateHertz': 48000,
                'speakingRate': self.s.speaking_rate,
                'pitch': self.s.pitch,
            },
            'enableTimePointing': ['SSML_MARK'],
        }
        reply = self.http.json(
            'https://texttospeech.googleapis.com/v1beta1/text:synthesize', self.headers(), payload
        )
        duration, data = self.save_wave(reply, output)
        try:
            timing = retime_reference(reference, tokens, reply.get('timepoints', []), duration)
        except (ValueError, TypeError, KeyError):
            raise ProviderError('INVALID_WORD_TIMEPOINTS') from None
        return {
            'source': 'google-wavenet-ssml-word-anchors-flite-phones',
            'voice': self.s.voice,
            'pitch': self.s.pitch,
            'speaking_rate': self.s.speaking_rate,
            'duration': duration,
            'audio_sha256': hashlib.sha256(data).hexdigest(),
            'lip_sync': 'provider-word-anchors-estimated-intraword-phones-v12',
            **timing,
        }

    @staticmethod
    def save_wave(reply, output):
        try:
            data = base64.b64decode(reply['audioContent'], validate=True)
            with wave.open(io.BytesIO(data)) as reader:
                if (
                    reader.getnchannels() != 1
                    or reader.getsampwidth() != 2
                    or reader.getframerate() != 48000
                    or reader.getcomptype() != 'NONE'
                ):
                    raise ValueError()
                frames = reader.getnframes()
                duration = frames / 48000
                if not 0 < duration <= 60 or len(reader.readframes(frames)) != frames * 2:
                    raise ValueError()
        except (ValueError, KeyError, TypeError, wave.Error, EOFError):
            raise ProviderError('INVALID_TTS_WAV') from None
        Path(output).write_bytes(data)
        return duration, data


# Each role has its own interface and factory, so adding a TTS adapter does not
# change generation, emotion classification, sentence control, or browser playback.
