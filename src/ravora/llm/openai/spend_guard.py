"""本人用だけの料金集計。予約と台帳の版の照合は送信前の同じ排他内で行う。"""
from dataclasses import dataclass
from datetime import datetime
import logging
from threading import Event, Lock, Thread
import time

from ravora import gemini_budget, luna_budget
from ravora.providers import ProviderError
from ravora.llm.openai import voice
from ravora.luna_transport import OWNER_LOW, PROFILE

LOG = logging.getLogger(__name__)
WINDOWS = ('hour', 'day', 'total')


@dataclass(frozen=True)
class _Version:
    legacy: bytes
    luna: bytes


@dataclass(frozen=True)
class _Snapshot:
    started: float
    wall: float
    month: str
    spent: dict
    positions: tuple | None
    version: _Version | None
    legacy_charge: int | None = None


def _usage(db, now, when, limits, *, legacy_charge=None):
    spent = luna_budget.usage(db, now, limits, history=voice.VoiceHistory())
    if legacy_charge is None:
        spent['month'] = voice.monthly_usage(db, when)
    else:
        # 月枠は他口座も含む。本人用の時間・日・通算とは分けて当月のLunaを読む。
        first, following = voice._month(when)
        spent['month'] = int(legacy_charge + voice._luna_between(
            db, type(db).luna_bookings, first.timestamp(), following.timestamp()))
    return spent


def _positions(db, month):
    # 月未指定・未結合も候補。対象が多ければ行位置で絞らず両表を照合する。
    rows = db.execute(f"""SELECT p.ctid::text FROM provider_calls p
        WHERE {gemini_budget.REPLY_WHERE}
        AND COALESCE(json_extract(p.summary,'$.reply_budget_month'),?)=? LIMIT 257""",
        (month, month)).fetchall()
    return tuple(row[0] for row in rows) if len(rows) <= 256 else None


def _version(db, positions):
    """料金に関係する全行の版。時刻や件数だけでは過去の精算や更新を検出できない。"""
    # provider_calls 側は候補外も全件照合する。そこが変わらない時だけ行位置が有効。
    # api_usage 側の単独更新・遅延挿入・欠落も同じ SQL の中で検出する。
    where = gemini_budget.REPLY_WHERE
    if positions is not None:
        where += ' AND p.ctid=ANY(?::tid[])'
    # 版の要素は固定長。ソートせず走査順に連結する。順序だけが変わった場合も
    # 一致を宣言せず再集計する。旧料金側を分け、Lunaの予約ごとに過去のGeminiの
    # JSONを展開し直さない。共有の接続・表識別子は旧料金の版に含める。
    # 大きな表で他セッションの走査の続きから読み始めることを、この取引だけ避ける。
    db.execute('SET LOCAL synchronize_seqscans=off')
    legacy, luna = db.execute(f"""SELECT sha256(record_send(ROW(
        current_database(),pg_postmaster_start_time(),current_user,
        pg_snapshot_xmax(pg_current_snapshot())::text::bigint >> 30,
        'provider_calls'::regclass::oid,pg_relation_filenode('provider_calls'),
        'api_usage'::regclass::oid,pg_relation_filenode('api_usage'),
        string_agg(oidsend(p.tableoid)||tidsend(p.ctid)||xidsend(p.xmin),
            ''::bytea) FILTER (WHERE p.provider='gemini'),
        (SELECT string_agg(oidsend(a.tableoid)||tidsend(a.ctid)||xidsend(a.xmin),
            ''::bytea ORDER BY p.tableoid,p.ctid,a.tableoid,a.ctid)
            FROM provider_calls p JOIN api_usage a USING(id) WHERE {where})
        ))), sha256(coalesce(string_agg(oidsend(p.tableoid)||tidsend(p.ctid)||xidsend(p.xmin),
            ''::bytea) FILTER (WHERE p.provider='openai'), ''::bytea))
        FROM provider_calls p
        WHERE (p.provider='openai' AND p.attempted=1) OR ({gemini_budget.REPLY_WHERE})""",
        () if positions is None else (list(positions),)).fetchone()
    if not legacy or not luna:
        raise ProviderError('INVALID_LUNA_LEDGER')
    return _Version(legacy, luna)


def _read_legacy(db, month, saved):
    """呼び出し元は同一の読み取り専用スナップショットを使用する。"""
    if saved and saved.month == month and saved.version and saved.legacy_charge is not None:
        version = _version(db, saved.positions)
        if version.legacy == saved.version.legacy:
            return saved.positions, version, saved.legacy_charge
    positions = _positions(db, month)
    return positions, _version(db, positions), voice._previous_usage(db, month)


