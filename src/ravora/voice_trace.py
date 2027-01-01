"""本人用会話だけの数値トレース。音声・文面・DBの値・外部IDは受け取らない。"""
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from threading import RLock
from math import isfinite
from time import monotonic, time

# パケットの欠落と未実行を区別する。後段での取り消しや失敗は別のイベント。
KINDS = frozenset("""
    model_queue model_slot model_link model_ready model_refs onset onset_limit request_focus input_mode
    protected stt_decode stt_done stt_busy open route mic voice endpoint_voice stop stt_read stt_step stt_window stt_block stt_preview partial segment final
    vad_quiet vad_pair endpoint turn_candidate turn_provisional silence_dispatch turn_handoff turn_cancel turn_end turn_check
    model_received model_text tts_buffered db_article
    draft draft_skip draft_recheck drop adopt db_policy db_pg db_redis db_sqlite db_sql db_shape db_preview db_final db_done db_cancel db_error db_count db_previous db_cache db_search db_fallback
    jev jev_link jev_ok jev_drop jev_error model model_send model_wire model_written model_first model_delta model_end model_error
    tts_ready tts_part tts_raw tts_part_end tts_pcm tts_fallback transmit generation_end
    interrupted resume cancelled failed played held muted
""".split())
_active = ContextVar('developer_voice_observation', default=(None, 0))


def _exclusive(method):
    @wraps(method)
    def locked(self, *args, **kwargs):
        with self.lock:
            return method(self, *args, **kwargs)
    return locked


class Journal:
    """1接続の末尾を保持。サーバー側で再生したり、書き込みや通知を行ったりしない。"""
    MAX_EVENTS = 64000
    MAX_TURNS = 32
    PAGE = 768

    def __init__(self, *, evaluation_inputs=0):
        # 表示用の数値だけを評価対象の件数まで残す。音声、保存中の記録、
        # 再生報告の受付件数、総イベント数には影響させない。
        if type(evaluation_inputs) is not int or not 0 <= evaluation_inputs <= 200:
            raise ValueError('INVALID_TRACE_WINDOW')
        self.evaluation_inputs = evaluation_inputs
        self.rows = {}
        self.lock = RLock()
        self.closed = False
        self.first = self.sequence = self.turn = self.errors = 0
        self.turns = deque()
        self.recordings = {}

    @_exclusive
    def start(self, source, parent=0):
        self.turn += 1
        flow = Turn(self, self.turn)
        self.turns.append(self.sequence+1)
        old = self.recordings.pop(self.turn-self.MAX_TURNS, None)
        if old:
            old.flush()
        if len(self.turns) > max(self.MAX_TURNS, self.evaluation_inputs):
            self.turns.popleft()
            while self.first+1 < self.turns[0]:
                self.first += 1
                self.rows.pop(self.first, None)
        flow.mark('open', source, parent, round(time()*1000))
        return flow

    @_exclusive
    def append(self, number, event):
        if self.closed or number <= self.turn - self.MAX_TURNS:
            return
        self.sequence += 1
        self.rows[self.sequence] = event
        if number in self.recordings:
            self.recordings[number].server(event)
        if len(self.rows) > self.MAX_EVENTS:
            self.first += 1
            del self.rows[self.first]

    @_exclusive
    def record(self, turn, target):
        if self.closed or turn.number != self.turn or turn.journal is not self:
            raise ValueError('STALE_TRACE')
        self.recordings[turn.number] = target
        # 受付処理のDBアクセスなど、評価入力の登録前からの数値も同じ発話に含める。
        for i in range(max(self.first+1, self.turns[-1]), self.sequence+1):
            event = self.rows[i]
            if event[0] == turn.number:
                target.server(event)

    @_exclusive
    def failure(self, number):
        self.errors += 1
        target = self.recordings.get(number)
        if target:
            target.errors += 1
            target.dirty = True

    @_exclusive
    def playback(self, number, start, rows):
        if self.closed or type(number) is not int or number not in self.recordings:
            raise ValueError('STALE_PLAYBACK')
        self.recordings[number].browser(number, start, rows)

    @_exclusive
    def read(self, after):
        """afterは最後に受け取った通番。ページをまたいでもデータを重複させない。"""
        if type(after) is not int or after < 0:
            raise ValueError('INVALID_TRACE_CURSOR')
        start = max(after if after <= self.sequence else 0, self.first)
        end = min(self.sequence, start+self.PAGE)
        return dict(schema=1, start=start, cursor=end, latest=self.sequence, expired=self.first,
                    history_turns=max(self.MAX_TURNS, self.evaluation_inputs),
                    errors=self.errors, now=round(monotonic()*1000, 3),
                    events=[self.rows[i] for i in range(start+1, end+1)])

    @_exclusive
    def clear(self):
        self.closed = True
        for record in self.recordings.values():
            record.flush()
        self.recordings.clear()
        self.rows.clear()
        self.turns.clear()
        self.first = self.sequence


