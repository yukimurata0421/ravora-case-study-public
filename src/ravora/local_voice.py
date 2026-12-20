"""会話画面の日本語音声。文の区切りごとに合成し、再生済みの文を繰り返さない。"""
import asyncio
from contextlib import aclosing
import io
from pathlib import Path
import tempfile
import wave

from ravora.aivis_voice import KanonSpeech
from ravora.spoken_language import japanese_reply_parts

RATE = 24000
PACKET = RATE * 2 // 5


def resample(pcm, source):
    """花音用の 24 kHz へ帯域制限して変換する。無音を足し、末尾が先頭へ回り込むのを防ぐ。"""
    import numpy as np
    if source == RATE or not len(pcm):
        return np.asarray(pcm, dtype='<i2').tobytes()
    if source != 44100:
        raise ValueError('UNSUPPORTED_LOCAL_RATE')
    from ravora.ray_v2_voice import _smooth
    blocks = _smooth(len(pcm)//147 + 8)
    size, target = 147*blocks, 80*blocks
    spectrum = np.fft.rfft(np.asarray(pcm, dtype=np.float32), n=size)[:target//2+1]
    samples = np.fft.irfft(spectrum, n=target)[:round(len(pcm)*80/147)] * (target/size)
    return np.rint(np.clip(samples, -32768, 32767)).astype('<i2').tobytes()


async def _double_cloud_rate(packets):
    """24 kHzの代替音声だけを48 kHzに合わせる。境界をまたいで4点補間する。"""
    from array import array
    import sys

    def encode(frames):
        if sys.byteorder != 'little':
            frames.byteswap()
        return frames.tobytes()

    def pairs(samples):
        # [b, c) に原サンプルと三次補間した中点を置く。符号付き16 bitに収める。
        out = array('h')
        for a, b, c, d in zip(samples, samples[1:], samples[2:], samples[3:]):
            out.append(b)
            out.append(max(-32768, min(32767, (9*(b+c)-a-d+8)//16)))
        return encode(out)

    tail = array('h')
    async for pcm in packets:
        if not pcm or len(pcm) % 2:
            raise ValueError('INVALID_CLOUD_PCM')
        block = array('h', pcm)
        if sys.byteorder != 'little':
            block.byteswap()
        if not tail:
            tail.append(block[0])
        tail.extend(block)
        if len(tail) >= 4:
            yield pairs(tail)
            tail = tail[-3:]
    if tail:
        yield pairs(tail + tail[-1:]*2)


class KanonStream:
    """最初の一区切りができ次第送り、続きはその再生中に作る。"""
    voice = KanonSpeech.voice
    route = 'kanon'
    sample_rate = RATE

    def __init__(self, settings, speech=None):
        if speech is None:
            from ravora import ray_cuda
            speech = KanonSpeech(settings)
            speech.enable_ray_v2()
            speech.tail_socket = None
            # 応答しないエンジンを待ち続けず、代替の音声へ移る。
            speech.timeout = min(settings.timeout, 4)
            if ray_cuda.LIB.is_dir():
                speech.gpu_required = 'ja'
        self.speech = speech

    @property
    def native_acting(self):
        return callable(getattr(self.speech, 'create_styled', None))

    def with_acting(self, choice):
        # バックエンドは共有する。発話ごとの演技を共有インスタンスに書き込まない。
        from copy import copy
        voice = copy(self)
        voice._acting = choice
        return voice

    _acting = None

    def render(self, text):
        with tempfile.TemporaryDirectory(prefix='ray-voice-') as path:
            output = Path(path)/'speech.wav'
            if self._acting is not None:
                from ravora.host_reply import ACTING
                acting = self._acting()
                if acting not in ACTING:
                    raise ValueError('INVALID_LOCAL_ACTING')
                self.speech.create_styled(text, output, acting)
            else:
                self.speech.create(text, output)
            with wave.open(io.BytesIO(output.read_bytes())) as wav:
                if (wav.getnchannels(), wav.getsampwidth()) != (1, 2):
                    raise ValueError('INVALID_LOCAL_WAV')
                rate, data = wav.getframerate(), wav.readframes(wav.getnframes())
        if rate == RATE:
            return data
        import numpy as np
        return resample(np.frombuffer(data, dtype='<i2'), rate)

    async def _part(self, text):
        yield await asyncio.to_thread(self.render, text)

    async def stream(self, texts, fallback):
        """fallback(残りの文, 例外) は音声の非同期反復子を返す。読み終えた区切りは繰り返さない。"""
        packet_bytes = PACKET * self.sample_rate // RATE  # 200 ms
        texts = texts.__aiter__()
        async for text in texts:
            parts = [part for part in japanese_reply_parts(text, spoken_host=True) if part.strip()]
            for index, part in enumerate(parts):
                started = False
                try:
                    async with aclosing(self._part(part)) as chunks:
                        async for pcm in chunks:
                            if not pcm or len(pcm) % 2:
                                raise ValueError('INVALID_LOCAL_PCM')
                            started = True
                            for start in range(0, len(pcm), packet_bytes):
                                yield pcm[start:start+packet_bytes]
                    if not started:
                        raise ValueError('EMPTY_LOCAL_PCM')
                except Exception as exc:
                    if started or fallback is None:
                        # 同じ文の前半を既に渡している。文頭からの再生や誤ったACKを避ける。
                        raise
                    async def rest():
                        yield ''.join(parts[index:])
                        async for following in texts:
                            yield following
                    async with aclosing(fallback(rest(), exc)) as packets:
                        if self.sample_rate == 48000:
                            async with aclosing(_double_cloud_rate(packets)) as converted:
                                async for pcm in converted:
                                    yield pcm
                        else:
                            async for pcm in packets:
                                yield pcm
                    return


class IrodoriStream(KanonStream):
    """明示的に渡したストリーミングワーカーを使う。ワーカー指定のレートで s16le を渡す。"""
    from ravora.irodori_protocol import VOICE as voice
    route = 'irodori'
    native_acting = True

    def __init__(self, speech):
        if not callable(getattr(speech, 'stream_styled', None)):
            raise TypeError('Irodori requires a streaming worker')
        self.speech = speech
        self.sample_rate = speech.sample_rate

    async def _part(self, text):
        from ravora.host_reply import ACTING
        acting = self._acting() if self._acting is not None else 'normal'
        if acting not in ACTING:
            raise ValueError('INVALID_LOCAL_ACTING')
        async with aclosing(self.speech.stream_styled(text, acting)) as chunks:
            async for pcm in chunks:
                yield pcm
