"""オフライン集計。配信の処理や予算判定からDuckDBを呼ばない。"""

from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import time

import psycopg

from ravora import luna_budget, scheduled_budget
from ravora.postgres.migration import schema_digest
from ravora.postgres.store import Session
from ravora.studio_report import INELIGIBLE


# 枠の再開・取り直しを含める。同じセッションを二つの枠に二重計上しない。
_SESSIONS = """
    WITH shows AS (
        SELECT DISTINCT v.scheduled_start, v.session
          FROM twitch_scheduled_sessions v JOIN twitch_schedule_runs r USING(scheduled_start)
         WHERE r.arm='ja-19'
    ), air AS (
        SELECT s.session, min(shows.scheduled_start) AS slot, count(*) AS memberships,
               s.stopped IS NOT NULL AS ended, s.timing_write_losses AS losses
          FROM shows JOIN studio_sessions s USING(session)
         WHERE s.platform='twitch' AND s.mode='cloud' AND s.identity_conflict=0
         GROUP BY s.session
    )
"""

# 本文・視聴者・番組IDを抽出しない。送出先での再生を示すものではない。
_REPLIES = (
    _SESSIONS
    + """
    SELECT i.status<>'removed' AND coalesce(i.intake_reason,'')<>ALL(%s)
              AND coalesce(i.reason,'')<>ALL(%s),
           i.selected=1, i.status='played', i.status='covered',
           coalesce(i.status='played' AND i.first_sample>=0 AND i.end_sample>i.first_sample
              AND i.last_written>=i.first_written AND i.first_written>=i.received,false),
           coalesce(t.status='completed' AND t.played=1 AND t.reply<>'',false),
           coalesce(t.status='source_expired',false),
           (i.first_written-i.received)*1000,
           CASE WHEN t.metrics IS JSON THEN CASE WHEN jsonb_typeof(t.metrics::jsonb->'first_text_ms')='number'
                THEN t.metrics::jsonb->>'first_text_ms' END END,
           CASE WHEN t.metrics IS JSON THEN CASE WHEN jsonb_typeof(t.metrics::jsonb->'first_audio_ready_ms')='number'
                THEN t.metrics::jsonb->>'first_audio_ready_ms' END END
      FROM air JOIN studio_inputs i USING(session)
      LEFT JOIN conversation_turns t ON t.turn_id=i.turn_id
     WHERE i.source='twitch' AND i.test=0
"""
)
_PROVIDERS = """
    SELECT CASE p.provider WHEN 'openai' THEN 'openai' WHEN 'gemini' THEN 'gemini'
                           WHEN 'jev' THEN 'jev' ELSE 'other' END,
           p.attempted=1, p.state='accepted', p.state='outcome_unknown', p.state='dispatched',
           p.luna_held, p.luna_charged,
           CASE WHEN a.mode='cloud' AND a.attempted=1 THEN a.latency_ms END,
           CASE WHEN a.mode='cloud' AND a.attempted=1 THEN a.cost_estimate END
      FROM provider_calls p LEFT JOIN api_usage a ON a.id=p.id AND a.turn_id=p.turn_id
         AND a.provider=p.provider
"""


def _load(pg, db, name, columns, query, params=()):
    # 定義・クエリはこのモジュールの固定値だけ。列単位・分割転送で全件のリスト化を避ける。
    db.execute(f'CREATE TABLE {name} ({columns})')
    fields = {spec.split()[0]: [spec.split()[1]] for spec in columns.split(',')}
    arrays = ','.join(f'unnest(j.{key})' for key in fields)
    query_insert = f'INSERT INTO {name} SELECT {arrays} FROM (SELECT from_json_strict(?, ?) j)'
    with pg.cursor(name='aggregate_batch') as cursor:
        cursor.execute(query, params)
        while rows := cursor.fetchmany(2048):
            batch = dict(zip(fields, zip(*rows, strict=True), strict=True))
            db.execute(query_insert, (json.dumps(batch, allow_nan=False), json.dumps(fields)))


