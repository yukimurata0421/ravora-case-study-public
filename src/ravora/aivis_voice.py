"""Read a complete Kanon utterance from the host's private AivisSpeech Engine."""
from concurrent.futures import ThreadPoolExecutor
from copy import copy
import http.client
import io
import json
import logging
import os
from pathlib import Path
import re
import socket
import tempfile
import time
import urllib.parse
import wave

from ravora.adapters.errors import ProviderError
from ravora.spoken_language import can_stream_reply_parts, japanese_reply_parts


KANON_STYLE = 1325133120
KANON_SPEAKER = 'b1ca560f-f212-4e67-ab7d-0a4f5afb75a8'
WAV_LIMIT = 60 * 24000 * 2 + 4096


# Ray collects these bounded records in the publisher journal without writing another SQLite transaction.
TIMING_LOG = logging.getLogger('ravora.kanon_timing')
TIMING_LOG.setLevel(logging.INFO)
TURN_WAV = re.compile(r'([0-9a-f]{32})-([0-9]{1,6})\.wav')


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, socket_path, timeout):
        super().__init__('localhost', timeout=timeout)
        self.socket_path = socket_path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.socket_path)
        if required := getattr(self, 'gpu_required', None):
            from ravora.slot_gpu import verify_peer
            verify_peer(self.sock, required)