class Turn:
    def __init__(self, journal, number):
        self.journal, self.number = journal, number
        self.zero = round(monotonic()*1000, 3)
        self.voiced = None
        self.closed = False

    def mark(self, kind, x=0, y=0, z=0, *, branch=0, at=None):
        if self.closed:
            return
        try:
            # 先行2案に加え、本人用の入力上限60秒内の無音500msごとに1案。
            if kind not in KINDS or type(branch) is not int or not 0 <= branch <= 122:
                raise ValueError
            if not all(type(v) in (int, float) and abs(v) < 1e14 and isfinite(v) for v in (x, y, z)):
                raise ValueError
            elapsed = (monotonic()*1000 if at is None else at) - self.zero
            if not isfinite(elapsed):
                raise ValueError
            self.journal.append(self.number, (self.number, round(elapsed, 3), kind, branch, x, y, z))
            if kind in ('played', 'cancelled', 'interrupted', 'held', 'failed', 'muted'):
                self.closed = True
        except Exception:
            # 観測失敗の件数は見せる。送話、予約、保存、失効には関与しない。
            self.journal.failure(self.number)

    def packet(self, through, size, backlog, last_voice, captured_ms, *, manual=False):
        self.mark('mic', through, size, backlog)
        if last_voice and (not self.voiced or last_voice > self.voiced[0]):
            at = monotonic()*1000 if captured_ms is None else captured_ms
            self.voiced = last_voice, at-(through-last_voice), 1 if manual else 2

    def stop(self, through, evaluation=None):
        # 評価が無効でもVADの推定位置は出す。実機の発話末と混同しない。
        if self.voiced and self.voiced[2] == 2:
            # 入力終了に使う音量・VADの位置と、評価用の固定RMSの位置は一致しないことがある。
            self.mark('endpoint_voice', self.voiced[0], at=self.voiced[1])
        if evaluation and evaluation.get('last_voice_server_ms') is not None:
            self.mark('voice', evaluation.get('last_voice_pcm_ms') or 0, 1, at=evaluation['last_voice_server_ms'])
        elif self.voiced:
            self.mark('voice', self.voiced[0], self.voiced[2], at=self.voiced[1])
        self.mark('stop', through)


@contextmanager
def bind(turn, branch=0):
    token = _active.set((turn, branch))
    try:
        yield
    finally:
        _active.reset(token)


def branch():
    return _active.get()[1]


def current():
    return _active.get()[0]


def mark(kind, x=0, y=0, z=0, *, branch=None):
    flow, active = _active.get()
    if flow is not None:
        flow.mark(kind, x, y, z, branch=active if branch is None else branch)


def hypothesis(event, through):
    if current() is None:
        return
    kind = event.get('kind')
    if kind == 'stt_partial':
        kind = 'segment' if event.get('segment_final') else 'partial'
    if kind in ('partial', 'segment', 'stt_preview', 'stt_block', 'stt_window'):
        mark(kind, event.get('through_ms') or event.get('snapshot_until_ms') or through,
             len(event.get('text') or ''), event.get('final_chars') or 0)
