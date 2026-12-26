"""日本語配信で共有しているパラメータ付きSQLの差を吸収する。入力値はSQLに埋め込まない。"""

from functools import lru_cache
import json
import re


_INTEGER = frozenset(
    """
    openai_reserved_microusd luna_settled_microusd luna_cost_nanousd luna_cache_write_tokens
    luna_output_limit luna_slot ja_news_prep_slot ja_prewrite_slot feature_slot
    reply_reserved_microusd reply_reservation_before_settle
    aux_reserved_usd_micros gemini_memory_hold gemini_attempts sentence chunk
""".split()
)
_FLOAT = {
    'luna_sent_at',
    'gemini_sent_at',
    'manual_broadcast_end',
    'provider_billed_seconds',
    'turn_to_program_signal_ms',
    'first_pcm_ms',
    'first_text_ms',
    'first_audio_ready_ms',
    'clock_started_at',
}
_FLAG = {'cohost_bit', 'brief_end', 'brief_played', 'gemini_viewer'}
_EXTRACT = re.compile(r"json_(extract|type)\(([\w.]+),\s*'\$\.([\w.]+)'\)", re.I)
_SET = re.compile(r"json_set\((summary|metrics),\s*((?:'\$\.\w+',\s*\?\s*,?\s*)+)\)", re.I)
_PARAM = re.compile(r"'(?:''|[^'])*'|\?")
_CAST = ('held', 'charged', 'amount', 'sent')


def _field(m):
    action, column, path = m.groups()
    name = path.split('.')[-1]
    field = f"({column}::jsonb #> '{{{path.replace('.', ',')}}}')"
    if action == 'type':
        return f'jsonb_typeof({field})'
    if column == 'p.summary' and name in ('aux_budget_month', 'aux_reserved_usd_micros'):
        return 'p.aux_month' if name == 'aux_budget_month' else 'p.aux_held'
    if name in _INTEGER or path == 'session_window.revision':
        return f'ray_integer({field})'
    if name in _FLOAT:
        return f'ray_seconds({field})'
    if name in _FLAG:
        return f"""(CASE {field} WHEN 'true'::jsonb THEN 1 WHEN 'false'::jsonb THEN 0
                   ELSE ({field} #>> '{{}}')::integer END)"""
    return f"({column}::jsonb #>> '{{{path.replace('.', ',')}}}')"


def _object(m):
    column, assignments = m.groups()
    fields = []
    for key in re.findall(r"'\$\.(\w+)'", assignments):
        kind = 'bigint' if key in _INTEGER else 'double precision' if key in _FLOAT else 'text'
        fields.append(f"'{key}',?::{kind}")
    return f"({column}::jsonb || jsonb_build_object({','.join(fields)}))::text"


