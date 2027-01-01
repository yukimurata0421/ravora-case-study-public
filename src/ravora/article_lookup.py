"""本人用会話の放送済み記事。標準は候補のみ。隔離試験の追加機能では選択済みの記事を短期保持する。"""

from ravora import voice_trace, voice_db_trace
from collections import Counter, deque
from copy import copy
from dataclasses import dataclass
from functools import partial
import asyncio
import hmac
import json
import logging
import math
import secrets
import sqlite3
import struct
from threading import Lock
import time
from uuid import UUID

from ravora import developer_reference as dr


_TTL = 8
_MAX_IDS = 192
_LOOKUP = """SELECT epoch,reused,ids,clocks FROM ray_article_candidates_v1(
              ?::text[],?::float8,?::float8,?::uuid,?::uuid[])"""


_WINDOW = """SELECT c.epoch,c.reused,c.ids,c.clocks,w.checked_at
              FROM ray_article_candidates_v1(?::text[],?::float8,?::float8,?::uuid,?::uuid[]) c
              JOIN ray_article_window_v1() w ON c.epoch=w.epoch"""


@dataclass(frozen=True)
class Condition:
    terms: tuple
    span: tuple | None

    @classmethod
    def of(cls, terms, span):
        # ORの順序は候補集合に影響しない。原文の順位付け、表記、条件を変更しない。
        return cls(tuple(sorted(set(terms))), tuple(span) if span else None)


