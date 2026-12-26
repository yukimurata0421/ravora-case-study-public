"""開発用マイク画面の視覚的な相づち。録音・終話・合成の許可には使わない。"""
import asyncio
from array import array
from collections import deque

from ravora.host_delivery import probability, request_spelling
from ravora.host_pipeline import asks_for_reply, turn_cue


MODES = ('off', 'sound', 'standard', 'early', 'preview')
WINDOW = 320  # 16 kHz、20 ms
PAUSE_MS = 200
THINK_MS = 600


def listening_expression(value):
    """レイの表情だけを選ぶ。話者ラベルや返答生成の判断は変更しない。"""
    name = value.get('reaction')
    key = 'concern' if name == 'concerned' else name
    if key not in ('joy', 'surprise', 'concern', 'thinking'):
        return 'neutral'
    scores = value.get('scores') or {}
    if not isinstance(scores, dict) or not all(probability(v) for v in scores.values()):
        return 'neutral'
    score = scores.get(key, 0)
    other = max((scores.get(k, 0) for k in ('joy', 'surprise', 'concern', 'thinking')
                 if k != key), default=0)
    # 明るい言葉だけでは笑わない。拮抗時と信頼度不明時は聞く姿勢を維持。
    threshold, margin = (.80, .15) if key == 'joy' else (.60, .07)
    if score < threshold or round(score-other, 6) < margin:
        return 'neutral'
    return name


class ListeningFace:
    """一発話の状態だけを保持する。時刻はパケットの到着間隔によらず入力PCM上で測る。"""

    def __init__(self, mode, notify):
        self.mode = mode
        self.notify = notify
        self.tail = array('h')
        self.powers = deque(maxlen=150)
        self.position = self.run = self.voiced = 0
        self.last_voice = self.last_nod = None
        self.softened = self.paused = self.thinking = self.sealed = False
        self.latest = ''
        self.request_at = None
        self.preparing = self.proposal = None

    def _signal(self, cue, **fields):
        self.notify(dict(kind='listen_signal', cue=cue, at_ms=self.position, **fields))

    def feed(self, samples, *, speech_probability=None):
        if self.sealed:
            return
        # 自動終話が既に計算した確率だけを再利用。残響中に確率が下がるのを待たない。
        margin = 1.5
        if probability(speech_probability):
            margin = 1.3 if speech_probability >= .35 else 1.65
        if self.tail:
            self.tail.extend(samples)
            samples = self.tail
        end = len(samples) // WINDOW * WINDOW
        self.tail = samples[end:]
        for pos in range(0, end, WINDOW):
            block = samples[pos:pos+WINDOW]
            power = sum(v*v for v in block) / (WINDOW * 32768**2)
            self.position += 20
            # 低い側の分位点を使い、発話が続いても閾値が声量に追従し過ぎないようにする。
            self.powers.append(power)
            floor = sorted(self.powers)[len(self.powers)//10] if len(self.powers) >= 3 else 0
            threshold = max(10**-4.2, min(10**-3.6, 6.31*floor))
            # 背景が -36 dBFS を超えている場合にも、定常音だけを声と数えない。
            threshold = max(threshold, min(10**-2.75, margin*floor))
            if power >= threshold:
                if self.run == 0:
                    # 語尾の直後に飛び込む短い打音を新しい音節としない。
                    gap = self.position - 20 - (self.last_voice or 0)
                    self.confirm = 100 if self.last_voice and 60 <= gap < 160 else 60
                self.run += 20
            else:
                self.run = 0
            if self.run and self.run >= self.confirm:
                if self.last_voice is None or self.softened:
                    cue = 'resume' if self.softened else 'attention'
                    self.withdraw()
                    self._signal(cue)
                    self.softened = self.paused = self.thinking = False
                self.last_voice = self.position
                self.voiced += self.confirm if self.run == self.confirm else 20
            elif not self.run and self.last_voice is not None:
                self._quiet()

    def _quiet(self):
        quiet = self.position - self.last_voice
        if not self.softened and quiet >= 160:
            self.softened = True
            self._signal('soften')
        if not self.paused and quiet >= PAUSE_MS:
            self.paused = True
            # 途中の息継ぎでは目元だけ。首を動かす間隔も空ける。
            nod = self.can_nod()
            if nod:
                self.last_nod = self.position
                # 息継ぎや前のうなずきから3.2秒以内の間では、発声の累計を残す。
                self.voiced = 0
            self._signal('pause', nod=nod)
        # 発話途中の長い間も多い。直近の依頼の語尾、または録音終了を待つ。
        recent = self.request_at is not None and self.request_at >= self.last_voice - 200
        if quiet >= THINK_MS and not self.thinking and (recent or self.preparing):
            self.thinking = True
            self._signal('think')

    def transcript(self, message):
        self.latest = ' '.join(message.get('text', '').split())
        if self.preparing and not self.matches(self.preparing):
            self.withdraw()
        cue = turn_cue(self.latest)
        score = message.get('stability')
        stable = message.get('segment_final') is True or (probability(score) and score >= .8)
        ready = cue == 'request' or (cue != 'wait' and asks_for_reply(self.latest))
        self.request_at = self.position if stable and ready else None
        if not self.sealed and self.paused and not self.run:
            self._quiet()

    def can_nod(self):
        return self.voiced >= 1500 and (self.last_nod is None or self.position-self.last_nod >= 3200)

    def seal(self):
        if not self.sealed and self.last_voice is not None:
            # 手動停止では残りの無音が届かない。表示側の時計で残り時間だけ待つ。
            self._signal('seal', quiet_ms=self.position-self.last_voice, nod=self.can_nod())
        self.sealed = True

    def matches(self, text):
        return request_spelling(self.latest) == request_spelling(text)

    def preparing_reply(self, text):
        # 既存の先読みが実際に始まったときだけ。語尾が変われば次の認識で撤回する。
        if self.matches(text):
            self.preparing = text
            if self.paused and not self.sealed and not self.run:
                self._quiet()

    def preview(self, text, expression):
        if (self.mode == 'preview' and self.preparing == text
                and (self.paused or self.sealed) and self.matches(text)
                and expression in ('joy', 'surprise', 'concerned', 'thinking')):
            self.proposal = text
            self._signal('preview', expression=expression)

    def withdraw(self):
        self.preparing = None
        if self.proposal is not None:
            self.proposal = None
            self._signal('withdraw')


class FaceSender:
    """表示だけの通知。遅いブラウザーを音声処理から待たず、入力切替時に打ち切る。"""
    def __init__(self, input_id, current, send):
        self.input_id, self.current, self.send = input_id, current, send
        self.pending = deque(maxlen=8)
        self.task = None

    def __call__(self, event):
        self.pending.append(event)
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._drain())

    async def _drain(self):
        try:
            while self.pending and self.current():
                await self.send(dict(self.pending.popleft(), input_id=self.input_id))
        except (ConnectionError, OSError, RuntimeError):
            self.pending.clear()

    def stop(self):
        self.pending.clear()
        if self.task and not self.task.done():
            self.task.cancel()
