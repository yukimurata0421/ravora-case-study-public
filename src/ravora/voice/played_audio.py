"""本人用会話の割り込み。音声の再生位置と、言い終えた合成片を別々に扱う。"""

from dataclasses import dataclass
from ravora.storage import voice_cut


@dataclass(frozen=True)
class Heard:
    text: str
    frames: int
    rate: int
    metrics: dict
    pcm: bytes

    def record(self, db, turn, key, owner, path, now):
        return voice_cut.record(self, db, turn, key, owner, path, now)


class VoicePlayout:
    """合成片の終了はTTSが決める。停止位置はAudioWorkletが消費した送出済みPCMで決める。"""

    def __init__(self, rate, pcm, reply, metrics):
        self.rate, self.pcm, self.reply, self.metrics = rate, pcm, reply, metrics
        self.parts = []
        self.sent = 0

    def heard(self, frames, fade, expected):
        if (
            type(frames) is not int
            or type(fade) is not int
            or not 0 <= fade <= self.rate // 200
            or not fade < frames <= self.sent <= len(self.pcm) // 2
            or self.metrics.get('private_input_held')
            or self.metrics.get('private_viewer_masked')
        ):
            return None
        # 減衰中の数msで境界を越えても文末まで聞いたとはみなさない。
        audible = frames - fade
        if not any(self.pcm[: audible * 2]):
            return None
        line = ''.join(self.reply)
        if not line:
            return None
        complete = expected > 0 and audible == expected
        text = ''
        end = -self.metrics.get('leading_silence_frames', 0)
        for part, count in self.parts:
            end += count
            if end > audible:
                break
            start = len(text)
            while start < len(line) and line[start].isspace():
                start += 1
            if count <= 0 or not line.startswith(part, start):
                break
            text = line[: start + len(part)]
        if complete:
            text = line
        metrics = dict(
            self.metrics,
            pcm_frames=frames,
            characters=len(text),
            interrupted_playback=int(not complete),
            playout_fade_frames=fade,
            transmitted_frames=self.sent,
        )
        return Heard(text, frames, self.rate, metrics, bytes(self.pcm[: frames * 2]))
