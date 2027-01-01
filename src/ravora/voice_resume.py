"""自動終話後の入力を短く保持し、再発声時だけ認識へ戻す。16 kHz mono s16le。"""
import asyncio
from array import array
from collections import deque
import re
import sys

from ravora.voice_activity import QuietSpeech


# 再生を続けてもよい日本語だけ。通常の会話で相づちに答える基準とは分離する。
PLAY_THROUGH = frozenset({
    'うん', 'うんうん', 'うんうんうん', 'はい', 'はいはい', 'ええ', 'へえ', 'へぇ',
    'へええ', 'なるほど', 'なるほどね', 'そうだね', 'そうですね', 'そっか', 'そっかそっか',
    'たしかに', '確かに', 'ほう', 'ほうほう', 'ふむ', 'ふむふむ',
})
_PREFIXES = {word[:end] for word in PLAY_THROUGH for end in range(1, len(word)+1)}
_INTERRUPTIONS = (
    '待って', 'まって', 'ちょっと待', 'あちょっと待', '止めて', 'とめて', 'やめ', '止めよう',
    'ストップ', 'キャンセル', '違う', 'ちがう', '今の', '訂正', 'やっぱり', 'でも', 'だけど', 'うんでも',
)


def _compact(text):
    if not isinstance(text, str) or len(text) > 24:
        return ''
    return re.sub(r'[\s、。,.！!]', '', text).replace('ウ', 'う').replace('ン', 'ん')


def backchannel(text):
    """「ううん」「うん、でも…」「待って」や不明は割り込み。"""
    return _compact(text) in PLAY_THROUGH


def incompatible(text):
    """追記のみの認識で、これ以上文字が増えても相づちにならない。"""
    word = _compact(text)
    return isinstance(text, str) and (len(text) > 24 or bool(word and word not in _PREFIXES))


def interruption_cue(text):
    """仮の読みで待ちを打ち切れるのは明示的な中止・訂正だけ。"""
    return _compact(text).startswith(_INTERRUPTIONS)


def repeated_interruption(previous, text):
    """書き換わる認識でも、2回続けて同じ相づち以外の語頭が聞こえた。"""
    if not incompatible(previous) or not incompatible(text):
        return False
    a, b = _compact(previous), _compact(text)
    # 短い母音や「そうです（ね）」など、相づちの途中の揺れでは止めない。
    match = re.match(r'[ぁ-ゖァ-ヶ一-龥a-zA-Z0-9]+', a)
    if not match:
        return False
    size = 2 if re.search(r'[一-龥a-zA-Z0-9]', a[:2]) else 3
    prefix = match[0][:size]
    return (len(prefix) == size and b.startswith(prefix) and prefix not in _PREFIXES
            and not any(prefix.startswith(word) for word in PLAY_THROUGH))


def cue_decided(text):
    """中止・訂正が読めた時と、その可能性がなくなった時に仮の復号を終える。"""
    word = _compact(text)
    return word.startswith(_INTERRUPTIONS) or not any(cue.startswith(word) for cue in _INTERRUPTIONS)


