"""発話開始、途切れと途中認識、上限のあるPCMキュー。"""

import asyncio
import math
import sys
from array import array
from collections import deque
from dataclasses import dataclass, field

from ravora.adapters.errors import EdgeError


class PhrasePause:
    """単一の発話内で無音を検出する。文字列の確定や音声の切断は行わない。"""

    def __init__(self, minimum_ms=200):
        self.minimum_ms = minimum_ms
        self.voice = deque()
        self.active = False
        self.count = self.resumed = 0
        self.first_ms = None
        self.before_burst = None
        self.burst_start = None

    def feed(self, end_ms, voiced, duration_ms):
        if voiced:
            if self.active:
                self.before_burst = self.voice[-1][0]
                self.burst_start = end_ms - duration_ms
                self.resumed += 1
                self.active = False
            if self.before_burst is not None and end_ms - self.burst_start >= 80:
                self.before_burst = self.burst_start = None
            self.voice.append((end_ms, duration_ms))
            while self.voice[0][0] <= end_ms - 200:
                self.voice.popleft()
        elif (
            self.voice
            and not self.active
            and end_ms - self.voice[-1][0] >= self.minimum_ms
            and sum(duration for _, duration in self.voice) >= 60
        ):
            # 直前の200msに60ms以上の声。単発の打音では区切らない。
            self.active = True
            self.count += 1
            if self.first_ms is None:
                self.first_ms = end_ms


@dataclass
class StreamingTranscript:
    """同じストリームの確定区間だけを追記。途中結果は毎回、末尾ごと差し替える。"""

    segments: list[str] = field(default_factory=list)

    @property
    def final(self):
        return ' '.join(self.segments)

    def update(self, results):
        before = len(self.segments)
        tail = []
        stability = []
        for result in results:
            if not result.alternatives:
                continue
            value = result.alternatives[0].transcript.strip()
            if not value:
                continue
            if result.is_final:
                self.segments.append(value)
            else:
                tail.append(value)
                stability.append(float(getattr(result, 'stability', 0) or 0))
        if not tail and len(self.segments) == before:
            return None
        fixed = self.final
        text = ' '.join([fixed, *tail]).strip()
        # 安定度は未確定部分の最小値。未指定の 0 を高信頼扱いしない。
        return dict(
            kind='stt_partial',
            text=text,
            final_chars=len(fixed),
            stability=min(stability) if stability and min(stability) > 0 else None,
            segment_final=not tail,
        )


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
        self.threshold_dbfs = threshold_dbfs
        self.frames = self.peak = self.streak = 0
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
            if sys.byteorder != 'little':
                samples.byteswap()
            power = sum(x * x for x in samples)
            self.frames += 1
            self.peak = max(self.peak, power)
            loud = power >= self.frame_power_threshold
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
            self.streak = max(self.streak, self.voiced)
            if self.voiced >= 4 and (not visual or sum(self.texture) >= 2):
                return b''.join(self.history) + bytes(self.pending)
        return None

    def observe(self, flow):
        """録音開始待ちの診断。入力された窓数と最大音量、連続した有声窓の最長値だけ。"""
        if flow:
            rms = 10 * math.log10(max(1, self.peak) / (self.frame_bytes // 2 * 32768**2))
            flow.mark('onset', self.frames * 20, round(rms, 1) if self.frames else -120, self.streak * 20)
            flow.mark('onset_limit', self.threshold_dbfs, 80, self.quiet_needed * 20)


class InputFrames:
    """消費前の短い断片だけを最大100msに束ね、再開時の20ms送信に対応する。"""

    def __init__(self, buffered_bytes=0):
        self.capacity = 16 + (buffered_bytes + 3199) // 3200
        self.pending = asyncio.Queue(maxsize=self.capacity + 1)  # 終端用に1枠
        self.tail = None
        self.space = asyncio.Event()

    async def wait_for_space(self, data):
        """ブラウザからまとめて届いた音の滞留を最大0.5秒だけ待つ。枠や終端用の予約を増やさない。"""
        if self.pending.qsize() < self.capacity or (
            self.tail is not None and len(self.tail) + len(data) <= 3200
        ):
            return
        self.space.clear()
        try:
            await asyncio.wait_for(self.space.wait(), 0.5)
        except TimeoutError:
            raise EdgeError('INPUT_BACKPRESSURE_LIMIT') from None

    def put_nowait(self, data):
        if data is None:
            self.pending.put_nowait(None)
            self.tail = None
            return
        if self.tail is not None and len(self.tail) + len(data) <= 3200:
            self.tail.extend(data)
            return
        if self.pending.qsize() >= self.capacity:
            raise asyncio.QueueFull
        self.tail = bytearray(data) if len(data) < 3200 else None
        self.pending.put_nowait(self.tail if self.tail is not None else data)

    async def get(self):
        item = await self.pending.get()
        self.space.set()
        if item is self.tail:
            self.tail = None
        return bytes(item) if isinstance(item, bytearray) else item