def _one(db, query):
    row = db.execute(query).fetchone()
    return dict(zip((x[0] for x in db.description), row, strict=True))


def _latency(db, field, source):
    # 既存のvoice_evaluation.percentileと同じ nearest rank。欠測と負値は実測0msと区別。
    return _one(
        db,
        f"""WITH samples AS (SELECT try_cast({field} AS DOUBLE) AS x FROM {source})
        SELECT count(*) AS n,round(quantile_disc(x,0.50),3) AS p50,
               round(quantile_disc(x,0.95),3) AS p95,round(quantile_disc(x,0.99),3) AS p99
          FROM samples WHERE isfinite(x) AND x>=0""",
    )


def _aggregate(pg, db, now):
    month = datetime.fromtimestamp(now, timezone(timedelta(hours=9))).strftime('%Y-%m')
    _load(
        pg,
        db,
        'broadcasts',
        'slot BIGINT, memberships BIGINT, ended BOOLEAN, losses BIGINT',
        _SESSIONS + 'SELECT slot,memberships,ended,losses FROM air',
    )
    if db.execute('SELECT count(*) FROM broadcasts WHERE memberships<>1').fetchone()[0]:
        raise ValueError('AMBIGUOUS_SCHEDULE_MEMBERSHIP')
    _load(
        pg,
        db,
        'replies',
        'eligible BOOLEAN, selected BOOLEAN, played BOOLEAN, covered BOOLEAN, '
        'written BOOLEAN, retained BOOLEAN, expired BOOLEAN, output_ms DOUBLE, text_ms VARCHAR, audio_ms VARCHAR',
        _REPLIES,
        (sorted(INELIGIBLE), sorted(INELIGIBLE)),
    )
    _load(
        pg,
        db,
        'calls',
        'provider VARCHAR, attempted BOOLEAN, accepted BOOLEAN, unknown_outcome BOOLEAN, '
        'dispatched BOOLEAN, held BIGINT, settled BIGINT, latency_ms DOUBLE, estimated DOUBLE',
        _PROVIDERS,
    )
    _load(
        pg,
        db,
        'auxiliary',
        'amount BIGINT',
        """
        SELECT amount FROM ray_aux_items WHERE month=%s UNION ALL
        SELECT reserved_microusd FROM twitch_moderation_incidents WHERE budget_month=%s""",
        (month, month),
    )
    shows = _one(
        db,
        """SELECT count(DISTINCT slot) AS slots, count(*) AS sessions,
        count(*) FILTER (WHERE ended) AS ended, count(losses) AS sessions_with_loss_counter,
        sum(losses) AS timing_write_losses FROM broadcasts""",
    )
    coverage = _one(
        db,
        """SELECT count(*) AS received, count(*) FILTER (WHERE eligible) AS eligible,
        count(*) FILTER (WHERE eligible AND selected) AS selected,
        count(*) FILTER (WHERE eligible AND played) AS marked_played,
        count(*) FILTER (WHERE eligible AND covered) AS group_covered,
        count(*) FILTER (WHERE eligible AND written) AS written,
        count(*) FILTER (WHERE eligible AND written AND retained) AS with_completed_turn,
        count(*) FILTER (WHERE eligible AND written AND expired) AS with_expired_source,
        count(*) FILTER (WHERE eligible AND written AND output_ms<=2000) AS within_2s
        FROM replies""",
    )
    # 期限切れの投稿本文は復元しない。送出記録の速度と残存する会話の生成速度で母数を分ける。
    written = 'replies WHERE eligible AND written'
    times = dict(
        receipt_to_first_written_ms=_latency(db, 'output_ms', written),
        turn_to_text_ms=_latency(db, 'text_ms', written + ' AND retained'),
        turn_to_audio_ready_ms=_latency(db, 'audio_ms', written + ' AND retained'),
    )
    charges = _one(
        db,
        """SELECT coalesce(sum(held),0) AS initial_holds,
        coalesce(sum(settled),0) AS settled,
        coalesce(sum(held) FILTER (WHERE settled IS NULL),0) AS retained_holds,
        coalesce(sum(coalesce(settled,held)),0) AS used FROM calls WHERE provider='openai'""",
    )
    aux = db.execute('SELECT coalesce(sum(amount),0) FROM auxiliary').fetchone()[0]
    # 照合は同一の読取スナップショット。ダッシュボードの値で予算判定を置き換えない。
    session = Session(pg)
    authoritative = luna_budget.usage(session, now)
    if (
        charges['initial_holds'] != authoritative['reserved']
        or charges['used'] != authoritative['total']
        or charges['used'] != charges['settled'] + charges['retained_holds']
        or aux != scheduled_budget.auxiliary_used(session, month)
    ):
        raise ValueError('ANALYTICS_CHARGE_MISMATCH')
    providers = {}
    for provider in ('openai', 'gemini', 'jev', 'other'):
        where = f"calls WHERE provider='{provider}' AND attempted"
        row = _one(
            db,
            f"""SELECT count(*) AS attempted, count(*) FILTER (WHERE accepted) AS accepted,
            count(*) FILTER (WHERE unknown_outcome) AS unknown_outcome,
            count(*) FILTER (WHERE dispatched) AS dispatched,
            count(estimated) AS with_estimate, round(sum(estimated),8) AS estimated_usd FROM {where}""",
        )
        row['latency_ms'] = _latency(db, 'latency_ms', where)
        providers[provider] = row
    return dict(
        twitch_ja19=dict(shows=shows, viewer_replies=coverage, latencies=times),
        all_ledger=dict(
            providers=providers, openai_microusd=charges, auxiliary_month_jst=month, auxiliary_microusd=aux
        ),
    )


