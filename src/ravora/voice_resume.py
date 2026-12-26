"""自動終話後の入力を短く保持し、再発声時だけ認識へ戻す。16 kHz mono s16le。"""
import asyncio
from array import array
from collections import deque
import sys

from ravora.voice_activity import QuietSpeech


class ReplyMonitor:
    """無音の間にSTTを延長しない。声の立ち上がりでは最初の送出を保留する。"""
    frame_size = 640  # 20 ms

    def __init__(self, threshold_dbfs):
        self.power = 320 * 32768**2 * 10**(threshold_dbfs / 10)
        self.vad = QuietSpeech()
        self.history = deque(maxlen=18)
        self.pending = bytearray()
        self.recent = deque(maxlen=6)
        self.continuation = bytearray()
        self.position = 0
        self.clear = asyncio.Event()
        self.clear.set()

    def feed(self, data):
        if self.continuation:
            self.continuation.extend(data)
            return
        self.pending.extend(data)
        while len(self.pending) >= self.frame_size:
            block = bytes(self.pending[:self.frame_size])
            del self.pending[:self.frame_size]
            self.history.append(block)
            samples = array('h', block)
            if sys.byteorder != 'little':
                samples.byteswap()
            self.position += 20
            power = sum(x*x for x in samples)
            loud = power >= self.power
            active = self.vad.observe(samples, power, self.position, self.position, loud)
            speech = self.vad.model is not None and self.vad.probability >= .35
            # 低音の衝撃、単発の打鍵、白色雑音は再開に使わない。
            crossings = sum((a < 0) != (b < 0) for a, b in zip(samples, samples[1:]))
            voiced = active and (speech or (loud and 2 <= crossings < 112))
            self.recent.append(power if voiced else 0)
            powers = [p for p in self.recent if p]
            if voiced and len(powers) >= 4:
                # 音量だけではファン・ハムを人声と区別できない。VADが使えない
                # 環境でも強さの変化が3 dB未満の定常音には反応しない。
                if not (speech or (self.vad.model is None and max(powers) >= 2*min(powers))):
                    self.clear.set()
                    continue
                self.clear.clear()
                self.continuation.extend(b''.join(self.history))
                self.continuation.extend(self.pending)
                self.pending.clear()
                return
            if voiced:
                self.clear.clear()
            elif not any(tuple(self.recent)[-2:]):
                self.clear.set()