@lru_cache(maxsize=512)
def translate(statement):
    """共通経路が使う固定形式のみを扱う。未対応の関数等はエラーにして送信を止める。"""
    sql = statement.strip().rstrip(';')
    # 既存の読み取り専用集計(v13)はWHEREでSELECTの別名を参照する。
    if sql.startswith("SELECT json_extract(summary,'$.ja_news_prep_slot') AS slot,"):
        sql = sql.replace('AND slot IS NOT NULL', "AND json_extract(summary,'$.ja_news_prep_slot') IS NOT NULL")
    sql = sql.replace("group_concat(text,' ')", "string_agg(text,' ')")
    if sql.upper() == 'PRAGMA USER_VERSION':
        return 'SELECT sqlite_version FROM ray_postgres_meta WHERE version=1'
    timeout = re.fullmatch(r'PRAGMA busy_timeout\s*=\s*(\d+)', sql, re.I)
    if timeout:
        return f"SET LOCAL lock_timeout='{max(1, int(timeout[1]))}ms'"
    if re.match('INSERT OR IGNORE INTO ', sql, re.I):
        sql = 'INSERT INTO ' + sql[len('INSERT OR IGNORE INTO ') :] + ' ON CONFLICT DO NOTHING'
    if sql.startswith('INSERT INTO semantic_retrievals ') and 'ON CONFLICT(turn_id)' in sql:
        # 先に返信の生成に使った判定は、後から届いた参照なしの記録で置き換えない。
        sql = sql.replace('excluded.call_id,call_id)', 'excluded.call_id,semantic_retrievals.call_id)')
        sql = sql.replace('WHEN used_for_generation=', 'WHEN semantic_retrievals.used_for_generation=')
        sql = sql.replace('AND call_id IS NOT NULL', 'AND semantic_retrievals.call_id IS NOT NULL')
        sql = sql.replace('THEN decision ELSE', 'THEN semantic_retrievals.decision ELSE')
        sql = sql.replace('MAX(used_for_generation,', 'greatest(semantic_retrievals.used_for_generation,')
    for table in ('context_retrievals', 'memory_retrievals'):
        if sql.startswith('INSERT INTO ' + table):
            sql = sql.replace('excluded.call_id,call_id)', f'excluded.call_id,{table}.call_id)')
            sql = sql.replace('MAX(context_prepared,', f'greatest({table}.context_prepared,')
    if sql.startswith('INSERT INTO studio_chat_intervals'):
        sql = sql.replace('MAX(ended,excluded.ended)', 'greatest(studio_chat_intervals.ended,excluded.ended)')
    sql = sql.replace(
        'SUM(min(posts,3)+min(replies,2)),max(replies>0)',
        'sum(least(posts,3)+least(replies,2))::bigint,bool_or(replies>0)',
    )
    sql = sql.replace(
        'HAVING min(s.viewer_key=a.viewer_key AND', 'HAVING bool_and(s.viewer_key=a.viewer_key AND'
    )
    sql = sql.replace(
        '(s.received_at,s.rowid)<(a.received_at,a.rowid))=1',
        '(s.received_at,s.rowid)<(a.received_at,a.rowid)) IS TRUE',
    )
    sql = re.sub(r'\? IS (NOT )?NULL', r'?::text IS \1NULL', sql, flags=re.I)
    # 集計MAXは変換しない。
    sql = re.sub(
        r'\bMAX\((attempted|ended|selected|name_missing|updated_at|expires_at|[0-9]+),', r'greatest(\1,', sql, flags=re.I
    )
    sql = re.sub(r'\bIS\s+\?', 'IS NOT DISTINCT FROM ?', sql, flags=re.I)
    sql = re.sub(r'\bIS NOT\s+\?', 'IS DISTINCT FROM ?', sql, flags=re.I)
    sql = re.sub(r'(\w+(?:\.\w+)?)\s*=\s*\? COLLATE NOCASE', r'lower(\1)=lower(?)', sql, flags=re.I)
    if 'value->>' in sql:
        sql = re.sub(r'i\.received>=a\.value->>([23])', r'i.received>=ray_seconds(a.value->\1)', sql)
        sql = sql.replace(
            'FROM json_each(?) a CROSS JOIN', 'FROM jsonb_array_elements(?::jsonb) AS a(value) CROSS JOIN'
        )
        sql = sql.replace('FROM json_each(?)', 'FROM jsonb_array_elements(?::jsonb) AS items(value)')
    sql = re.sub(r' INDEXED BY (?:memory_owner_rank|memory_owner_recent|conversation_source)\b', '', sql)
    sql = sql.replace(
        "m.topic_key IS NOT 'reply_style_banter'", "m.topic_key IS DISTINCT FROM 'reply_style_banter'"
    )
    sql = sql.replace(
        "json_remove(summary,'$.luna_answer_sha256')", "(summary::jsonb - 'luna_answer_sha256')::text"
    )
    sql = re.sub(
        r"json_set\(summary,\s*'\$\.(\w+)',([0-9]+)\)",
        r"(summary::jsonb || jsonb_build_object('\1',\2))::text",
        sql,
    )
    sql = re.sub(r'json_each\((\?|[\w.]+)\)', r'jsonb_array_elements_text(\1::jsonb) AS items(value)', sql)
    sql = re.sub(r'json_valid\(([\w.]+)\)', r'\1 IS JSON', sql)
    sql = re.sub(r"json_extract\(([\w.]+),'\$\[0\]'\)", r"(\1::jsonb ->> 0)", sql)
    sql = re.sub(
        r"strftime\('%Y-%m',([\w.]+),'unixepoch','[+]9 hours'\)",
        r"to_char(to_timestamp(\1) AT TIME ZONE 'Asia/Tokyo','YYYY-MM')",
        sql,
    )
    sql = re.sub(
        r"json_set\(metrics,\s*'\$\.([\w.]+)',\s*json\(\?\)\)",
        lambda m: "jsonb_set(metrics::jsonb,'{" + m[1].replace('.', ',') + "}',?::jsonb)::text",
        sql,
    )
    sql = _SET.sub(_object, sql)
    sql = _EXTRACT.sub(_field, sql)
    # JEVの使用量確定時も共通のgemini_budget.settleが呼び出される。
    sql = re.sub(
        r"json_set\(summary,\s*'\$\.reply_reservation_before_settle',ray_integer\(.+?\),\s*"
        r"'\$\.reply_reserved_microusd',\s*(.*?)\)\s+FROM api_usage AS a",
        r"""(summary::jsonb || jsonb_build_object(
                   'reply_reservation_before_settle',summary::jsonb->'reply_reserved_microusd',
                   'reply_reserved_microusd',\1))::text FROM api_usage AS a""",
        sql,
        flags=re.S,
    )
    sql = re.sub(
        r"json_set\(metrics,\s*'\$\.conversation_series.article.brief_played',json\('true'\)\)",
        "jsonb_set(metrics::jsonb,'{conversation_series,article,brief_played}','true')::text",
        sql,
    )
    for col in _CAST:
        sql = sql.replace(
            f'typeof({col})',
            f"""(CASE WHEN {col} IS NULL THEN 'null'
            WHEN pg_typeof({col}) IN ('bigint'::regtype,'integer'::regtype,'smallint'::regtype) THEN 'integer'
            WHEN pg_typeof({col}) IN ('double precision'::regtype,'real'::regtype) THEN 'real'
            ELSE 'other' END)""",
        )
    return _PARAM.sub(lambda m: '%s' if m[0] == '?' else m[0], sql.replace('%', '%%'))


