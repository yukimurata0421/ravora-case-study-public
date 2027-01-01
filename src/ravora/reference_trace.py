"""本人の音声入力から資料を選ぶ経路を計測する。入力・パラメータ・取得行は残さない。"""

from ravora import voice_trace, voice_db_trace
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
import re
from time import perf_counter_ns, time_ns

from ravora.developer_views import VIEWS


active = ContextVar('voice_reference_trace', default=None)
_MAX_STEPS = 48
_MAX_PATHS = 4
# グループ名は固定。閲覧者・発言・SQL本文・引数値は画面に出さない。
_GROUPS = {
    1: {'developer_inputs', 'conversation_turns', 'developer_memory_sources'},
    2: {'memory_items', 'ray_memories', 'notes', 'profile_notes', 'ray_console_design',
        'character_profiles', 'character_memories'},
    3: {'ray_article_candidates_v1', 'ray_article_window_v1', 'ray_script_window_v1', 'source_events', 'ray_console_articles',
        'ray_console_scripts', 'ray_console_backgrounds', 'ray_console_trends'},
    4: {'ray_console_broadcasts', 'ray_console_topics', 'ray_console_lineup',
        'ray_console_voice', 'ray_console_plans', 'ray_console_results', 'ray_program_window_v1',
        'pg_catalog.pg_current_snapshot'},
    5: {'ray_console_usage', 'ray_console_requests', 'ray_console_synthesis', 'ray_console_spend'},
    6: {'information_schema.tables', 'settings'},
}
_GROUP = {name: number for number, names in _GROUPS.items() for name in names}
_TABLES = frozenset(VIEWS) | {
    'ray_console_design', 'ray_program_window_v1', 'pg_catalog.pg_current_snapshot',
    'character_profiles', 'character_memories',
    'developer_inputs', 'conversation_turns', 'developer_memory_sources',
    'ray_article_candidates_v1', 'ray_article_window_v1', 'ray_script_window_v1', 'source_events', 'memory_items', 'information_schema.tables', 'ray_memories', 'notes', 'profile_notes',
}
# 値はbind前から受け取らない。固定のSQL内の文字列・数値も置換してから形だけを照合する。
_CONSTANT = re.compile(r"""'(?:[^']|'')*'|"(?:""|[^"])*"|\b\d+(?:\.\d+)?\b""")


def _shape(statement):
    template = ' '.join(_CONSTANT.sub('?', statement).casefold().split())
    source = 'other'
    if template.startswith('select '):
        relation = voice_db_trace.select_source(template).removeprefix('ray_shared.')
        if relation in _TABLES:
            source = relation
    elif template.startswith('set '):
        source = 'settings'
    return source, sha256(template.encode()).hexdigest()[:16]


class _Path:
    def __init__(self):
        self.steps = []
        self.dropped = 0
        self.start = perf_counter_ns()
        self.closed = False

    def record(self, statement, start, rows):
        done = perf_counter_ns()
        # to_threadの呼出元が取り消された後にDBが応答しても、確定した記録は変更しない。
        if self.closed:
            return
        if len(self.steps) >= _MAX_STEPS:
            self.dropped += 1
            return
        source, shape = _shape(statement)
        if voice_trace.current() is not None:
            voice_trace.mark('db_sql', _GROUP.get(source, 0), (done-start)//1000,
                             rows if type(rows) is int else -1)
        self.steps.append(dict(source=source, sql_id=shape, offset_us=(start-self.start)//1000,
                               us=(done-start)//1000, rows=rows))

    def finish(self, stage, status):
        self.closed = True
        elapsed = (perf_counter_ns()-self.start)//1000
        steps = list(self.steps)
        # 経路は順序と文の形だけで識別。実行時刻、所要時間、件数、本人や発話のIDを含めない。
        path = ['ref-v1', stage, *(step['sql_id'] for step in steps)]
        if self.dropped:
            path.append('truncated')
        return dict(stage=stage, status=status, sha256=sha256('/'.join(path).encode()).hexdigest(),
                    us=elapsed, sql_us=sum(s['us'] for s in steps), steps=steps, omitted=self.dropped)


@contextmanager
def capture(metrics, stage, *, dispatched=False, current=None):
    """音声の先読みと確定後照会を別々に記録する。asyncio.to_threadにもスコープを伝える。"""
    if stage not in ('preview', 'final'):
        raise ValueError('UNKNOWN_REFERENCE_STAGE')
    stamp = time_ns()//1_000_000
    path = _Path()
    stage_id = 1 if stage == 'preview' else 2
    voice_trace.mark('db_preview' if stage_id == 1 else 'db_final', int(dispatched))
    token = active.set(path)
    status = 'failed'
    try:
        with voice_db_trace.stage(stage_id):
            yield
        status = 'returned'
    except asyncio.CancelledError:
        status = 'cancelled'
        raise
    finally:
        active.reset(token)
        report = path.finish(stage, status)
        outcome = {'failed': 'db_error', 'returned': 'db_done', 'cancelled': 'db_cancel'}[status]
        voice_trace.mark(outcome, stage_id, len(report['steps'])+report['omitted'], report['sql_us'])
        if report['steps'] or report['omitted']:
            # 指紋はSQLの型と順序のみ。既存の経路照合番号の先頭10桁を付ける。
            voice_trace.mark('db_shape', int(report['sha256'][:10], 16), report['omitted'], stage_id)
        if current is None or current():
            paths = metrics.setdefault('reference_paths', [])
            if len(paths) < _MAX_PATHS:
                paths.append(dict(report, start_ms=stamp, prior_dispatch=bool(dispatched)))
            else:
                metrics['reference_paths_omitted'] = metrics.get('reference_paths_omitted', 0) + 1
