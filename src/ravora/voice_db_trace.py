"""本人用の発話中に実行したDB操作。接続先、SQL、引数、結果、キャッシュキーは公開しない。"""

from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import re
import sqlite3
from time import monotonic_ns

from ravora import voice_trace


# 画面と共有する番号は末尾に追加する。固定名に一致しないものは「その他」。
TABLES = """
    other developer_inputs conversation_turns developer_memory_sources source_events
    utterances memory_items memory_sources memory_episodes memory_jobs memory_retrievals
    character_profiles character_memories character_experiences character_preference_history
    dialogue_hooks ray_memories notes profile_notes ray_speech_profile ray_speech_history ray_spoken_tastes
    api_usage provider_calls speech_usage early_reaction_calls input_reaction_claims reaction_stage_claims
    ray_aux_items context_retrievals semantic_retrievals action_events
    ray_console_broadcasts ray_console_articles ray_console_scripts ray_console_backgrounds
    ray_console_trends ray_console_topics ray_console_lineup ray_console_voice
    ray_console_plans ray_console_results ray_console_usage ray_console_requests
    ray_console_synthesis ray_console_spend ray_article_candidates_v1
    information_schema.tables information_schema.columns pg_catalog.pg_class sqlite_master
    schema_migrations ray_postgres_meta ray_article_window_v1 ray_script_window_v1 ray_voice_month_v1
    ray_console_design ray_program_window_v1 pg_catalog.pg_current_snapshot pg_catalog.pg_stat_xact_user_tables
""".split()
CACHE = """
    other article_read article_write vector_lookup vector_write state current
    queued dequeued queue_closed remember previous forgotten stop article_body_read article_body_write script_test script_store meter_read meter_write
    program_read program_write
""".split()
_TABLE = {name: i for i, name in enumerate(TABLES)}
_CACHE = {name: i for i, name in enumerate(CACHE)}
_CONSTANT = re.compile(r"""'(?:[^']|'')*'|--[^\n]*|/\*.*?\*/""", re.S)
_RELATION = re.compile(r'\b(?:from|join|into|update(?:\s+or\s+\w+)?)\s+"?([a-z_][a-z_0-9.]*)')
_VERB = {'select': 1, 'with': 1, 'insert': 2, 'replace': 2, 'update': 3, 'delete': 4,
         'begin': 5, 'commit': 6, 'rollback': 7, 'pragma': 8, 'set': 8}
_PHASE = ContextVar('voice_database_stage', default=0)
# x = 表・機能の番号、y = マイクロ秒、z = 接続区分・段階・操作・結果の順に1桁ずつ。
OK, FOUND, EMPTY, ERROR, SKIP = range(5)
# 表IDと重ならない番号で、接続取得と、暗黙の確定・取消を含む返却を識別する。
ACQUIRE, RELEASE, ABORT, CLOSE, COMMIT, ROLLBACK = -1, -2, -3, -4, -5, -6


@contextmanager
def stage(number):
    token = _PHASE.set(number)
    try:
        yield
    finally:
        _PHASE.reset(token)


def _publish(kind, start, target, action, result, scope=0, *, end=None):
    flow = voice_trace.current()
    if flow is None or flow.closed:
        return
    end = monotonic_ns() if end is None else end
    detail = scope * 1000 + _PHASE.get() * 100 + action * 10 + result
    flow.mark(kind, target, round((end - start) / 1000, 3), detail,
              branch=voice_trace.branch(), at=end / 1e6)


def select_source(query):
    """SELECT句内のEXISTS等で読んだ補助表を主な参照先として表示しない。値は除去済み。"""
    fallback = ''
    for match in _RELATION.finditer(query):
        relation = match[1]
        if not fallback:
            fallback = relation
        if query.count('(', 0, match.start()) == query.count(')', 0, match.start()):
            return relation
    return fallback


