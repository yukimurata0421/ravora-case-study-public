"""日本語Nano。直近の表示、区切りまでの全文、終話確定を混同しない。"""
from ravora import voice_trace
import asyncio
import re
from array import array
from dataclasses import dataclass
from threading import Event
import sys
import time

from ravora.adapters.errors import EdgeError
from ravora.voice.name_correction import (
    name_edits as _name_edits,
    owner_final,
    owner_terms as owner_terms,
    normalize_message as _normalize_message,
    rename as _rename,
)
from ravora.voice_activity import SAME_BURST_MS
from ravora.voice_resume import interruption_cue, repeated_interruption


_MS = 32  # 16 kHz mono s16le
_BLOCK = 16000 * _MS
_WINDOW = 1200 * _MS
_DEFAULT_STEP_MS = 100
_PAUSE = 120 * _MS
_PROBE = 60 * _MS
_SEAL = 6000 * _MS


def _step_ms(value):
    if type(value) is not int or value not in (40, 60, 80, 100):
        raise ValueError('NANO_INVALID_STEP_MS')
    return value


def _below_voice(pcm, limit_db):
    """20 msごとの上限。端の短いフレームも全て調べる。"""
    if not pcm or len(pcm) % 2:
        return False
    import numpy as np
    samples = np.frombuffer(pcm, '<i2').astype(np.float64)
    full = len(samples) // 320 * 320
    limit = 32768**2 * 10**(limit_db / 10)
    return ((not full or np.mean(samples[:full].reshape(-1, 320)**2, axis=1).max() < limit)
            and (full == len(samples) or np.mean(samples[full:]**2) < limit))


def _quiet_boundary(pcm, through):
    """前後120 msのどの10 msにも声量の立ち上がりがないかを確認する。"""
    if through < _PAUSE or len(pcm) < through + _PAUSE or through % 2:
        return False
    import numpy as np
    signal = np.frombuffer(pcm, '<i2', count=_PAUSE, offset=through - _PAUSE)
    power = np.mean(signal.astype(np.float64).reshape(-1, 160) ** 2, axis=1)
    return power.max() < (32768 * .01) ** 2 and power.mean() < (32768 * .006) ** 2


