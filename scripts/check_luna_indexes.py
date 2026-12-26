"""本番DBを開かず、架空の台帳上で配信前予約の検索計画と同値性を測る。"""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import statistics
from tempfile import TemporaryDirectory
import time

from ravora import luna_budget
from ravora.conversation import check_news_reservation
from ravora.luna_program import LunaOnlyStore, PILOT_INDEXES
from ravora.providers import ProviderError

NOW = 1_810_000_000
SLOT = NOW+600


def check(db):
    spent = luna_budget.usage(db,NOW)
    check_news_reservation(db,SLOT,'ja_news_write',1000)
    seen = db.execute(luna_budget.SENT_TURN,('new','ja_news_write')).fetchone()
    duplicate = db.execute(luna_budget.SENT_NEWS,(SLOT,'new')).fetchone()
    return spent, seen, duplicate


def profile(db, iterations):
    db.execute('BEGIN IMMEDIATE')
    trace = []
    db.set_trace_callback(trace.append)
    expected = check(db)
    db.set_trace_callback(None)
    plans = [[r[3] for r in db.execute('EXPLAIN QUERY PLAN '+sql)] for sql in trace]
    durations = []
    for _ in range(iterations):
        start = time.perf_counter_ns()
        current = check(db)
        durations.append((time.perf_counter_ns()-start)/1e6)
        if current != expected:
            raise ValueError('UNSTABLE_RESULT')
    past = db.execute(luna_budget.SENT_TURN,('old0','ja_news_write')).fetchone()
    pending = db.execute(luna_budget.SENT_NEWS,(SLOT,'wire0')).fetchone()
    try:
        check_news_reservation(db,SLOT,'ja_news_write',150_000)
    except ProviderError as exc:
        if str(exc)!='JA_NEWS_PREP_SHORT_LIMIT':
            raise
    else:
        raise ValueError('MISSING_RESERVATION')
    db.rollback()
    if not (past and pending) or expected[1:] != (None,None):
        raise ValueError('INVALID_DUPLICATE_CHECK')
    return dict(queries=plans,median_ms=round(statistics.median(durations),3),
                max_ms=round(max(durations),3),usage=expected[0])


def run(*, count=75438, iterations=7):
    if not (1000<=count<=100000 and 1<=iterations<=10):
        raise ValueError('INVALID_REHEARSAL_SIZE')
    with TemporaryDirectory() as parent, closing(sqlite3.connect(':memory:')) as db:
        # 常に作りたての標準スキーマを使う。外部のDBパスを受け付けない。
        store = LunaOnlyStore(Path(parent)/'empty.sqlite3')
        with store.connect() as blank:
            blank.backup(db)
        db.execute("""WITH RECURSIVE seq(n) AS (
             VALUES(1) UNION ALL SELECT n+1 FROM seq WHERE n<?)
             INSERT INTO provider_calls(id,turn_id,provider,operation,state,attempted,prepared,updated,summary)
             SELECT 'prior'||n,'prep'||n,CASE WHEN n%3=0 THEN 'jev' ELSE 'gemini' END,
                    'generate','accepted',1,?-7200,?-7199,json_object('reply_reserved_microusd',500,
                    'purpose','ja_news_review','ja_news_prep_slot',?-86400*(1+n%30))
             FROM seq""",(count-500,NOW,NOW,SLOT))
        db.execute("""WITH RECURSIVE seq(n) AS (
             VALUES(0) UNION ALL SELECT n+1 FROM seq WHERE n<499)
             INSERT INTO provider_calls(id,turn_id,provider,operation,state,attempted,prepared,updated,summary)
             SELECT 'sample'||n,'old'||n,'openai','stream_generate',
                CASE WHEN n=0 THEN 'outcome_unknown' ELSE 'accepted' END,1,?-n,?-n+1,
                json_object('luna_slot',?,'ja_news_prep_slot',?,'luna_request_sha256','wire'||n,
                'purpose','ja_news_write','luna_sent_at',?-n,'openai_reserved_microusd',1000,
                'reply_reserved_microusd',CASE WHEN n=0 THEN 1000 ELSE 36 END,'luna_settled_microusd',36)
             FROM seq""",(NOW,NOW,SLOT,SLOT,NOW))
        db.commit()
        before = profile(db,iterations)
        initial = db.execute('PRAGMA page_count').fetchone()[0]
        start = time.monotonic()
        with db:
            db.execute('BEGIN IMMEDIATE')
            for statement in PILOT_INDEXES:
                db.execute(statement)
        build = round(1e3*(time.monotonic()-start),3)
        pages = db.execute('PRAGMA page_count').fetchone()[0]-initial
        size = pages*db.execute('PRAGMA page_size').fetchone()[0]
        after = profile(db,iterations)
        if (before['usage'] != after['usage'] or after['usage']['total'] != 499*36+1000
                or any(q=='SCAN provider_calls' for plan in after['queries'] for q in plan)):
            raise ValueError('INDEX_CHECK_FAILED')
        return dict(dataset='synthetic_in_memory',rows=count,iterations=iterations,
                    before=before,after=after,bytes_added=size,build_ms=build)


if __name__=='__main__':
    print(json.dumps(run(),ensure_ascii=False,indent=2))