# 先読みと予約で同じ確定済み集合を見ているかを調べる。未完了取引があれば
# 推測せず通常の全行照合へ。XID は epoch を含む。別クラスタ・別表を混ぜない。
_STAMP = """
SELECT current_database(), pg_postmaster_start_time(), current_user,
       'provider_calls'::regclass::oid, 'api_usage'::regclass::oid,
       pg_snapshot_xmax(s)::text
FROM pg_catalog.pg_current_snapshot() AS snap(s)
WHERE current_user='ray_console' AND current_schema()='ray_shared'
  AND pg_snapshot_xmin(s)=pg_snapshot_xmax(s)
  AND pg_current_xact_id_if_assigned() IS NULL AND NOT pg_is_in_recovery()
  AND 'provider_calls'::regclass='ray_shared.provider_calls'::regclass
  AND 'api_usage'::regclass='ray_shared.api_usage'::regclass"""

# 例外にできるのは声の下書き作成（料金行への書き込みなし）と、
# 未送信の同一要求1件の挿入だけ。取引内の過去明細の変更・遅延フックは認めない。
_WRITES = """
SELECT pg_current_xact_id_if_assigned()::text,
       coalesce(sum(n_tup_ins) FILTER (WHERE relid='provider_calls'::regclass),0),
       coalesce(sum(n_tup_ins) FILTER (WHERE relid='api_usage'::regclass),0),
       coalesce(sum(n_tup_upd+n_tup_del),0)
FROM pg_catalog.pg_stat_xact_user_tables
WHERE relid IN ('provider_calls'::regclass,'api_usage'::regclass)
HAVING current_setting('track_counts')='on' AND current_schema()='ray_shared'
  AND NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgdeferrable AND NOT tgisinternal)
  AND (SELECT count(*) FROM pg_class WHERE oid IN
       ('provider_calls'::regclass,'api_usage'::regclass) AND relkind='r'
        AND NOT relhassubclass AND NOT relhasrules AND NOT relrowsecurity)=2"""


def _connected(stamp, receipts, current, key):
    if not stamp or not current or stamp[:-1] != current[:-1] or len(receipts) != 2:
        return False
    edge = int(stamp[-1])
    return (int(current[-1]) == edge + 2
            and receipts == [(edge, None), (edge + 1, key)] and bool(key))


class DraftLedger:
    """1下書き限り。先読み中に進んだ既知の取引を送信前の排他内で突き合わせる。"""

    def __init__(self, guard, turn):
        self.guard, self.turn = guard, turn
        self.receipts = []
        self.proof = None

    def read(self):
        try:
            saved = self.guard._fresh()
            if not saved.version:
                return
            with self.guard.store.connect() as db:
                db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
                stamp = db.execute(_STAMP).fetchone()
                if not stamp or _version(db, saved.positions) != saved.version:
                    return
            self.proof = (saved, stamp)
        except Exception as exc:
            LOG.debug('LUNA_PREFETCH_SKIPPED %s', type(exc).__name__)

    def note(self, db, turn, key=None):
        if self.turn != turn or not getattr(type(db), 'reply_revision', None):
            return
        # 追加検査が使えない接続でも、予約そのものは従来の全行照合で行える。
        try:
            with db.connection.transaction():
                row = db.execute(_WRITES).fetchone()
        except Exception:
            return
        inserts = int(key is not None)
        if row and row[0] and row[1:] == (inserts, inserts, 0):
            self.receipts.append((int(row[0]), key))

    def matches(self, db, saved, turn, key):
        proof = self.proof
        if not (proof and self.turn == turn and saved is proof[0] and db.exclusive
                and len(self.receipts) == 2):
            return False
        try:
            with db.connection.transaction():
                current = db.execute(_STAMP).fetchone()
        except Exception:
            return False
        return _connected(proof[1], self.receipts, current, key)