class EmptyDocuments:
    """索引のない本人用接続。本文を保存せず、0件の証明か全件分の放送時刻だけを保持する。"""

    _STAMP = """SELECT {identity}, to_regclass(?)::oid, snapshot::text, statement_timestamp()
                FROM pg_catalog.pg_current_snapshot() AS snap(snapshot)
                WHERE current_user='ray_console' AND current_schema()='ray_shared'
                  AND current_setting('transaction_isolation') IN ('read committed','repeatable read')
                  AND current_setting('transaction_read_only')='on' AND NOT pg_is_in_recovery()
                  AND to_regclass(?)=to_regclass(?)
                  AND has_table_privilege(current_user,?,'SELECT')"""

    def __init__(self, owner):
        self.owner = owner
        self._key = secrets.token_bytes(32)
        self._lock = Lock()
        self._empty = {}
        self._clocks = {}
        self._latest = {}
        self._room = None
        self._terms = None
        self._script_terms = None

    def prime(self, store, session, current):
        """発声中に限定ビューを一度だけ読む。本文は残さず、不一致の証明にだけ使う。"""
        if (not session or store.console_owner != self.owner or not current()
                or not getattr(store, 'owner_b3', False)):
            return False
        window = getattr(store, 'program_window', None)
        from ravora.program_window import SnapshotProgramWindow
        if type(window) is not SnapshotProgramWindow or window.owner != self.owner:
            window = None
        started = time.monotonic()
        with store.connect() as db:
            db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            db.execute("SET LOCAL statement_timeout='350ms'")
            db.execute("SET LOCAL lock_timeout='30ms'")
            stamp = self._stamp(db, 'ray_console_articles', window)
            if not stamp or not current():
                return False
            with self._lock:
                prior = self._terms
            if (prior and prior[0] == session and 0 <= started - prior[1] < _TTL - 6
                    and self._same(prior[2], stamp)):
                return True
            # 期限が切れた後の検索対象も含める。小文字変換は本検索と同じDBで行う。
            rows = db.execute("""SELECT spoken, lower(title||' '||passage), lower(title||' ')
                                 FROM ray_console_articles LIMIT 2049""").fetchall()
            if not current():
                return False
            script_stamp = self._stamp(db, 'ray_console_scripts', window)
            scripts = db.execute("""SELECT lower(title||' '||sentences::text)
                                  FROM ray_console_scripts LIMIT 513""").fetchall() if script_stamp else []
        if (len(rows) > 2048 or not current()
                or sum(len(s or '') for row in rows for s in row[1:]) > 200000
                or any(type(r[0]) not in (int, float) or not math.isfinite(r[0]) for r in rows)):
            return False
        # 衝突しても候補が増えるだけ。本文の選択には使わない。
        grams = {}
        for i, (_, full, title) in enumerate(rows):
            bit = 1 << i
            for s in (full, title):
                if s:
                    for j in range(len(s)-1):
                        key = hash(s[j:j+2])
                        grams[key] = grams.get(key, 0) | bit
        script_terms = None
        if script_stamp and len(scripts) <= 512 and sum(len(row[0] or '') for row in scripts) <= 200000:
            # 原稿からは不一致だけを証明する。候補が1件でもあれば元の本文検索へ。
            script_grams = {}
            for i, row in enumerate(scripts):
                text = row[0] or ''
                bit = 1 << i
                for j in range(len(text)-1):
                    key = hash(text[j:j+2])
                    script_grams[key] = script_grams.get(key, 0) | bit
            script_terms = session, started, script_stamp, script_grams
        if not current() or time.monotonic() - started >= _TTL:
            return False
        with self._lock:
            if not self._terms or self._terms[1] <= started:
                self._terms = session, started, stamp, grams, tuple(r[0] for r in rows)
                self._script_terms = script_terms
        return True

    @staticmethod
    def _matches(grams, terms):
        if any(not isinstance(t, str) or not 2 <= len(t) <= 1000 or '\x00' in t for t in terms):
            return None
        # 語内はAND、語間はOR。無条件の新着一覧も同時刻をすべて残す。
        mask = 0 if terms else -1
        for t in terms:
            hits = -1
            for i in range(len(t)-1):
                hits &= grams.get(hash(t[i:i+2]), 0)
                if not hits:
                    break
            mask |= hits
        return mask

    def _candidates(self, session, terms, stamp, now, span, limit, *, scripts=False):
        with self._lock:
            saved = self._script_terms if scripts else self._terms
            if saved and now - saved[1] >= _TTL:
                self._terms = self._script_terms = saved = None
        if not (saved and saved[0] == session and 0 <= now - saved[1] < _TTL
                and self._same(saved[2], stamp) and (limit or scripts)):
            return None
        mask = self._matches(saved[3], terms)
        if mask is None:
            return None
        if scripts:
            return None if mask else []
        clocks = saved[4]
        found = sorted({at for i, at in enumerate(clocks) if mask & (1 << i)
                        and (not span or span[0] <= at < span[1])}, reverse=True)
        if terms and len(found) > _MAX_IDS:
            return None
        return found if terms else found[:limit]

    def bind(self, session, window=None):
        if not session:
            return None
        if window is not None:
            from ravora.program_window import SnapshotProgramWindow
            if type(window) is not SnapshotProgramWindow or window.owner != self.owner:
                window = None
        return partial(self.rows, session=session, window=window)

    def _stamp(self, db, name, window):
        view = 'ray_shared.' + name
        identity = window._identity if window else (
            "concat_ws('|',current_database(),extract(epoch FROM pg_postmaster_start_time()))")
        try:
            with db.connection.transaction():
                row = db.execute(self._STAMP.format(identity=identity), (view, name, view, view)).fetchone()
        except sqlite3.Error:
            return None
        if row:
            site, oid, snapshot, checked = row
            # 同一ストアが成功を確認した料金取引だけ、番組集計と同じ基準で除外。
            # 無関係な更新、未確定の取引、別のDB・ビューに許可を引き継がない。
            version = window._version((site, snapshot)) if window else snapshot
            return site, oid, version, checked

    @staticmethod
    def _same(previous, current):
        return (previous and current and previous[:-1] == current[:-1]
                and previous[-1] <= current[-1])

    def rows(self, db, terms, span, read, *, session, window=None, scripts=False, article_limit=None):
        started = time.monotonic()
        name = 'ray_console_scripts' if scripts else 'ray_console_articles'
        if not session or (not terms and (scripts or not article_limit)):
            return read()
        # 先読みと確定で語が一時的に増減しても、別条件の照合で候補を消さない。
        # 本文・語句を残さず、単一セッションの直近8条件だけ。権限や世代は毎回照合する。
        room = hmac.digest(self._key, json.dumps(session).encode(), 'sha256')
        key = hmac.digest(self._key, json.dumps([session, sorted(set(terms)), span, article_limit]).encode(), 'sha256')
        slot = (name, key)
        ticket = object()
        with self._lock:
            if room != self._room:
                self._room = room
                self._empty.clear()
                self._clocks.clear()
                self._latest.clear()
            self._latest.pop(slot, None)
            self._latest[slot] = ticket
            if len(self._latest) > 8:
                oldest = next(iter(self._latest))
                del self._latest[oldest]
                self._empty.pop(oldest, None)
                self._clocks.pop(oldest, None)
            prior = self._empty.pop(slot, None)
            timed = self._clocks.pop(slot, None)
        before = self._stamp(db, name, window)
        if not before:
            return read()
        if scripts and self._candidates(session, terms, before, started, span, None, scripts=True) == []:
            if self._same(before, self._stamp(db, name, window)):
                voice_trace.mark('db_cache', 0, round((time.monotonic()-started)*1000, 3), 11)
                return []
            return read()
        if not scripts and article_limit:
            selected = self._candidates(session, terms, before, started, span, article_limit)
            if selected is not None:
                rows = read(selected) if selected else []
                if self._same(before, self._stamp(db, name, window)):
                    voice_trace.mark('db_article', 1 if selected else 2, len(terms), len(rows))
                    return rows
                return read()
        if not terms:
            return read()
        # 書込なしで変化するのは期限切れで空になる本文だけ。「題名 + 空白」は
        # 残るので、時計が進む限り部分一致が0行から増えることはない。
        if not scripts and article_limit and timed:
            prior = timed
        hit = (prior and prior[0] == key and 0 <= started - prior[1] < _TTL
               and self._same(prior[2], before))
        # 読み上げ時刻は候補を絞るためだけ。本文の期限・検索語・権限は毎回ビューで再照合。
        # 上限に達した場合は、期限切れで次点が上がり得るため使えない。
        narrowed = hit and timed is not None
        rows = read(timed[3]) if narrowed else ([] if hit else read())
        if not scripts:
            voice_trace.mark('db_article', 1 if narrowed else 2 if hit else 0, len(terms), len(rows))
        if rows:
            if scripts or not article_limit or len(rows) >= article_limit:
                return read() if narrowed else rows
            clocks = tuple(row[0] for row in rows)
            if (any(type(x) not in (float, int) or not math.isfinite(x) for x in clocks)
                    or len(set(clocks)) != len(clocks)):
                return read() if narrowed else rows
        # READ COMMITTEDのまま検索の前後で権限・可視性・時計を照合。
        # 再利用時の照合中に変更があれば、ここでも原本に戻る。期限は延長しない。
        after = self._stamp(db, name, window)
        origin = prior[1] if hit else started
        now = time.monotonic()
        if not self._same(before, after) or not 0 <= now - origin < _TTL:
            return read() if hit else rows
        with self._lock:
            if self._latest.get(slot) is ticket:
                if rows:
                    self._clocks[slot] = (key, origin, after, clocks)
                else:
                    self._empty[slot] = (key, origin, after)
        if hit:
            voice_trace.mark('db_cache', len(rows), round((now-started)*1000, 3),
                             3 if narrowed else 11 if scripts else 10)
        return rows