def bind(statement, params):
    """既存の全文照合は引用済みのOR検索。候補と順位に同じ検索文を束縛する。"""
    # 1配信のセッションは通常1個。jsonb_array_elements_text の行数推定で
    # 配信ごとに全期間の課金台帳を走査しないよう、IDを配列として直接束縛する。
    if len(params) == 1 and 'session IN (SELECT value FROM json_each(?))' in statement:
        ids = json.loads(params[0])
        if not isinstance(ids, list) or not all(isinstance(item, str) for item in ids):
            raise ValueError('INVALID_SESSION_LIST')
        statement = statement.replace('session IN (SELECT value FROM json_each(?))', 'session = ANY(?::text[])')
        params = (ids,)
    sql = translate(statement)
    if '_fts MATCH' in sql:
        if 'memory_fts MATCH' in sql:
            kind, fields = 'memory_fts', "m.summary||' '||m.tags"
            sql = sql.replace(
                'memory_fts CROSS JOIN memory_items m ON m.rowid=memory_fts.rowid', 'memory_items m'
            )
        else:
            kind, fields = 'conversation_fts', "t.comment||' '||t.reply"
            sql = sql.replace(' JOIN conversation_fts ON conversation_fts.rowid=v.source_rowid', '')
        vector = f"to_tsvector('simple',{fields})"
        search = "websearch_to_tsquery('simple',%s)"
        pos = sql.index(f'{kind} MATCH %s')
        arg = sql[:pos].count('%s')
        sql = sql.replace(f'{kind} MATCH %s', f'{vector} @@ {search}')
        sql = sql.replace(f'bm25({kind})', f'ts_rank({vector},{search}) DESC')
        params = (*params[:arg], params[arg], *params[arg:])
    return sql, params