class SpendGuard:
    """起動時に1回は同期で確認する。確認が続けて失敗し、結果が古くなった時も送信を止める。"""

    def __init__(self, store, limits, monthly, *, interval=15, stale=60):
        if (not isinstance(limits, luna_budget.ConsoleLimits)
                or getattr(store, 'console_allowance', None) != limits
                or not getattr(store, 'console_owner', None) or getattr(store, 'readonly', False)
                or store.scheduled_budget or getattr(store, 'luna_only', False) is not True):
            raise ProviderError('INVALID_CONSOLE_ALLOWANCE')
        if not 0 < interval < stale:
            raise ValueError('INVALID_INTERVAL')
        self.store, self.limits, self.monthly = store, limits, monthly
        self.interval, self.stale = interval, stale
        self.checks = self.failures = 0
        self.stopped = None
        self._lock, self._checking = Lock(), Lock()
        self.hits = self.misses = self._booked = self._checked = 0
        self._snapshot = self._invalid = None
        self.draft = None
        self._stop, self._wake = Event(), Event()
        self._thread = Thread(target=self._run, name='luna-spend-guard', daemon=True)

    def _read(self):
        started, now = time.monotonic(), time.time()
        when = datetime.fromtimestamp(now, gemini_budget.JST)
        month = when.strftime('%Y-%m')
        with self.store.connect() as db:
            positions = version = legacy = None
            if getattr(type(db), 'reply_revision', None):
                # 版、候補行、各窓の集計に同じ可視範囲を使う。書き込みの排他は取らない。
                db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
                positions, version, legacy = _read_legacy(db, month, self._snapshot)
            spent = _usage(db, now, when, self.limits, legacy_charge=legacy)
        return _Snapshot(started, now, month, spent, positions, version, legacy)

    def check(self):
        with self._checking:
            with self._lock:
                booked = self._booked
            try:
                snapshot = self._read()
            except Exception as exc:
                with self._lock:
                    self.failures += 1
                    if isinstance(exc, ProviderError):
                        self._invalid = str(exc)
                LOG.warning('LUNA_SPEND_CHECK_FAILED %s', type(exc).__name__)
                raise
            with self._lock:
                self._snapshot, self._invalid = snapshot, None
                self._checked = booked
                self.checks += 1

    def _fresh(self):
        with self._lock:
            if self._invalid:
                raise ProviderError(self._invalid)
            saved = self._snapshot
            if (self._stop.is_set() or not self._thread.is_alive() or not saved
                    or not 0 <= time.monotonic() - saved.started < self.stale):
                raise ProviderError('LUNA_SOURCE_UNAVAILABLE')
            return saved

    def _verify(self, db, amount, monthly, *, turn=None, key=None):
        # BEGIN IMMEDIATE の待ち時間の後で初めて予約時刻と残額を決める。
        saved = self._fresh()
        now = time.time()
        when = datetime.fromtimestamp(now, gemini_budget.JST)
        month = when.strftime('%Y-%m')
        override = getattr(self.store, 'console_month_limit', None)
        def ceiling(value):
            return (override(value, month) if override else value) or 0
        limit = min(ceiling(self.monthly), ceiling(monthly)) * 1_000_000
        # 時間の経過で時間・日窓の額は減り得る。上限付近では誤停止しないよう取り直す。
        current = None
        if (saved.version is not None and saved.wall <= now and saved.month == month
                and all(saved.spent[w]+amount <= getattr(self.limits, w) for w in ('hour','day'))):
            draft = self.draft
            if draft and draft.matches(db, saved, turn, key):
                current = saved.version
            else:
                current = _version(db, saved.positions)
        hit = current is not None and current == saved.version
        if hit:
            spent = saved.spent
        else:
            # 別口座の送信や未反映の精算があれば、排他内でLunaを再集計する。
            # 月・旧料金が一致した時だけ、旧料金の部分を再利用できる。
            legacy = None
            if current and saved.legacy_charge is not None and current.legacy == saved.version.legacy:
                legacy = saved.legacy_charge
            spent = _usage(db, now, when, self.limits, legacy_charge=legacy)
        with self._lock:
            self.hits += int(hit)
            self.misses += int(not hit)
        for window in WINDOWS:
            if spent[window]+amount > getattr(self.limits, window):
                raise ProviderError(f'LOCAL_LUNA_{window.upper()}_LIMIT')
        if spent['month']+amount > limit:
            raise ProviderError('LOCAL_MONTHLY_REPLY_LLM_LIMIT')
        return now

    def reserve(self, key, size, output, attempts, *, profile, check, monthly=None):
        """luna_budget.reserve の本人用。記録する内容と重複の検査は同じで、合計だけを先読みできる。"""
        store = self.store
        if (getattr(store, 'readonly', False) or profile not in (PROFILE, OWNER_LOW) or type(size) is not int or attempts != 1
                or output != profile.output_limit or not callable(check)
                or getattr(store, 'console_allowance', None) != self.limits
                or not getattr(store, 'console_owner', None) or store.scheduled_budget
                or getattr(store, 'luna_only', False) is not True
                or (profile == OWNER_LOW and getattr(store, 'owner_settlement', None) is not None)):
            raise ProviderError('INVALID_LUNA_RESERVATION')
        amount = profile.reserve(size)
        program = getattr(store, 'program_window', None)
        try:
            with store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                row = db.execute("""SELECT a.model, json_extract(p.summary,'$.service_tier'),
                        json_extract(p.summary,'$.effort'),json_extract(p.summary,'$.route'),
                        json_extract(p.summary,'$.purpose'),p.turn_id
                    FROM provider_calls p JOIN api_usage a ON p.id=a.id AND a.turn_id=p.turn_id
                    JOIN conversation_turns t ON t.turn_id=p.turn_id
                    WHERE p.id=? AND p.provider='openai' AND a.provider=p.provider AND a.mode='cloud'
                        AND p.state='prepared' AND a.status=p.state AND t.status='running'
                        AND json_extract(p.summary,'$.luna_account') IS NULL
                        AND p.operation='stream_generate' AND p.attempted=0 AND a.attempted=0""", (key,)).fetchone()
                if (not row or row[4] not in luna_budget.VOICE_ACTIONS
                        or row[:4] != (profile.model, profile.tier, profile.effort, 'ws')):
                    raise ProviderError('INVALID_LUNA_RESERVATION')
                if db.execute(luna_budget.SENT_TURN, (row[5], row[4])).fetchone():
                    raise ProviderError('DUPLICATE_LUNA_DISPATCH')
                before = program.ledger_start(db) if program is not None else None
                check(db, row[5], row[4], amount)
                now = self._verify(db, amount, self.monthly if monthly is None else monthly,
                                   turn=row[5], key=key)
                check(db, row[5], row[4], amount)
                self._fresh()
                db.execute("""UPDATE provider_calls SET summary=json_set(summary,'$.luna_account',?,
                        '$.openai_reserved_microusd',?,'$.luna_sent_at',?) WHERE id=?""",
                           ('owner_voice_v1', amount, now, key))
                store._call_state(db, key, 'dispatched', attempted=True)
                if program is not None:
                    receipt = program.ledger_write(db, before)
            with self._lock:
                self._booked += 1
                self.stopped = None
            if program is not None:
                program.committed(receipt)
        except ProviderError as exc:
            with self._lock:
                self.stopped = str(exc)
            raise
        finally:
            self._wake.set()
        return amount

    def _run(self):
        while True:
            self._wake.wait(self.interval)
            if self._stop.is_set():
                return
            self._wake.clear()
            try:
                self.check()
            except Exception:
                # 記録は check で済ませた。続けば期限切れとして送信側が止める。
                self._stop.wait(1)

    def status(self):
        with self._lock:
            return dict(checks=self.checks, failures=self.failures, stopped=self.stopped,
                        unchecked=self._booked-self._checked, hits=self.hits, misses=self.misses)

    def __enter__(self):
        if hasattr(self.store, 'spend_guard'):
            raise ProviderError('INVALID_LUNA_VOICE_BINDING')
        self.check()
        self._thread.start()
        self.store.spend_guard = self
        return self

    def __exit__(self, *args):
        del self.store.spend_guard
        self._stop.set()
        self._wake.set()
        self._thread.join(10)
        if self._thread.is_alive():
            raise ProviderError('LUNA_SPEND_WORKER_STILL_RUNNING')


