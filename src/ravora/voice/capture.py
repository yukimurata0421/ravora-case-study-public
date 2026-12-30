"""Recognize speech onset and hold a possible continuation."""

import asyncio
from array import array
from collections import deque


class EarlyFinish:
    """先に閉じた認識区間と、その後の音声。再発声がなければ音声は破棄する。"""

    def __init__(self, mark):
        self.mark = mark
        self.resumed = False
        self.decided = asyncio.Event()
        self.audio = asyncio.Queue()
        self.task = None

    async def frames(self):
        while (value := await self.audio.get()) is not None:
            yield value


class SpeechOnset:
    """Keep 240 ms of local PCM and require 80 ms of consecutive voiced energy."""

    def __init__(self, threshold_dbfs, *, wait_for_quiet=False, sample_rate=16000):
        samples = sample_rate // 50
        self.frame_bytes = samples * 2
        self.frame_power_threshold = samples * 32768**2 * 10 ** (threshold_dbfs / 10)
        self.history = deque(maxlen=12)
        self.pending = bytearray()
        self.voiced = 0
        self.quiet_needed = 10 if wait_for_quiet else 0
        self.texture = deque(maxlen=4)
        self.texture_threshold = samples * (32768 * 10 ** ((threshold_dbfs - 7) / 20)) ** 2

    def feed(self, data, *, visual=False):
        self.pending.extend(data)
        while len(self.pending) >= self.frame_bytes:
            frame = bytes(self.pending[: self.frame_bytes])
            del self.pending[: self.frame_bytes]
            self.history.append(frame)
            samples = array('h', frame)
            if __import__('sys').byteorder != 'little':
                samples.byteswap()
            loud = sum(x * x for x in samples) >= self.frame_power_threshold
            if visual:
                # 起動直後の低域の衝撃だけで顔が反応しないよう、4窓中2窓で差分の強さも確認。
                self.texture.append(
                    sum((b - a) ** 2 for a, b in zip(samples, samples[1:])) >= self.texture_threshold
                )
            if self.quiet_needed:
                # If STT rejected a still-open utterance, do not submit its tail as a new one.
                self.quiet_needed = 10 if loud else self.quiet_needed - 1
                if not self.quiet_needed:
                    self.history.clear()
                continue
            self.voiced = self.voiced + 1 if loud else 0
            if self.voiced >= 4 and (not visual or sum(self.texture) >= 2):
                return b''.join(self.history) + bytes(self.pending)
        return None