class MaterialPreview:
    """一発話だけの番組資料。検索中の結果自体に送信権限を持たせない。"""

    def __init__(self, store, input_id, session, developer_id, query, continuation, limit, max_chars):
        self.store = store
        self.input_id = input_id
        self.session = session
        self._request = (developer_id, query, continuation, limit, max_chars)
        self._saved = None
        self.reused = False
        self._usage = None
        self._program = None
        self.program_reused = False
        self._spoken = None
        self._checking = False
        self.plan_reused = False

    def spoken(self):
        """認証済みの同じ全文と続きだけ。検索の要否と対象節は時刻にもDBにも依存しない。"""
        if self._spoken is None:
            _, query, continuation, _, _ = self._request
            self._spoken = dr.spoken_query(query, continuation)
        else:
            self.plan_reused = True
        return self._spoken

    def for_recheck(self):
        """送信前の照合は確定用の保存枠を消費・更新しない。"""
        check = copy(self)
        check._checking = True
        check.reused = False
        check.program_reused = False
        return check

    def confirmed(self, check):
        """確定に使えた種類だけを送信前照合に引き継ぐ。別の世代や入力の候補を復活させない。"""
        if not self.reused:
            check._saved = None
        if not self.program_reused:
            check._program = None
        return check if self.reused or self.program_reused else None

    def save_usage(self, binding, rows):
        if not self._checking:
            self._usage = (binding, time.monotonic(), rows)

    def take_usage(self, db, binding, source_id):
        """同一入力の確定時だけ、先行予約を含まない照会値を引き継ぐ。"""
        saved, self._usage = self._usage, None
        if (saved is None or self._checking or saved[0] != binding
                or not 0 <= time.monotonic() - saved[1] < _TTL):
            return None
        if db.execute("""SELECT 1 FROM developer_inputs WHERE id=? AND session=? AND source_event_id=?
                          AND input_state='accepted' AND kind='audio' AND mode='cloud'""",
                      (self.input_id, self.session, source_id)).fetchone():
            return saved[2]

    def save_program(self, window, condition, epoch, started, rows):
        if not self._checking:
            self._program = (window, condition, epoch, started, tuple(dict(row) for row in rows))

    def take_program(self, window, condition, epoch, source_id):
        self.program_reused = False
        saved, self._program = self._program, None
        if (epoch is None or saved is None or (source_id is None and not self._checking)
                or saved[:3] != (window, condition, epoch) or not 0 <= time.monotonic() - saved[3] < _TTL):
            return None
        self.program_reused = True
        return [dict(row) for row in saved[4]]

    def matches(self, store, developer_id, query, continuation, limit, max_chars):
        return (self.store is store and self._request == (developer_id, query, continuation, limit, max_chars))

    def _stamp(self, db, source_id):
        # 両関数は権限付きのビューを確認し、読取専用の同一スナップショットでだけ値を返す。
        # 記事・原稿の一方だけを更新した場合も、表示順や件数が変わる可能性がある。
        query = """SELECT a.epoch,s.epoch,a.checked_at,a.valid_through
                   FROM ray_article_window_v1() a CROSS JOIN ray_script_window_v1() s"""
        params = ()
        if source_id is not None:
            query += """ WHERE EXISTS (
                SELECT 1 FROM developer_inputs WHERE id=? AND session=? AND source_event_id=?
                AND input_state='accepted' AND kind='audio' AND mode='cloud')"""
            params = (self.input_id, self.session, source_id)
        try:
            with db.connection.transaction():
                return db.execute(query, params).fetchone()
        except sqlite3.Error:
            # 片方が使えない、または撤去中なら保存点を戻して通常検索に任せる。
            return None

    def collect(self, db, condition, items, search):
        """元の検索が絞り込んだ記事と原稿だけを保持する。番組集計の世代は独立している。"""
        if self._checking:
            rows = self.reuse(db, condition, None)
            if rows is None:
                search()
            else:
                items.extend(rows)
            return
        self.reused = False
        self._saved = None
        started = time.monotonic()
        stamp = self._stamp(db, None)
        search()
        if stamp is None:
            return
        # material() の最終上位10件より下のものは他の資料を足しても残らない。
        best = sorted(items, key=lambda row: row[:2], reverse=True)[:10]
        if len(best) > self._request[3] or sum(len(row[2]['text']) for row in best) > self._request[4]:
            return
        self._saved = (condition, started, stamp, tuple((w, ts, dict(data)) for w, ts, data in best))

    def reuse(self, db, condition, source_id):
        self.reused = False
        saved, self._saved = self._saved, None
        started = time.monotonic()
        if (saved is None or (source_id is None and not self._checking) or saved[0] != condition
                or not 0 <= started - saved[1] < _TTL):
            return None
        stamp = self._stamp(db, source_id)
        _, _, previous, rows = saved
        if (not stamp or stamp[:2] != previous[:2] or stamp[2] < previous[2]
                or (previous[3] is not None and stamp[2] >= previous[3])):
            return None
        self.reused = True
        voice_trace.mark('db_cache', len(rows), round((time.monotonic() - started)*1000, 3), 5)
        return tuple((weight, stamp, dict(item)) for weight, stamp, item in rows)