class OwnerVoice(voice.Voice):
    """本人用会話の送信口。配信と共用する Voice は変えず、見張りがある時の予約だけを差し替える。"""

    def dispatch(self, store, call, size, output, attempts, monthly, current):
        guard = bound(store, self.limits)
        if guard is None:
            return super().dispatch(store, call, size, output, attempts, monthly, current)

        if hasattr(store, 'owner_history') and (
                type(store.owner_history) is not voice.VoiceHistory
                or getattr(getattr(store, 'owner_settlement', None), 'store', None) is not store):
            raise ProviderError('INVALID_LUNA_VOICE_BINDING')

        def check(db, turn, purpose, amount):
            if not current() or not monthly:
                raise ProviderError('LUNA_SOURCE_UNAVAILABLE')
        guard.reserve(call, size, output, attempts, profile=self.profile, check=check, monthly=monthly)

    @staticmethod
    def accept(store, call, usage):
        try:
            return voice.Voice.accept(store, call, usage)
        finally:
            # 精算が予約行の版を変えるので次の発話の前に再度先読みする。
            guard = getattr(store, 'spend_guard', None)
            if type(guard) is SpendGuard and guard.store is store:
                guard._wake.set()


def bound(store, limits):
    """この会話に結び付いた見張りだけを返す。無ければ従来の送信前の集計を使う。"""
    guard = getattr(store, 'spend_guard', None)
    if guard is not None and (type(guard) is not SpendGuard or guard.store is not store
                              or guard.limits != limits):
        raise ProviderError('INVALID_LUNA_VOICE_BINDING')
    return guard