def _boundary(pcm, start):
    """16秒ごとに10.4〜14秒の範囲で静かな240msの中央を選ぶ。"""
    import numpy as np
    audio = np.frombuffer(pcm, dtype='<i2', count=_BLOCK // 2, offset=start)
    power = np.mean(audio.astype(np.float64).reshape(-1, 160) ** 2, axis=1)
    smoothed = np.convolve(power, np.ones(24) / 24, 'same')
    frame = 1040 + int(smoothed[1040:1400].argmin())
    return start + frame * 10 * _MS


class _Reply:
    """再生中は別に判定。相づちとしての採用は必ず発声終了まで待つ。"""
    def __init__(self, engine):
        self.engine = engine
        self.pcm = bytearray()
        self.seen = 0
        self.previous = ''
        self.heard_text = False
        self.check_weak = self.awaiting_evidence = False

    def monitor_weak(self):
        self.check_weak = True

    def quiet_only(self):
        # 再生中の確認に限る。途中で一度でも言葉が出た場合は通常の再開へ。
        return not self.heard_text and _below_voice(self.pcm, -44)

    def _wait_for_evidence(self):
        # 微弱な音だけの場合、短窓のパディングで文字が出ることがある。
        # 音量が上がれば即座に通常判定へ。小声も捨てず、実音でまとめて検査する。
        return not self.seen and len(self.pcm) < 1600 * _MS and _below_voice(self.pcm, -44)

    def __call__(self, chunk, ended):
        self.pcm.extend(chunk)
        self.awaiting_evidence = self.check_weak and self._wait_for_evidence()
        if self.awaiting_evidence:
            return ''
        if not ended and len(self.pcm) - self.seen < 160 * _MS:
            return ''
        self.seen = len(self.pcm)
        text = self.engine.decode(bytes(self.pcm), rolling=True)
        self.heard_text |= bool(text.strip())
        previous, self.previous = self.previous, text
        return text if ended or interruption_cue(text) or repeated_interruption(previous, text) else ''


class _Superseded(Event):
    """発声再開と、後続音まで含む新しい全文の復号が可能になった時点を区別。"""
    def __init__(self):
        super().__init__()
        self.replacement = Event()


@dataclass
class _Work:
    kind: str
    through: int
    result: asyncio.Task
    superseded: Event | None = None
    resumed_through: int = 0


class _Overlap:
    """1発話の仮説。位置が連続し、同じ文字が2回読めた範囲だけを取り出す。

    through はPCMの末尾（バイト位置）。全文を読み直すと必ずそちらを優先する。
    この状態は確定済みの prefix や endpoint から独立し、録音には書き戻さない。
    """
    def __init__(self):
        self.text = self.stable = ''
        self.through = self.seen = self.matches = 0
        self.base = ''
        self.repeated = False
        self.base_end = 0

    def anchor(self, text, through):
        self.base = text.rstrip('。、？！!? ')
        self.base_end = through
        self.text = text
        self.through = self.seen = through
        self.stable = ''
        self.matches = 0
        self.repeated = False

    def update(self, fragment, through):
        if through <= self.seen:
            return
        self.seen = through
        self.repeated = False
        current = fragment.strip()
        prev = self.text
        if not current or len(current) > 1000 or '�' in current:
            self.stable, self.matches = '', 0
            return
        if through <= _WINDOW:
            # マイク入力の先頭を含む窓では、修正された冒頭もそのまま反映する。
            joined = current
            self.base, self.base_end = prev.rstrip('。、？！!? '), self.through
        else:
            joined = self._join(prev, current) if through - self.through < _WINDOW else ''
        if not joined or len(joined) > 1000:
            # 次の窓が同じ音を含む間だけ、直前に読めた接続位置を残す。
            self.stable, self.matches = '', 0
            return
        end = 0
        for a, b in zip(prev, joined):
            if a != b:
                break
            end += 1
        self.repeated = (prev.rstrip('。、？！!? ') == joined.rstrip('。、？！!? ')
                         and through - self.through <= 300 * _MS)
        self.matches = self.matches + 1 if end >= max(4, len(prev) - 3) else 0
        # 前回と今回の両方で一致し続けた接頭辞だけ、次の短窓の基準にできる。
        # 先頭からつながっていない窓や、間隔が広がった部分からは延長しない。
        if (through > _WINDOW and self.base and self.stable.startswith(self.base)
                and joined.startswith(self.stable) and self.matches >= 2
                and 0 < self.through - self.base_end < _WINDOW
                and through - self.through <= 300 * _MS):
            self.base, self.base_end = self.stable, self.through
        self.stable = joined[:end].rstrip('。、？！!? ')
        self.text, self.through = joined, through

    @staticmethod
    def _join(prev, current):
        # 認識のずれを許すのは語尾のみ。短い一致や同じ語の反復からは接続しない。
        prior = prev.rstrip('。、？！!? ')
        word = current.rstrip('。、？！!? ')
        if len(word) < 3 or len(prior) < 3:
            return ''
        for trim in range(min(3, len(prior) - 2)):
            base = prior[:len(prior)-trim]
            for size in range(min(len(word), len(base), 48), 2, -1):
                overlap = word[:size]
                if not base.endswith(overlap):
                    continue
                if (len(set(overlap)) < 2 or base[-48:].find(overlap) != len(base[-48:]) - size
                        or word.rfind(overlap) or (trim and size < 5)):
                    return ''
                return base[:-size] + current
        return ''

    def supported(self):
        # 先頭から切れ目なく照合でき、結びを2回続けて同じように読めた場合のみ。
        body = self.text.rstrip('。、？！!? ')
        return (self.matches >= 2 and self.repeated and self.stable == body and len(self.base) >= 4
                and 0 < self.through - self.base_end < _WINDOW and body.startswith(self.base))

    def recent(self, through):
        # 認識器が遅れても、離れた音声位置を補ってつないだことにしない。
        return (self.matches > 0 and 0 <= through - self.through <= 300 * _MS
                and len(self.stable) >= 6 and len(self.text) - len(self.stable) <= 5)


class _Utterance:
    """一入力につき実行中の復号は1件。短窓が遅いときに次の窓を積まない。"""
    def __init__(self, engine, endpoint, emit, usage, *, step_ms=_DEFAULT_STEP_MS):
        self.step = _step_ms(step_ms) * _MS
        self._preview_gap = getattr(engine, 'owner_preview_gap', None)
        self._last_preview = 0
        self.engine = engine
        self.endpoint = endpoint
        self.emit = emit
        self.usage = usage
        self.pcm = bytearray()
        self.start = self.tick = 0
        self.verified = getattr(engine, 'verified_prefix', False) is True
        self.origin, self.segment = None, None
        self.prefix = self.window = ''
        self.work = self.candidate = self.deferred = None
        self.tried = -1
        self.last_impulse = 0
        self.overlap = _Overlap()
        # 途中窓の断片をそのまま応答文脈にしない。検証済み区間は従来と共有。
        self.incremental = (getattr(endpoint, 'incremental', False) is True
                            and not getattr(endpoint, 'prefix', ''))
        self.preview_sent = False
        self.final_only = False
        self.pause_origin = None
        self.recheck_text = None
        self.recheck_same_safe = False
        self.empty_snapshot = self.verified_tail = None
        self.probed_through = 0
        self.refresh_through = 0
        self.agreed = 0
        self.extended_from = None

    @property
    def speech(self):
        return round((self.endpoint.last_loud_ms or 0) * _MS)

    def waiting(self):
        quiet = self.endpoint.quiet_speech
        return quiet is not None and quiet.waiting(len(self.pcm) / _MS)

    def snapshot_waiting(self):
        quiet = self.endpoint.quiet_speech
        check = getattr(quiet, 'snapshot_waiting', None)
        return check(len(self.pcm) / _MS) if check else self.waiting()

    def _unvoiced_tail(self, through=None):
        """音量の大きな打音も含め、区切り以後に声の可能性があるときは保留する。"""
        q = self.endpoint.quiet_speech
        return bool(getattr(self.endpoint, 'owner_pause', False) and getattr(q, 'model', None)
                    and getattr(q, 'vad_through_ms', 0) * _MS >= len(self.pcm)
                    and (through is None or q.last_possible_voice_ms * _MS <= through)
                    and (q.last_possible_voice_ms * _MS <= self.start
                         or (getattr(q, 'ambiguous_after', None) and q.ambiguous_after(self.start / _MS)))
                    and getattr(q, 'last_speech_evidence_ms', 0) * _MS <= self.start
                    and len(self.pcm) - self.speech >= 320 * _MS and not self.snapshot_waiting())

    def can_probe(self):
        # VADが動作している場合だけ、次の100 ms窓を全文の復号に振り替える。
        # 結果の開示・自動終話・音声の送出条件はそれぞれ別に判定する。
        detector = self.endpoint.quiet_speech
        # 長い区間は前後120 msの無音を満たしてから固定する。早過ぎる位置で
        # 切ると、話が続いたときにそれまでの長い区間を毎回復号し直す。
        early = (len(self.pcm) - self.start < _SEAL and self.speech >= 1000 * _MS
                 and getattr(detector, 'model', None) is not None)
        threshold = _PROBE if early else _PAUSE
        # 分割点には使わない短い区間だけ、VADの処理済み位置を確認して
        # 全文復号を1パケット早く始める。長文を固定する120 msは変えない。
        if (early and self.step == 60 * _MS and self.verified and getattr(self.endpoint, 'owner_b3', False)
                and self.start == 0 and self.last_impulse <= self.speech and not self.snapshot_waiting()
                and detector.vad_through_ms * _MS >= self.speech
                and (detector.probability < .05
                     # 発声末が明確なら、VAD確率の減衰を待たず端末内の照合だけ始める。
                     # PCMの無音・全文照合・追加の発声による破棄は送信側で従来どおり検査。
                     or (getattr(self.endpoint, 'last_loud_speech', False)
                         and getattr(self.endpoint, 'owner_pause', False)
                         and detector.vad_through_ms * _MS >= len(self.pcm)
                         and detector.probability >= .35))):
            threshold = 40 * _MS
        # 同じ発話の先頭から切れずに読めた場合は、全文照合をGPUの空き次第始める。
        # 弱音の再検査、候補の解放、終話判断は早めない。
        if (self.incremental and self.speech >= 1000 * _MS and getattr(detector, 'model', None) is not None
                and self.overlap.recent(len(self.pcm)) and self.last_impulse <= self.overlap.through):
            threshold = 40 * _MS
        return len(self.pcm) - self.speech >= threshold

    def resumed(self, through, full):
        # 新しい音が入ったら認識結果は再確認。前後が静かな区切りでだけ、全文復号済みの
        # 音声を次の区間の手前までとする。表示用の短窓は連結しない。
        self.usage['superseded'] += 1
        if (through - self.start >= _SEAL and full and len(full) <= 1000
                and self.speech >= through + _PAUSE and _quiet_boundary(self.pcm, through)):
            # 文中の無音で分割した直前の一つだけ。固定長ブロックとは区別する。
            self.pause_origin = self.start, self.prefix
            self.prefix = full
            self.start = through
            self.usage['blocks'] += 1
            self.usage['pause_blocks'] += 1

    def feed(self, packet, observe):
        self.pcm.extend(packet)
        if observe:
            samples = array('h', packet)
            if sys.byteorder != 'little':
                samples.byteswap()
            self.endpoint.observe_samples(len(self.pcm) / _MS, samples, sum(x*x for x in samples))
        if (self.work and self.work.superseded is not None and not self.work.resumed_through
                and self.work.through < (speech := self.speech) <= len(self.pcm)):
            # マイクの発声位置は復号完了までに受信済みPCMより先に進み得る。
            # 取り消した時点で実際に受信していた続きの位置を、この復号だけに残す。
            self.work.resumed_through = speech
            self.work.superseded.set()
        # 打音か弱い語尾かを調べている間に、保持した結果より後で新しい音が
        # 立ち上がった。以前の語尾で固定せず、追加分を含めて復号する。
        quiet = self.endpoint.quiet_speech
        burst = getattr(quiet, 'burst_last', None) or getattr(quiet, 'last_impulse_ms', None)
        if burst:
            self.last_impulse = max(self.last_impulse, round(burst * _MS))
        if (self.work and self.work.kind == 'snapshot' and self.work.superseded is not None
                and self.work.through < self.speech <= len(self.pcm)
                and self.last_impulse <= self.speech and self.can_probe() and not self.snapshot_waiting()):
            # 分割点に使えない古い候補だけ。直後の短い無音で、後続音込みの
            # 全文を先に処理できる。窓・分割位置・確定処理は途中で切らない。
            self.work.superseded.replacement.set()
        pending = self.deferred or self.candidate
        if pending and self.last_impulse > pending[0]:
            self.candidate = self.deferred = None
            self.tried = -1
            self.usage['superseded'] += 1
        if self.deferred and self.speech > self.deferred[0]:
            self.usage['superseded'] += 1
            self.deferred = None
        if self.candidate and self.speech > self.candidate[0]:
            self.resumed(*self.candidate)
            self.candidate = None
        tick = len(self.pcm) // self.step
        if tick > self.tick:
            if self.work and self.speech and len(self.pcm) - self.speech < _PAUSE:
                self.usage['busy_ticks'] += tick - self.tick
                voice_trace.mark('stt_busy', len(self.pcm)/_MS, tick-self.tick)
            self.tick = tick
            if not self.work:
                self.schedule(False)
        elif (not self.work and self.speech > max(0, self.tried) and self.can_probe()):
            # 語尾が静かになれば、次の表示用の区切りは待たない。
            # 訂正や弱音の再確認は通常の候補と同じ経路で行う。
            self.schedule(False)

    def _refresh_prefix_due(self, size):
        """本人用の連続発声で、表示窓を先頭からの照合に置き換えられるか。"""
        return (
            self.step == 60 * _MS
            and self.incremental
            and self.verified
            and (not self.start or (self.start >= _SEAL and self.prefix))
            and getattr(self.endpoint, 'owner_b3', False)
            and getattr(self.endpoint, 'owner_pause', False)
            and getattr(self.engine, 'prefix_window', False) is True
            and getattr(self.engine, 'fixed_frames', None) == 801
            and 2000 * _MS <= size - self.start <= 7800 * _MS
            and size - self.refresh_through >= _WINDOW
            and self.speech == size
            and getattr(self.endpoint, 'last_loud_speech', False)
            and (
                (self.start and self.start != self.origin)
                or (self.segment is not None and len(self.segment.beginning) < 64)
            )
        )

    def schedule(self, ended):
        size = len(self.pcm)
        if self.work or self.deferred or (self.candidate and not (ended and self.waiting())):
            return
        if (self.verified_tail and ended and self.pause_origin and size - self.pause_origin[0] <= _BLOCK
                and self.verified_tail[0] >= max(self.speech, self.last_impulse)
                and self._unvoiced_tail(self.verified_tail[0]) and not self.waiting()):
            # 追加分がすべて無音のときだけ、入力終了時に再照合結果を取り出す。
            self.candidate = self.verified_tail
            self.usage['nonvoice_recheck'] = self.usage['pause_recheck'] = 1
            self.usage['prechecked_tail'] = 1
            return
        if size - self.start >= _BLOCK and (not ended or size - self.start > 35000 * _MS):
            self.submit('block', self.start, _boundary(self.pcm, self.start))
        elif ended:
            self.submit('final', self.start, size)
        elif not self.final_only and self.start < self.speech <= size:
            # 最初の打音に対する照合を、その後の別の音には流用しない。
            # 新しい区間も空なら長い無音の間に限ってもう一度。連続して回さない。
            newest = max(self.last_impulse, self.speech)
            if (self.empty_snapshot and self.pause_origin and self.usage.get('tail_probe', 0) < 2
                    and self.probed_through < newest <= self.empty_snapshot
                    and (not self.probed_through or size - newest >= 640 * _MS)
                    and size - self.pause_origin[0] <= _BLOCK and self._unvoiced_tail()):
                self.probed_through = size
                self.usage['tail_probe'] = self.usage.get('tail_probe', 0) + 1
                self.submit('rejoin', self.pause_origin[0], size)
                return
            if self.can_probe():
                # 弱い語尾を判定中でも端末内で復号できる。外へ渡す直前に再検査する。
                if self.speech > self.tried:
                    # 一続きの打音を取り込み中にGPUへ渡すと、直後に範囲外となり
                    # 全文を二度復号する。最後の音まで入力してから仮案を作る。
                    burst = getattr(self.endpoint.quiet_speech, 'burst_last', None)
                    if burst is not None and size / _MS - burst <= SAME_BURST_MS:
                        return
                    self.usage['probes'] += int(size - self.speech < _PAUSE)
                    self.tried = self.speech
                    if (self.incremental and self.overlap.recent(size)
                            and size - self.speech < (_PROBE if size - self.start < _SEAL else _PAUSE)):
                        self.usage['overlap_early'] = self.usage.get('overlap_early', 0) + 1
                    self.submit('snapshot', self.start, size)
            elif (self.incremental and getattr(self.endpoint, 'owner_pause', False)
                  and self.verified and size > self.speech and self.speech >= 320 * _MS):
                # 無音に入ったときは20〜100ms後の全文照合にGPUを空ける。
                # 再び声が来れば次の窓を通常通り処理する。
                return
            elif size >= self.step:
                # 連続発声中の表示用だけ。音声取り込み・語尾・全文・割り込みは間引かない。
                if self._preview_gap is not None:
                    if size - self._last_preview < self._preview_gap() * _MS:
                        self.usage['paced_windows'] = self.usage.get('paced_windows', 0) + 1
                        return
                    self._last_preview = size
                # 連続して発声中の窓だけを先頭からの照合に振り替える。
                # 同じGPUに別の仕事を積まない。末尾が静かになればsnapshotを優先。
                if self._refresh_prefix_due(size):
                    self.refresh_through = size
                    self.submit('window', self.start, size)
                else:
                    self.submit('window', max(0, size - _WINDOW), size)

    def submit(self, kind, start, through):
        if (kind in ('snapshot', 'final') and self.incremental and self.pause_origin is not None
                and getattr(self.endpoint, 'owner_pause', False) and start == self.start
                and through - self.pause_origin[0] <= _BLOCK and _below_voice(self.pcm[start:through], -44)):
            # 声の立ち上がりだけで結合を決めず、再開後の区間を復号する時に再判定。
            # 弱音のみなら空や架空の追記を避けるため、前の候補を捨てて全区間を照合する。
            self.start, self.prefix = self.pause_origin
            start = self.start
            self.pause_origin = self.segment = self.origin = self.extended_from = None
            self.usage['weak_rejoin'] = self.usage.get('weak_rejoin', 0) + 1
        data = bytes(self.pcm[start:through])
        extra = {}
        # 区切りの後は現在区間の先頭から読み直した窓だけを渡す。
        # 直近1.2秒の表示用の窓と開始位置が偶然重なっても候補にしない。
        prefix_window = (self.verified and self.incremental and getattr(self.engine, 'prefix_window', False) is True
                         and getattr(self.endpoint, 'owner_pause', False) and kind == 'window'
                         and start == self.start and (not start or through == self.refresh_through))
        if self.verified and (kind != 'window' or prefix_window):
            # 同じ発話でも切り出す始点が変われば、照合する候補は引き継がない。
            if start != self.origin:
                from ravora.nano_cuda import Segment
                self.origin, self.segment = start, Segment()
            if (kind == 'snapshot' and len(self.segment.beginning) >= 3
                    and (not self.segment.suggestion or (self.refresh_through > self.start
                         and len(self.segment.beginning) > len(self.segment.suggestion)))):
                self.segment.suggestion = self.segment.beginning
                self.segment.beginning = ()
            hint = getattr(self.engine, 'extend_hint', None)
            if (kind == 'snapshot' and hint and self.incremental and self.overlap.recent(through)
                    and self.overlap.stable.startswith(self.prefix)):
                start_at = len(self.segment.suggestion)
                added = hint(self.segment, self.overlap.stable[len(self.prefix):])
                if added:
                    self.extended_from = start_at
                    self.usage['overlap_proposed'] = self.usage.get('overlap_proposed', 0) + added
            self.segment.owner_snapshot = bool(
                kind == 'snapshot' and self.step == 60 * _MS and self.incremental
                and getattr(self.endpoint, 'owner_b3', False)
                and getattr(self.endpoint, 'owner_pause', False)
            )
            extra['segment'] = self.segment
        # 本人用で長さが短い途中認識に限定。無音が追加されただけでは取り消さない。
        if ((kind == 'window' or (kind == 'snapshot' and len(data) < _SEAL))
                and (getattr(self.endpoint, 'owner_pause', False) or getattr(self.endpoint, 'owner_resume', False))
                and getattr(self.engine, 'abort_superseded', False) is True):
            extra['superseded'] = _Superseded()
        task = asyncio.create_task(asyncio.to_thread(self.engine.decode, data, rolling=kind == 'window', **extra))
        self.work = _Work(kind, through, task, extra.get('superseded'))
        self.started_at = time.monotonic()
        voice_trace.mark('stt_decode', through/_MS, start/_MS, {'window':1, 'snapshot':2, 'block':3, 'final':4, 'rejoin':5}.get(kind, 0))

    async def finish_decode(self, ended):
        work = self.work
        await self.consume(ended)
        # 短周期で復号中に取り逃した窓はキューに積まない。発声の追加があり
        # 次の周期に進んだときだけ最新位置に追いつく。全文照合・確定を優先。
        if (self.step < _DEFAULT_STEP_MS * _MS and not ended and work.kind == 'window'
                and not self.work and not self.final_only and self.speech > work.through
                and len(self.pcm) // self.step > work.through // self.step):
            self.schedule(False)

    async def consume(self, ended):
        work, self.work = self.work, None
        try:
            text = work.result.result()
        except EdgeError as exc:
            if work.kind == 'rejoin' and str(exc) == 'NANO_TOKEN_LIMIT':
                self.origin = self.segment = None
                voice_trace.mark('stt_done', work.through/_MS,
                                 round((time.monotonic()-self.started_at)*1000, 3), 0)
                return
            # 全文候補の復号中に新しい発声をすでに受信した場合、その候補は
            # 成功しても棄却する。未受信の声や単なる無音の追加では救済しない。
            superseded = (str(exc) == 'NANO_SUPERSEDED' and work.superseded is not None
                          and work.superseded.is_set() and work.through < work.resumed_through <= len(self.pcm))
            obsolete = (work.kind == 'snapshot' and (superseded or work.through < self.speech <= len(self.pcm))
                        and (getattr(self.endpoint, 'owner_pause', False)
                             or getattr(self.endpoint, 'owner_resume', False)))
            if not (superseded or str(exc) == 'NANO_TOKEN_LIMIT') or not (work.kind == 'window' or obsolete):
                raise
            # 古い区間を再試行せず、続き込みで通常の長文分割・最終復号だけを行う。
            if superseded:
                self.usage['cancelled_decode'] = self.usage.get('cancelled_decode', 0) + 1
                if work.superseded.replacement.is_set():
                    self.usage['replacement_ready'] = self.usage.get('replacement_ready', 0) + 1
            else:
                self.final_only = True
                self.usage[work.kind + '_token_limit'] = 1
            self.window, self.overlap, self.agreed = '', _Overlap(), 0
            self.candidate = self.deferred = self.segment = self.origin = self.extended_from = None
            voice_trace.mark('stt_done', work.through/_MS,
                             round((time.monotonic()-self.started_at)*1000, 3), 0)
            if self.preview_sent:
                self.preview_sent = False
                await self.emit(dict(kind='stt_overlap', text='', through_ms=work.through / _MS, anchor=''))
            return
        if work.kind != 'window' and self.segment is not None:
            self.usage['proposed'] = self.usage.get('proposed', 0) + self.segment.proposed
            self.usage['verified'] = self.usage.get('verified', 0) + self.segment.verified
            if self.extended_from is not None:
                matched = max(0, self.segment.verified - self.extended_from)
                self.usage['overlap_verified'] = self.usage.get('overlap_verified', 0) + matched
                self.extended_from = None
            self.segment.proposed = self.segment.verified = 0
            if self.segment.recheck_proposed:
                for name in ('recheck_proposed', 'recheck_verified'):
                    self.usage[name] = self.usage.get(name, 0) + getattr(self.segment, name)
                self.segment.recheck_proposed = self.segment.recheck_verified = 0
        if voice_trace.current():
            voice_trace.mark('stt_done', work.through/_MS,
                             round((time.monotonic()-self.started_at)*1000, 3), len(text))
        if work.kind == 'rejoin':
            if (text and self.pause_origin and self.pause_origin[1] + text == self.prefix
                    and max(self.speech, self.last_impulse) <= work.through and self._unvoiced_tail(work.through)):
                self.verified_tail = work.through, self.pause_origin[1] + text
                # 元の区間と再結合した文が完全一致した時だけ、終話側に位置を伝える。
                verified = getattr(self.endpoint, 'verified_nonvoice', None)
                if verified and not ended:
                    verified(_rename(self.prefix, _name_edits(self.prefix)), self.start / _MS, work.through / _MS)
            self.origin = self.segment = None
            return
        if work.kind == 'window':
            self.usage['windows'] += 1
            if work.through == self.refresh_through:
                # 仮のID列だけを更新。発話・検索・表示への文字列をここから渡さない。
                self.usage['prefix_windows'] = self.usage.get('prefix_windows', 0) + 1
                if not ended and self.can_probe():
                    self.schedule(False)
                return
            # 先頭も末尾も書き換わる。発話の全文として扱う stt_partial と分ける。
            if not ended and text != self.window:
                self.window = text
                await self.emit(dict(kind='stt_window', text=text, through_ms=work.through / _MS))
            if self.incremental and not ended:
                self.overlap.update(text, work.through)
                recent = self.overlap.recent(len(self.pcm))
                if recent:
                    self.usage['overlap_windows'] = self.usage.get('overlap_windows', 0) + 1
                # 同じ文字の再観測にも意味がある。前回の候補を未確認の次の窓に持ち越さない。
                ready = recent and work.through >= self.speech and work.through >= self.last_impulse
                if ready or self.preview_sent:
                    self.preview_sent = ready
                    await self.emit(dict(kind='stt_overlap', text=self.overlap.text if ready else '',
                                         through_ms=work.through / _MS,
                                         anchor=self.overlap.base if ready and self.overlap.supported() else ''))
            if not ended and self.can_probe():
                self.schedule(False)
            return
        if self.incremental and work.kind in ('snapshot', 'block'):
            self.agreed = 0
            full = self.prefix + text if text else ''
            if (work.kind == 'snapshot' and self.overlap.recent(work.through)
                    and full.startswith(self.overlap.stable)):
                # 短窓だけでJEVへ渡さず、同じ始点から読み直して一致した文字数を記録する。
                self.agreed = len(self.overlap.stable)
            # 発声が続いた場合も直前に復号した音声位置から接続を再開できる。
            self.overlap.anchor(full, work.through)
        if work.kind == 'block':
            self.pause_origin = None
            if not text:
                raise EdgeError('STT_NO_FINAL_TRANSCRIPT')
            self.prefix += text
            if len(self.prefix) > 1000:
                raise EdgeError('STT_TRANSCRIPT_TOO_LONG')
            self.start = work.through
            self.usage['blocks'] += 1
            if not ended:
                # 音声はまだ続いている。端末内の記憶候補の照会だけを先に始める。
                await self.emit(dict(kind='stt_block', text=self.prefix, through_ms=work.through / _MS))
            return
        if work.kind == 'snapshot':
            self.usage['snapshots'] += 1
            # 復号中に始まり、結果の到着までに判定が終わった短い音も再確認する。
            # その範囲を含まない候補を仮回答にも区切りにも使わない。
            if self.last_impulse > work.through:
                self.usage['superseded'] += 1
                self.tried = -1
                if not ended and self.can_probe():
                    self.schedule(False)
                return
            if self.speech > work.through and text:
                self.resumed(work.through, self.prefix + text)
                return
            if not text:
                if self.incremental and self.pause_origin and getattr(self.endpoint, 'owner_pause', False):
                    self.empty_snapshot = work.through
                self.usage['superseded'] += 1
                return
            if not self.ready_to_notify(work.through):
                # 追加音声を待つ間は認識器の内部に一つだけ保持する。
                # 末尾が変わった場合と、確認前の入力終了では全文を取り直す。
                self.usage['deferred'] += 1
                self.deferred = (work.through, text)
                return
        elif not text:
            # 本人用は追加音の大きさにかかわらず、一度だけ元の区間から読み直す。
            # 訂正を落とす危険があるため、再認識の許可と前半の採用許可を分ける。
            if (ended and work.kind == 'final' and self.pause_origin is not None
                    and work.through == len(self.pcm) and self.incremental
                    and work.through - self.pause_origin[0] <= 35000 * _MS):
                quiet = _below_voice(self.pcm[self.start:], -44)
                if quiet or getattr(self.endpoint, 'owner_pause', False):
                    if not quiet:
                        self.recheck_text = self.prefix
                        self.recheck_same_safe = self._unvoiced_tail(work.through)
                        self.usage['nonvoice_recheck'] = 1
                    self.start, self.prefix = self.pause_origin
                    self.pause_origin = self.candidate = self.origin = self.segment = None
                    self.usage['pause_recheck'] = 1
                    self.submit('final', self.start, work.through)
                    return
            # 認識できなかった訂正を捨てて、直前の区間に答えない。
            raise EdgeError('STT_NO_FINAL_TRANSCRIPT')
        if self.recheck_text is not None:
            full = self.prefix + text
            if full == self.recheck_text:
                if not self.recheck_same_safe:
                    raise EdgeError('STT_NO_FINAL_TRANSCRIPT')
            elif not (full.startswith(self.recheck_text)
                      and re.search(r'\w', full[len(self.recheck_text):])):
                raise EdgeError('STT_NO_FINAL_TRANSCRIPT')
        await self.accept(work.through, text, ended)

    async def accept(self, through, text, ended):
        full = self.prefix + text
        if len(full) > 1000:
            raise EdgeError('STT_TRANSCRIPT_TOO_LONG')
        self.candidate = (through, full)
        if not ended:
            message = dict(kind='stt_partial', text=full, segment_final=False, stability=0.,
                           final_chars=len(self.prefix), snapshot_until_ms=through / _MS)
            if self.agreed > len(self.prefix):
                message['overlap_chars'] = self.agreed
                self.usage['overlap_checked'] = self.usage.get('overlap_checked', 0) + 1
            await self.emit(message)

    def ready_to_notify(self, through):
        if len(self.pcm) - self.speech < _PAUSE:
            return False
        if not self.snapshot_waiting():
            return True
        # 通知を前倒ししても、終話と外部送信は各々の確認を待つ。
        detector = self.endpoint.quiet_speech
        return bool(self.step == 60 * _MS and getattr(self.endpoint, 'owner_b3', False)
                    and detector.quiet_after_probe(len(self.pcm) / _MS, through / _MS))

    async def recheck(self, ended):
        through, text = self.deferred
        if ended or self.speech > through:
            self.deferred = None
            self.usage['superseded'] += 1
        elif self.ready_to_notify(through):
            self.deferred = None
            self.usage['released'] += 1
            await self.accept(through, text, False)

    async def run(self, frames, max_bytes, observe):
        start = time.monotonic()
        source = aiter(frames)
        packet = asyncio.create_task(anext(source, None))
        try:
            while packet or self.work:
                waiting = [packet] if packet else []
                if self.work:
                    waiting.append(self.work.result)
                await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
                # 同じループで発声と前の区間の復号が届いたら、発声を優先する。
                if packet and packet.done():
                    chunk = packet.result()
                    packet = None
                    if chunk is None:
                        if len(self.pcm) < 40 * _MS:
                            raise EdgeError('STT_NO_FINAL_TRANSCRIPT')
                        await self.emit(dict(kind='input_complete', input_seconds=len(self.pcm)/32000,
                                             input_send_ms=(time.monotonic() - start)*1000))
                    else:
                        if (not chunk or len(chunk) % 2 or len(chunk) > 25000
                                or len(self.pcm) + len(chunk) > max_bytes):
                            raise EdgeError('INVALID_STREAMING_PCM')
                        self.feed(chunk, observe)
                        packet = asyncio.create_task(anext(source, None))
                if self.work and self.work.result.done():
                    await self.finish_decode(packet is None)
                if self.deferred:
                    await self.recheck(packet is None)
                if packet is None:
                    if not self.work and self.candidate and self.candidate[0] == len(self.pcm):
                        break
                    self.schedule(True)
            if not self.candidate or self.speech > self.candidate[0]:
                raise EdgeError('STT_NO_FINAL_TRANSCRIPT')
            through, text = self.candidate
            self.usage.update(reused_snapshot=through < len(self.pcm), covered_ms=through / _MS)
            return text
        finally:
            self.usage['sent_seconds'] = len(self.pcm) / 32000
            tasks = [item for item in (packet, self.work and self.work.result) if item]
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)


class Nano:
    provider = 'cohere_onnx'
    model = 'cohere-transcribe-2.0-nano'
    local = True
    append_only = False
    pause_snapshots = True
    chunk_ms = _DEFAULT_STEP_MS

    def __init__(self, *, step_ms=_DEFAULT_STEP_MS):
        self.chunk_ms = _step_ms(step_ms)
        from ravora.nano_cuda import NanoCUDA
        from ravora.voice_activity import speech_model
        if speech_model() is None:
            raise EdgeError('LOCAL_SPEECH_DETECTOR_UNAVAILABLE')
        self.engine = NanoCUDA()
        self.backend = self.engine.backend
        self.cuda_ops = self.engine.cuda_ops

    def reply_probe(self):
        return _Reply(self.engine)

    async def transcribe(self, frames, emit, *, billing_usage, max_seconds, timeout, speech_endpoint=None):
        observe = speech_endpoint is None
        if observe:
            from ravora.voice.endpoint import SpeechEndpoint
            speech_endpoint = SpeechEndpoint(800, japanese=True, adaptive=True, preview=True, client_vad=True)
        usage = billing_usage
        usage.update(completed=False, backend=self.backend, response_model=self.model, chunk_ms=self.chunk_ms,
                     windows=0, blocks=0, pause_blocks=0, snapshots=0, superseded=0, busy_ticks=0,
                     probes=0, deferred=0, released=0)
        async def normalized(event):
            await emit(_normalize_message(event, repair=getattr(speech_endpoint, 'owner_b3', False)))
        utterance = _Utterance(self.engine, speech_endpoint, normalized, usage, step_ms=self.chunk_ms)
        async with asyncio.timeout(timeout):
            text = await utterance.run(frames, max_seconds * 32000, observe)
        edits = _name_edits(text)
        if edits:
            text = _rename(text, edits)
            usage['ray_name_corrections'] = len(edits)
        if getattr(speech_endpoint, 'owner_b3', False):
            fixed = owner_final(text)
            usage['owner_term_repaired'] = fixed != text
            text = fixed
        await emit(dict(kind='stt_partial', text=text, stability=1., segment_final=True, final_chars=len(text)))
        usage['completed'] = True
        return text, dict(model=self.model, events=[], final_segments=1, endpoint='local')
