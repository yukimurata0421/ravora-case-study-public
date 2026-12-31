"""Exercise the offline console and decode both tracks of a temporary MP4."""
from array import array
import asyncio
from contextlib import asynccontextmanager
import json
import math
import os
from pathlib import Path
import subprocess
import tempfile
from unittest.mock import patch

from ravora.case_study import offline_settings
from ravora.conversation import MemoryStore
from ravora.fast_voice_server import FastVoiceServer
from ravora.voice_evaluation import EvaluationConfig, VoiceEvaluation


class TestMicrophone:
    offset = 0

    async def read(self, size):
        return await self.readexactly(min(640, size))

    async def readexactly(self, size):
        await asyncio.sleep(size / 32000)
        start = self.offset
        self.offset += size // 2
        return array('h', (round(4800 * math.sin(2 * math.pi * 440 * i / 16000))
                           for i in range(start, self.offset))).tobytes()


@asynccontextmanager
async def open_fixture(device):
    assert device == 'Test,0'
    yield TestMicrophone()


def decode(path):
    tracks = json.loads(subprocess.check_output([
        'ffprobe', '-v', 'error', '-show_streams', '-of', 'json', path]))['streams']
    video, audio = tracks
    assert (video['codec_name'], video['width'], video['height'], video['r_frame_rate']) == (
        'h264', 1280, 720, '24/1')
    assert (audio['codec_name'], audio['sample_rate'], audio['channels']) == ('aac', '48000', 2)
    assert abs(float(video['duration']) - float(audio['duration'])) < .05
    samples = array('h', subprocess.check_output([
        'ffmpeg', '-v', 'error', '-i', path, '-vn', '-ar', '48000', '-ac', '1', '-f', 's16le', 'pipe:1']))
    # The host emits 440 Hz, the public console replies at 220 Hz.
    # Project onto each known tone. Counting crossings in an onset window
    # would misclassify 50 ms of 440 Hz followed by silence as 220 Hz.
    basis = {hz: [complex(math.cos(2*math.pi*hz*i/48000), math.sin(2*math.pi*hz*i/48000))
                  for i in range(4800)] for hz in (440, 220)}
    tones = []
    for i in range(0, len(samples) - 4799, 4800):
        block = samples[i:i+4800]
        levels = {hz: 2 * abs(sum(x*y for x, y in zip(block, ref))) / len(block)
                  for hz, ref in basis.items()}
        strongest = max(levels, key=levels.get)
        if levels[strongest] >= 750:
            tones.append(strongest)
    assert tones.count(440) >= 5 and tones.count(220) >= 2 and tones == sorted(tones, reverse=True), tones
    print('MP4 verified: H.264 720p24, AAC stereo 48 kHz, host input followed by browser output.')


async def exercise(root):
    store = MemoryStore(root/'db.sqlite3')
    evaluation = VoiceEvaluation(root/'evaluation', EvaluationConfig(), mode='mock')
    server = FastVoiceServer(offline_settings(), store, root, mode='mock',
                             default_input='dell', dell_device='Test,0', evaluation=evaluation)
    await server.start()
    try:
        process = await asyncio.create_subprocess_exec(
            os.environ.get('NODE', 'node'), str(Path(__file__).with_suffix('.cjs')),
            str(root/'example.mp4'), stdin=asyncio.subprocess.PIPE)
        await process.communicate((server.origin + '/#token=' + server.secret).encode())
        assert process.returncode == 0
        assert not server.movie_busy and not evaluation.errors
        decode(root/'example.mp4')
    finally:
        await server.close()


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as folder, patch('ravora.fast_voice.open_microphone', open_fixture):
        asyncio.run(exercise(Path(folder)))