class ReplyProbe:
    """候補は短時間、再生中に限る。判定に失敗した場合はPCMを残して通常の再開へ。"""
    max_ms = 5000
    silence_ms = 100

    def __init__(self, decoder, offset, power, *, weak=False):
        self.create = decoder
        self.offset = offset
        self.power = power
        # 小声では語中に音量がしきい値を下回る。立ち上がりが弱い時だけ
        # 無音を長めに確認し、否定の「ううん」の長さには弱い母音も数える。
        if weak:
            self.silence_ms = 300
        self.vowel_power = power / 4 if weak else power
        self.processed = 0
        self.decode = None
        self.partial_end = None
        self.checked_cue = False
        self.quiet_only = False

    def _advance(self, chunk, ended, check_cue):
        if self.decode is None:
            self.decode = self.create()
            if self.silence_ms == 300:
                monitor = getattr(self.decode, 'monitor_weak', None)
                if callable(monitor):
                    monitor()
        text = self.decode(chunk, ended)
        if not text and check_cue:
            guess = getattr(self.decode, 'interruption_hint', None)
            if callable(guess):
                hint = guess()
                # 仮の「うん」は採用しない。「ううん」「うん、でも」の途中かもしれない。
                if interruption_cue(hint):
                    return hint
        return text

    async def decide(self, pcm):
        if len(pcm)-self.offset > self.max_ms * 32:
            return False
        samples = array('h', pcm[-self.silence_ms*32:])
        if sys.byteorder != 'little':
            samples.byteswap()
        levels = [sum(n*n for n in samples[i:i+320]) for i in range(0, len(samples), 320)]
        ended = len(pcm)-self.offset >= self.silence_ms*32 and max(levels, default=0) < self.power
        # 「うん・うん」の境目に弱い母音が残る場合、20 msの切り方で
        # 2語目が孤立する。無音の余裕が6 dBに満たなければ1枠だけ延ばす。
        if ended and self.silence_ms == 100 and max(levels) >= self.power / 4:
            previous = array('h', pcm[-120*32:-100*32])
            if sys.byteorder != 'little':
                previous.byteswap()
            ended = len(pcm)-self.offset >= 120*32 and sum(n*n for n in previous) < self.power
        if self.partial_end is not None:
            if ended:
                # 「そうです・ね」のような語中の間だけ、最大2チャンク待つ。
                return None if len(pcm)-self.partial_end < 160*32 else False
            self.partial_end = None
        if not ended and len(pcm)-self.processed < 2560:
            return None
        data = bytes(pcm[self.processed:])
        self.processed = len(pcm)
        # 検出前の音声を除いて160 ms以降に一度だけ。明瞭な声で100 msの
        # 無音を確認し始めていたら、追加の推論が確定を遅らせるので省く。
        check_cue = False
        if not self.checked_cue and (ended or len(pcm) - self.offset >= 160 * 32):
            self.checked_cue = True
            check_cue = not ended and (
                self.silence_ms > 100 or sum(n*n for n in samples[-320:]) >= self.power)
        try:
            text = await asyncio.wait_for(asyncio.to_thread(self._advance, data, ended, check_cue), .24)
        except Exception:
            return False
        if getattr(self.decode, 'awaiting_evidence', False) is True:
            return None
        if ended:
            # 再生中に小さな音でVADだけが反応した場合。無音確認後、認識器が
            # 全区間で声量も文字もなかったことを確認できた時だけ再生を続ける。
            quiet = getattr(self.decode, 'quiet_only', None)
            if not text and self.silence_ms == 300 and callable(quiet) and quiet() is True:
                self.quiet_only = True
                return True
            if not backchannel(text) and _compact(text) in _PREFIXES:
                self.partial_end = len(pcm)
                return None
            if _compact(text) == 'うん':
                # 伸びた「ううん」が「うん」に縮まる場合がある。長い単独音は聞き直す。
                audio = array('h', pcm)
                if sys.byteorder != 'little':
                    audio.byteswap()
                voiced_ms = sum(sum(n*n for n in audio[i:i+320]) >= self.vowel_power
                                for i in range(0, len(audio), 320)) * 20
                if voiced_ms > 280:
                    return False
            return backchannel(text)
        # 接頭辞は確定待ち。候補から外れたら無音を待たずに元の音声ごと戻す。
        if incompatible(text):
            return False
        if not text and len(pcm)-self.offset >= 800*32:
            return False
        return None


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
        self.playing = False
        self.probe = None
        self.clear = asyncio.Event()
        self.clear.set()

    def check_reply(self, decoder):
        # 再発声が立ち上がった直近120 msのピークと開始しきい値の差が20 dB未満。
        weak = max(self.recent, default=0) < self.power * 100
        self.probe = ReplyProbe(decoder, len(self.history)*self.frame_size, self.power, weak=weak)

    def resolve(self, acknowledged):
        self.position += (len(self.continuation) - self.probe.offset) / 32
        self.probe = None
        if acknowledged:
            self.continuation.clear()
            self.recent.clear()
            self.history.clear()
            self.vad = QuietSpeech()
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