def sql(kind):
    """ドライバのexecute呼び出しのみ。パラメーターやカーソルの中は見ない。"""
    def decorate(method):
        @wraps(method)
        def measure(self, *args, **kwargs):
            flow = voice_trace.current()
            if flow is None or flow.closed:
                return method(self, *args, **kwargs)
            result = ERROR
            start = monotonic_ns()
            try:
                value = method(self, *args, **kwargs)
                result = OK
                return value
            finally:
                end = monotonic_ns()
                try:
                    statement = args[0] if args else kwargs.get('statement')
                    name = action = 0
                    if type(statement) is str and statement:
                        query = _CONSTANT.sub(' ', statement[:8192]).lstrip().lower().replace('"', '')
                        verb = query.split(None, 1)[0] if query else ''
                        action = _VERB.get(verb, 0)
                        if verb == 'select' and 'select ' in query[6:]:
                            relation = select_source(query)
                            name = _TABLE.get(relation) or _TABLE.get(relation.rsplit('.', 1)[-1], 0)
                        elif action in (1, 2, 3, 4):
                            for match in _RELATION.finditer(query):
                                relation = match[1]
                                name = _TABLE.get(relation) or _TABLE.get(relation.rsplit('.', 1)[-1], 0)
                                if name:
                                    break
                    _publish(kind, start, name, action, result, getattr(self, 'trace_scope', 0), end=end)
                except Exception:
                    flow.journal.errors += 1
        return measure
    return decorate


def policy(store, flow):
    """入力開始時の構成。疎通操作を足さず、実際のアクセスとは分ける。"""
    candidates = getattr(store, 'article_candidates', None)
    redis = getattr(candidates, 'cache', None)
    article = getattr(getattr(candidates, 'window', None), 'ready', None)
    script = getattr(getattr(candidates, 'scripts', None), 'ready', None)
    program = getattr(store, 'program_window', None) or getattr(candidates, 'program', None)
    flow.mark('db_policy', int(candidates is not None), int(redis is not None),
              int(bool(article)) | (2 * int(bool(script))) | (4 * int(program is not None)))


def cache(name, start=None, *, value=None, failed=False):
    """GETでの存在確認のみ。署名・期限・世代の照合と採用は別に観測する。"""
    flow = voice_trace.current()
    if flow is None or flow.closed:
        return
    end = monotonic_ns()
    try:
        status = OK
        if start is None:
            status = SKIP
        elif failed:
            status = ERROR
        elif name in ('article_body_read', 'script_test'):
            status = FOUND if value and all(value) else EMPTY
        elif name=='meter_read':
            status = FOUND if value else EMPTY
        elif name in ('article_read', 'program_read', 'vector_lookup', 'previous', 'dequeued'):
            status = EMPTY if value is None else FOUND
        elif name == 'current':
            status = FOUND if value and all(value) else EMPTY
        _publish('db_redis', end if start is None else start, _CACHE.get(name, 0), 0, status, end=end)
    except Exception:
        flow.journal.errors += 1


def _timed(kind, target, scope, function, *args, **kwargs):
    if voice_trace.current() is None:
        return function(*args, **kwargs)
    status = ERROR
    start = monotonic_ns()
    try:
        value = function(*args, **kwargs)
        status = OK
        return value
    finally:
        _publish(kind, start, target, 0, status, scope)


def finish_pg(session, function, *, commit):
    return _timed('db_pg', COMMIT if commit else ROLLBACK, getattr(session, 'trace_scope', 0), function)


class _Loan:
    def __init__(self, manager, scope):
        self.manager = manager
        self.scope = scope

    def __enter__(self):
        return _timed('db_pg', ACQUIRE, self.scope, self.manager.__enter__)

    def __exit__(self, kind, exc, tb):
        return _timed('db_pg', ABORT if kind else RELEASE, self.scope,
                      self.manager.__exit__, kind, exc, tb)


def loan(manager, scope):
    return _Loan(manager, scope) if voice_trace.current() is not None else manager


class _Cursor(sqlite3.Cursor):
    execute = sql('db_sqlite')(sqlite3.Cursor.execute)
    executemany = sql('db_sqlite')(sqlite3.Cursor.executemany)


class _SQLite(sqlite3.Connection):
    def cursor(self, factory=_Cursor):
        return super().cursor(factory)

    def execute(self, *args, **kwargs):
        return self.cursor().execute(*args, **kwargs)

    def executemany(self, *args, **kwargs):
        return self.cursor().executemany(*args, **kwargs)

    def close(self):
        return _timed('db_sqlite', CLOSE, 0, super().close)

    def commit(self):
        return _timed('db_sqlite', RELEASE, 0, super().commit)

    def rollback(self):
        return _timed('db_sqlite', ABORT, 0, super().rollback)

    def __exit__(self, kind, exc, tb):
        return _timed('db_sqlite', ABORT if kind else RELEASE, 0, super().__exit__, kind, exc, tb)


def sqlite_connection(path, **options):
    if voice_trace.current() is None:
        return sqlite3.connect(path, **options)
    return _timed('db_sqlite', ACQUIRE, 0, sqlite3.connect, path, factory=_SQLite, **options)