class Candidates:
    """PostgreSQLで毎回世代と権限を確認する。Redisだけで「該当なし」と判定しない。"""

    def __init__(self, owner, cache=None):
        self.owner = owner
        self.cache = cache
        self.stats = Counter()
        # 先読み直後の照合用。検索語や本文は保持せず、同一プロセス内の最大8条件に限定。
        self._recent = deque(maxlen=8)

    def _key(self, condition):
        data = json.dumps([self.owner, condition.terms, condition.span], separators=(',', ':'))
        return self.cache.prefix + 'article:v1:' + self.cache.opaque(data)

    def _get(self, key):
        raw = self.cache.call('article_read', lambda db: db.get(key))
        if not isinstance(raw, bytes) or not (56 <= len(raw) <= 56 + 16 * _MAX_IDS) or (len(raw)-56) % 16:
            return None, None
        tag, data = raw[:32], raw[32:]
        if not hmac.compare_digest(tag, hmac.digest(self.cache.key, key.encode() + data, 'sha256')):
            self.stats['invalid'] += 1
            return None, None
        if not 0 <= time.monotonic() - struct.unpack('!d', data[:8])[0] < _TTL:
            return None, None
        return UUID(bytes=data[8:24]), [UUID(bytes=data[i:i+16]) for i in range(24, len(data), 16)]

    def _put(self, key, epoch, ids):
        data = struct.pack('!d', time.monotonic()) + epoch.bytes + b''.join(i.bytes for i in ids)
        raw = hmac.digest(self.cache.key, key.encode() + data, 'sha256') + data
        self.cache.call('article_write', lambda db: db.set(key, raw, ex=_TTL))

    def select(self, db, condition, *, current=None):
        result = self.resolve(db, condition, current=current)
        return result[0] if result is not None else None

    def resolve(self, db, condition, *, current=None, window=False):
        began = time.monotonic()
        key = self._key(condition) if self.cache else None
        local = window or bool(getattr(getattr(self, 'window', None), 'ready', None))
        if key and local:
            old, ids = next(((epoch, ids) for code, at, epoch, ids in reversed(self._recent.copy())
                             if code == key and 0 <= began - at < _TTL), (None, None))
        else:
            old, ids = self._get(key) if key else (None, None)
        lo, hi = condition.span or (None, None)
        # 任意索引の未導入、撤去中、停止時は呼び出し元の従来の照会を妨げない。
        # 保存点から戻せない接続障害は通常通り照会全体で扱う。
        try:
            with db.connection.transaction():
                row = db.execute(
                    _WINDOW if window else _LOOKUP, (list(condition.terms), lo, hi, old, ids)
                ).fetchone()
                if row is None:
                    return None
                epoch, hit, candidates, clocks = row[:4]
        except sqlite3.Error:
            voice_trace.mark('db_fallback')
            self.stats['fallback'] += 1
            return None
        voice_trace.mark('db_cache' if hit else 'db_search', len(candidates) if candidates else 0,
                         round((time.monotonic()-began)*1000, 3), 3 if local else int(bool(self.cache)))
        self.stats['reused' if hit else 'searched'] += 1
        if current is not None and not current():
            self.stats['discarded'] += 1
            return None
        if not hit and key and len(candidates) <= _MAX_IDS:
            if local:
                self._recent.append((key, began, epoch, list(candidates)))
            else:
                self._put(key, epoch, candidates)
        return clocks, epoch, row[4] if window else None


