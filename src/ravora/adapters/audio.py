"""16ビット・モノラルPCMの入出力。"""

import io
import wave

from ravora.adapters.errors import EdgeError as EdgeError


def pcm_wave(data, rate):
    out = io.BytesIO()
    with wave.open(out, 'wb') as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(rate)
        audio.writeframes(data)
    return out.getvalue()


def wave_pcm(data, rate=24000):
    with wave.open(io.BytesIO(data)) as audio:
        if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) != (1, 2, rate):
            raise EdgeError('INVALID_PCM_WAV')
        count = audio.getnframes()
        pcm = audio.readframes(count)
        if len(pcm) != count * 2:
            raise EdgeError('TRUNCATED_PCM_WAV')
        return pcm