class KanonSpeech:
    local = True
    streams_program_pcm = True
    voice = 'ja-JP-Aivis-Kanon-Normal'

    def __init__(self, settings, socket_path=None):
        self.timeout = settings.timeout
        runtime = os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}'
        self.socket_path = str(socket_path or Path(runtime) / 'ray-aivis' / 'kanon.sock')

        self.viewer_reply = False
        self.warm_render_ratio = None
        self.fallback_voice = None
        tail = os.environ.get('RAVORA_KANON_TAIL_SOCKET')
        self.tail_socket = (tail if tail and Path(tail).is_absolute()
                            and Path(tail).resolve() != Path(self.socket_path).resolve() else None)

    pace_factor = 1.0
    sample_rate = 24000
    ray_v2 = False
    acting = 'normal'
    close_up = False
    pause_deadline = None

    def enable_ray_v2(self):
        from ravora.ray_v2_voice import RATE
        self.ray_v2 = True
        self.sample_rate = RATE
        # Aivis delivers the whole WAV at once. Claim it with its mora plan
        # instead of submitting it as a 24 kHz streaming preview.
        self.streams_program_pcm = False

    def with_pace(self, factor):
        voice = copy(self)
        voice.pace_factor = factor
        return voice

    def can_release_lead(self, parts):
        return len(parts) == 2 and can_stream_reply_parts(parts, self.warm_render_ratio)

    def _post(self, endpoint, params, body, limit):
        conn = UnixConnection(self.socket_path, self.timeout)
        if required := getattr(self, 'gpu_required', None):
            conn.gpu_required = required
        try:
            conn.request('POST', endpoint + '?' + urllib.parse.urlencode(params),
                         body=body, headers={'Content-Type': 'application/json'})
            response = conn.getresponse()
            if response.status != 200:
                raise ProviderError('LOCAL_TTS_HTTP_' + str(response.status))
            data = response.read(limit + 1)
            if not data or len(data) > limit:
                raise ProviderError('INVALID_TTS_RESULT')
            return data
        except (OSError, http.client.HTTPException) as exc:
            raise ProviderError('LOCAL_TTS_CONNECTION_FAILED') from exc
        finally:
            conn.close()

    def _aside_style(self):
        """Choose only this speaker's native style. Discovery failure leaves normal synthesis available."""
        conn = UnixConnection(self.socket_path, min(.2, self.timeout))
        conn.gpu_required = getattr(self, 'gpu_required', None)
        try:
            conn.request('GET', '/speakers')
            response = conn.getresponse()
            if response.status == 200:
                speakers = json.loads(response.read(256 * 1024))
                for speaker in speakers:
                    if speaker['speaker_uuid'] == KANON_SPEAKER:
                        for item in speaker['styles']:
                            if (item['name'] in ('囁き', 'ささやき', 'ウィスパー', 'Whisper') and item['type'] == 'talk'
                                    and type(item['id']) is int and item['id'] >= 0):
                                return item['id']
        except (OSError, http.client.HTTPException, TypeError, ValueError, KeyError, RecursionError):
            pass
        finally:
            conn.close()
        return KANON_STYLE

    def _timed_post(self, endpoint, params, body, limit, timing):
        stage = endpoint[1:]
        timing['stage'] = stage
        start = time.perf_counter_ns()
        try:
            return self._post(endpoint, params, body, limit)
        finally:
            timing[stage + '_ms'] = round((time.perf_counter_ns() - start) / 1_000_000, 3)

    def create(self, text, output, *, on_pcm=None):
        parts = japanese_reply_parts(text) if self.viewer_reply else [text]
        if len(parts) == 2 and self.tail_socket and not self.can_release_lead(parts):
            return self._buffer_pair(parts, output, on_pcm)
        return self._single(text, output, on_pcm)

    def _buffer_pair(self, parts, output, on_pcm):
        # Independent local sockets. No audio is released until both jobs succeed.
        # A late or cancelled pair follows the controller's ordinary turn fence.
        tail = copy(self)
        tail.socket_path = self.tail_socket
        with tempfile.TemporaryDirectory(dir=Path(output).parent) as tmp:
            paths = []
            for side in ('lead', 'tail'):
                directory = Path(tmp)/side
                directory.mkdir()
                paths.append(directory/Path(output).name)
            with ThreadPoolExecutor(max_workers=1) as pool:
                second = pool.submit(tail._single, parts[1], paths[1], None, 'tail')
                lead = self._single(parts[0], paths[0], None, 'lead')
                stamps = (lead,second.result())
            audio = bytearray()
            for path in paths:
                with wave.open(str(path)) as wav:
                    if len(audio) + 2*wav.getnframes() > 60*2*self.sample_rate:
                        raise ProviderError('PROGRAM_AUDIO_TOO_LONG')
                    audio.extend(wav.readframes(wav.getnframes()))
            final = Path(tmp)/'joined.wav'
            with wave.open(str(final), 'wb') as wav:
                wav.setparams((1, 2, self.sample_rate, 0, 'NONE', 'not compressed'))
                wav.writeframes(audio)
            final.replace(output)
        if on_pcm:
            on_pcm(bytes(audio))
        from ravora.ray_v2_voice import join_plans
        return {'source':'local-aivis-pair', 'voice':self.voice, 'duration':len(audio)/(2*self.sample_rate),
                'mouth_plan':join_plans(stamps)}

    def _single(self, text, output, on_pcm, part='whole'):
        filename = Path(output).name
        match = TURN_WAV.fullmatch(filename)
        kind = 'turn' if match else 'warmup' if filename == 'ready.wav' else 'other'
        timing = {'kind': kind, 'turn_id': match[1] if match else None,
                  'chunk': int(match[2]) if match else None, 'characters': len(text),
                  'audio_query_ms': None, 'synthesis_ms': None, 'stage': 'audio_query', 'outcome': 'error'}
        if part != 'whole':
            timing['part'] = part
        start = time.perf_counter_ns()
        try:
            result = self._render(text, output, on_pcm, timing)
            timing.update(stage='complete', outcome='ok')
            return result
        except Exception as exc:
            # Only record stable codes produced by the adapter. Callback exceptions may contain private text.
            code = str(exc) if isinstance(exc, ProviderError) else ''
            timing['error'] = (code if re.fullmatch(r'LOCAL_TTS_HTTP_[0-9]{3}|LOCAL_TTS_CONNECTION_FAILED|'
                                                     r'INVALID_TTS_RESULT|TURN_CANCELLED', code)
                               else type(exc).__name__)
            raise
        finally:
            timing['total_ms'] = round((time.perf_counter_ns() - start) / 1_000_000, 3)
            TIMING_LOG.info('KANON_TTS_TIMING %s', json.dumps(timing, separators=(',', ':')))

    def _render(self, text, output, on_pcm, timing):
        aside = self.ray_v2 and self.acting == 'aside'
        params = {'speaker': self._aside_style() if aside else KANON_STYLE}
        try:
            if self.ray_v2:
                # 花音の「タスギ」「テゲンッテ」を回避。字幕・対話履歴は元の表記を維持する。
                text = text.replace('多すぎ', '多過ぎ')
                text = re.sub(r'って([、,]?)言って', r'って\1いって', text)
            raw_query = self._timed_post('/audio_query', dict(params, text=text), b'', 512 * 1024, timing)
            timing['stage'] = 'query_decode'
            query = json.loads(raw_query)
            if self.pace_factor != 1.0:
                query['speedScale'] = query.get('speedScale', 1.0) * self.pace_factor
            query['outputSamplingRate'] = 24000
            query['outputStereo'] = False
            # Only the first viewer clip needs a fast onset. Let the engine preserve
            # the phonemes and natural pauses, including those between sentences.
            if self.ray_v2:
                from ravora.ray_v2_voice import configure, pitch_down, mouth_plan
                configure(query,self.pace_factor)
                if self.acting != 'normal':
                    from ravora import ray_acting
                    ray_acting.configure(query, self.acting, self.pace_factor)
                if self.pause_deadline and getattr(self, 'quick_onset', False):
                    query['prePhonemeLength'] = min(.012, query['prePhonemeLength'])
            elif self.viewer_reply and (on_pcm is not None or timing.get('part') == 'lead'):
                padding = query.get('prePhonemeLength')
                if isinstance(padding, (int, float)) and padding > .01:
                    query['prePhonemeLength'] = .01
            limit = 60*self.sample_rate*2 + 4096
            wav = self._timed_post('/synthesis', params, json.dumps(query).encode(), limit, timing)
            plan = []
            pause = 0
            timing['stage'] = 'wav_decode'
            with wave.open(io.BytesIO(wav)) as f:
                frames = f.getnframes()
                if ((f.getframerate(), f.getnchannels(), f.getsampwidth()) != (self.sample_rate, 1, 2)
                        or not 0 < frames <= 60 * self.sample_rate):
                    raise ProviderError('INVALID_TTS_RESULT')
                pcm = f.readframes(frames)
                if len(pcm) != 2 * frames:
                    raise ProviderError('INVALID_TTS_RESULT')
            if self.ray_v2:
                import numpy as np
                timing['stage'] = 'pitch'
                started = time.perf_counter_ns()
                options = {'ratio': ray_acting.STYLES[self.acting].ratio} if self.acting != 'normal' else {}
                samples = pitch_down(np.frombuffer(pcm,dtype='<i2'), gpu=getattr(self, 'gpu_required', None) == 'ja', **options)
                frames = len(samples)
                if frames > 60*self.sample_rate:
                    raise ProviderError('PROGRAM_AUDIO_TOO_LONG')
                plan = mouth_plan(query,samples)
                if self.acting != 'normal':
                    if self.pause_deadline and (beat := ray_acting.BEATS.get(self.acting)):
                        # Skip the dramatic beat when generation already consumed the latency budget.
                        pause = round(self.sample_rate * beat) if time.monotonic() + beat <= self.pause_deadline else 0
                    try:
                        samples, plan = ray_acting.finish(samples, plan, self.acting, pause, self.close_up)
                        frames = len(samples)
                    except Exception:
                        pause = 0
                        TIMING_LOG.warning('RAY_ACTING_DSP_UNAVAILABLE')
                pcm = samples.tobytes()
                output_wav = io.BytesIO()
                with wave.open(output_wav,'wb') as f:
                    f.setparams((1,2,self.sample_rate,0,'NONE','not compressed'))
                    f.writeframes(pcm)
                wav = output_wav.getvalue()
                timing['pitch_plan_ms'] = round((time.perf_counter_ns()-started)/1_000_000,3)
        except (TypeError, ValueError, KeyError, AttributeError, EOFError, wave.Error) as exc:
            raise ProviderError('INVALID_TTS_RESULT') from exc
        timing['stage'] = 'wav_write'
        Path(output).write_bytes(wav)
        if on_pcm:
            timing['stage'] = 'pcm_callback'
            on_pcm(pcm)
        result = {'source': 'local-aivis-cuda', 'voice': self.voice, 'duration': frames / self.sample_rate,
                  'mouth_plan':plan}
        if self.ray_v2 and self.acting != 'normal':
            result.update(acting=self.acting, close_up=self.close_up, pause_ms=round(1000 * pause / self.sample_rate))
            if aside:
                result['native_whisper'] = params['speaker'] != KANON_STYLE
        return result