def attach(store, site):
    """機能のあるDBだけで有効化。旧版、SQLite、配信の接続には何も追加しない。"""
    with store.connect() as db:
        available, window, program = db.execute("""SELECT to_regprocedure(
            'ray_shared.ray_article_candidates_v1(text[],float8,float8,uuid,uuid[])'
            ) IS NOT NULL, to_regprocedure('ray_shared.ray_article_window_v1()') IS NOT NULL,
            to_regprocedure('ray_shared.ray_program_window_v1()') IS NOT NULL""").fetchone()
    if available:
        candidates = Candidates(store.console_owner, site.article_cache())
        if window and candidates.cache:
            try:
                from ravora.article_window import ArticleWindow
            except ImportError:
                logging.getLogger(__name__).warning('ARTICLE_WINDOW_UNAVAILABLE')
            else:
                candidates.window = ArticleWindow(candidates)
                candidates.window.prepare(store)
                from ravora.script_window import LocalScriptIndex
                candidates.scripts = LocalScriptIndex(candidates)
                candidates.scripts.prepare(store)
        if program and candidates.cache:
            try:
                from ravora.program_window import ProgramWindow
            except ImportError:
                logging.getLogger(__name__).warning('PROGRAM_WINDOW_UNAVAILABLE')
            else:
                candidates.program = ProgramWindow(candidates)
        store.article_candidates = candidates
    else:
        store.empty_documents = EmptyDocuments(store.console_owner)