def _database():
    # duckdbモジュールのグローバル接続がCPU数ぶんのスレッドを確保するのを防ぐ。
    import _duckdb

    config = dict(threads=1, memory_limit='128MB', max_temp_directory_size='0B', enable_external_access=False)
    return _duckdb.connect(':memory:', config=config)


def article_quality(rows):
    """正解位置つきの再生試験だけを採点。本文やケース識別子は分析DBに入れない。"""
    labels = []
    for row in rows:
        expected, actual = row['expected'], row['received']
        if not all(v is None or type(v) is int and 0 <= v < 6 for v in (expected, actual)):
            raise ValueError('INVALID_ARTICLE_LABEL')
        labels.append([expected, actual])
    with closing(_database()) as db:
        db.execute('CREATE TABLE scored(expected INTEGER,actual INTEGER)')
        if labels:
            db.executemany('INSERT INTO scored VALUES (?,?)', labels)
        return _one(
            db,
            """SELECT count(*) AS cases, count(expected) AS positives,
            count(*) FILTER (WHERE expected=actual) AS correct_article,
            count(*) FILTER (WHERE expected IS NULL AND actual IS NULL) AS correct_abstention,
            count(*) FILTER (WHERE expected IS NOT NULL AND actual IS NULL) AS missed,
            count(*) FILTER (WHERE expected IS NULL AND actual IS NOT NULL) AS false_positive,
            count(*) FILTER (WHERE expected<>actual) AS wrong_article,
            count(*) FILTER (WHERE expected IS NOT DISTINCT FROM actual) AS correct
            FROM scored""",
        )


def report(target, *, now=None):
    """一貫した台帳スナップショットを集計する。外部ファイル、拡張の取得、ディスク退避を無効化。"""
    with closing(_database()) as db, psycopg.connect(**target.params()) as pg:
        pg.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
        pg.execute("SET LOCAL statement_timeout='30s'")
        if pg.execute("""SELECT current_schema(),schema_sha256,inet_server_addr() IS NULL
            FROM ray_postgres_meta WHERE version=1""").fetchall() != [(target.schema, schema_digest(), True)]:
            raise ValueError('ANALYTICS_BACKEND_MISMATCH')
        return _aggregate(pg, db, time.time() if now is None else now)