def _window_request(fragment, when):
    # 仮表示は単体で判定。重なる窓をつなげて検索語を捏造しない。
    if not fragment or len(fragment) > 1000:
        return None
    request = dr.spoken_query(fragment)
    if not request.search:
        return None
    query = request.text
    kinds = dr.categories(query)
    terms = dr.spoken_terms(query)
    span = dr.date_span(query, when)
    if span == (0, 0):
        return None
    if not kinds and span:
        kinds.add('status')
    return query, kinds, terms, span


def _article_condition(query, kinds, terms, span):
    subject = dr.article_subject(query, kinds, terms)
    if subject and not subject.groups:
        return None
    if not dr.needs_articles(kinds, terms):
        return None
    return Condition.of(subject.terms if subject else terms, span)


def condition_for_window(fragment, when):
    request = _window_request(fragment, when)
    return _article_condition(*request) if request else None


def prefetchable(index, fragment, when, program=None):
    """発話末の先読みだけを広げる。100 msごとの記事候補照会には集計を加えない。"""
    articles = getattr(index, 'window', None)
    program = program or getattr(index, 'program', None)
    if not articles and not program:
        return False
    request = _window_request(fragment, when)
    if not request:
        return False
    if program and request[1].intersection({'status', 'plans', 'news'}):
        return True
    return bool(articles and _article_condition(*request))


class WindowHints:
    """意味検索があれば新着時、それ以外は100 ms境界で判定。実行中と待機は各1件。"""

    def __init__(self, store, key, session, current, metrics):
        self.store, self.key, self.session, self.current = store, key, session, current
        self.stats = metrics['article_windows'] = Counter()
        self.semantic = getattr(store.article_candidates, 'semantic', None)
        if hasattr(self.semantic, 'for_input'):
            self.semantic = self.semantic.for_input(key, session)
        self.tick = self.through = self.generation = 0
        self.full = False
        self.condition = self.pending = self.task = None
        self.processed = False
        self.blocked = False
        self.started = 0

    def invalidate(self):
        self.generation += 1
        self.condition = self.pending = None

    def observe(self, fragment, through, sent, *, full=False):
        # 同じ時点の短窓より全文を優先。過去の全文で現在の窓を巻き戻さない。
        if (self.blocked or not self.current() or not 0 < through <= sent
                or through < self.through or (through == self.through and (not full or self.full))):
            return
        self.through, self.full = through, full
        if not fragment.strip():
            self.invalidate()
            self.fragment = ''
            self.processed = True
            return
        if len(fragment) > 1000 or dr.held(fragment) or dr.source_block_reason(fragment):
            self.close()
            self.stats['blocked'] += 1
            return
        if dr._CORRECTION.search(dr.clean(fragment)):
            self.invalidate()
        self.fragment = fragment
        self.processed = False
        self.stats['updates'] += 1
        if self.semantic is not None:
            self._schedule(sent)

    def advance(self, sent):
        tick = int(sent // 100)
        if self.blocked or tick <= self.tick or not self.current():
            return
        self.stats['ticks'] += tick - self.tick
        self.tick = tick
        self._schedule(sent)

    def _schedule(self, sent):
        if self.through == 0 or self.processed or sent - self.through > 1200:
            return
        self.processed = True
        if self.pending:
            self.stats['coalesced'] += 1
        self.pending = (self.generation, self.fragment, sent)
        if not self.task or self.task.done():
            self.task = asyncio.create_task(self._serve())

    def _search(self, generation, fragment, condition):
        def active():
            return not self.blocked and self.generation == generation and not self.pending and self.current()
        if not active() or not self.store._active_audio(self.key, self.session) or not active():
            return None
        # 同じ入力の世代に結び付ける。CPU推論中はDB接続を占有しない。
        semantic_ready = False
        if self.semantic is not None:
            semantic_ready = self.semantic.prefetch(None, fragment, condition.span, current=active)
            if not active():
                return None
            if getattr(self.store.article_candidates, 'view_only', False):
                return semantic_ready
        with self.store.connect() as db:
            db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            db.execute("SET LOCAL statement_timeout='70ms'")
            db.execute("SET LOCAL lock_timeout='20ms'")
            return self.store.article_candidates.select(db, condition, current=active) is not None or semantic_ready

    async def _serve(self):
        while self.pending and self.current() and not self.blocked:
            generation, fragment, sent = self.pending
            self.pending = None
            try:
                # 形態素辞書の初回ロード中にもマイクの受付を続ける。
                condition = await asyncio.to_thread(condition_for_window, fragment, time.time())
                if generation != self.generation or self.pending or not self.current():
                    self.stats['superseded'] += 1
                    continue
                if not condition:
                    continue
                self.stats['eligible'] += 1
                # 語順、対象、否定が変われば同じ語句集合でも意味検索を更新。
                signature = condition
                if self.semantic is not None:
                    from ravora.article_semantic import _topic
                    signature = (condition, _topic(fragment))
                if signature == self.condition and sent - self.started < 1000 * _TTL:
                    self.stats['same'] += 1
                    continue
                self.stats['changed'] += 1
                with voice_db_trace.stage(3):
                    ok = await asyncio.to_thread(self._search, generation, fragment, condition)
                # 完了直後に次の窓が届いても、成功した検索の条件だけは覚えておく。
                # 次の窓が同じかは上の署名で判定。取り消し・失敗は再利用しない。
                if generation != self.generation or not self.current() or (self.pending and not ok):
                    self.stats['superseded'] += 1
                    continue
                if ok:
                    self.condition, self.started = signature, sent
            except Exception:
                self.stats['errors'] += 1
                logging.getLogger(__name__).warning('ARTICLE_PREFETCH_UNAVAILABLE')
            else:
                self.stats['ready' if ok else 'skipped'] += 1

    def close(self):
        self.blocked = True
        self.invalidate()
        self.fragment = ''
        if self.task and not self.task.done():
            self.task.cancel()
