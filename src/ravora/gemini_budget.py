"""Shared Gemini admission for the scheduled newsroom and studio. All amounts are micro-USD."""
from datetime import datetime, timedelta, timezone
import logging

from ravora.adapters.errors import ProviderError

JST = timezone(timedelta(hours=9))
MONTH_USD = 20
DAY = 1_500_000
AUTOMATIC = 1_200_000
BURST = 250_000
NEWS_SLOT = 400_000
LEGACY_MEMORY_HOLD = (3 * 1_048_576 + 9) // 10 + 4_000
MEMORY_BYTES = 65_536
MEMORY_HOLD = (3 * (MEMORY_BYTES + 256) + 9) // 10 + 4_000
LIMITS = frozenset(('LOCAL_MONTHLY_REPLY_LLM_LIMIT', 'LOCAL_GEMINI_24H_LIMIT',
                    'LOCAL_GEMINI_AUTO_24H_LIMIT', 'LOCAL_GEMINI_10M_LIMIT'))
# Only these live single-request paths and the existing news bank have verified per-call usage.
SETTLE = ('desk_tier', 'desk_tier_review', 'ja_news_write', 'ja_news_review')

REPLY_COST = """COALESCE(json_extract(p.summary,'$.reply_reserved_microusd'),
    MAX(20000,(CASE p.operation WHEN 'stream_generate' THEN 3 ELSE 1 END)*
        ((3*COALESCE(a.input_tokens,0)+9)/10+(5*MAX(400,COALESCE(a.output_tokens,0)+COALESCE(a.thought_tokens,0))+1)/2)))"""
REPLY_WHERE = "p.provider='gemini' AND p.operation IN ('generate','stream_generate') AND p.attempted=1"


def is_viewer(db, key):
    # Never accept a client-provided exemption. Freeze the classification before source expiry.
    return bool(db.execute("""SELECT 1 FROM provider_calls p
        JOIN conversation_turns t ON t.turn_id=p.turn_id
        JOIN source_events e ON e.id=t.source_event_id
        JOIN studio_sessions s ON s.session=t.usage_session
        WHERE p.id=? AND e.platform=s.platform AND s.platform IN ('twitch','youtube')
        AND json_extract(p.summary,'$.ja_news_prep_slot') IS NULL
        AND json_extract(p.summary,'$.ja_prewrite_slot') IS NULL""", (key,)).fetchone())


def usage(db, now):
    """Count dispatches across slots, restarts and JST midnight. No writes or historical refunds."""
    month = datetime.fromtimestamp(now, JST).strftime('%Y-%m')
    # The new windows have no old ledger. Price verified single responses from the preceding
    # day there only. Preserve the full legacy monthly charge and every unresolved reservation.
    settle_keys = ','.join('?' for _ in SETTLE)
    row = db.execute(f"""WITH calls AS (
        SELECT COALESCE(json_extract(p.summary,'$.gemini_sent_at'),a.created_at) AS sent,
            COALESCE(json_extract(p.summary,'$.reply_budget_month'),json_extract(p.summary,'$.aux_budget_month'),
                     strftime('%Y-%m',a.created_at,'unixepoch','+9 hours')) AS period,
            COALESCE(json_extract(p.summary,'$.gemini_viewer'),0) AS viewer,
            CASE WHEN p.operation='extract_memory' THEN
                CASE WHEN a.total_tokens>=a.input_tokens AND a.input_tokens>=0
                        AND p.state IN ('accepted','failed','discarded_after_cancel')
                     THEN (3*a.input_tokens+25*(a.total_tokens-a.input_tokens)+9)/10
                     ELSE COALESCE(json_extract(p.summary,'$.gemini_memory_hold'),
                                   json_extract(p.summary,'$.aux_reserved_usd_micros'),{LEGACY_MEMORY_HOLD}) END
                 ELSE {REPLY_COST} END AS booked,
            CASE WHEN a.created_at>? AND p.operation='generate' AND p.state='accepted'
                    AND json_extract(p.summary,'$.gemini_sent_at') IS NULL
                    AND a.model='gemini-3.5-flash-lite' AND a.response_model=a.model
                    AND json_extract(p.summary,'$.purpose') IN ({settle_keys})
                    AND a.input_tokens>0 AND a.output_tokens>=0 AND COALESCE(a.thought_tokens,0)>=0
                    AND a.total_tokens=a.input_tokens+a.output_tokens+COALESCE(a.thought_tokens,0)
                 THEN (3*a.input_tokens+9)/10+(5*(a.total_tokens-a.input_tokens)+1)/2 END AS legacy
        FROM api_usage a JOIN provider_calls p ON p.id=a.id
        WHERE a.provider='gemini' AND p.provider='gemini' AND p.attempted=1
          AND p.operation IN ('generate','stream_generate','extract_memory')
        UNION ALL
        SELECT claimed_at,budget_month,0,reserved_microusd,NULL FROM twitch_moderation_incidents
        WHERE reserved_microusd IS NOT NULL
    ) SELECT COALESCE(SUM(booked) FILTER (WHERE period=?),0),
        COALESCE(SUM(COALESCE(legacy,booked)) FILTER (WHERE sent>?),0),
        COALESCE(SUM(COALESCE(legacy,booked)) FILTER (WHERE sent>? AND viewer=0),0),
        COALESCE(SUM(COALESCE(legacy,booked)) FILTER (WHERE sent>?),0) FROM calls""",
        (now-86400, *SETTLE, month, now-86400, now-86400, now-600)).fetchone()
    return dict(month=month, monthly=row[0], day=row[1], automatic=row[2], burst=row[3])


def check(db, now, reservation, *, viewer=False, monthly_usd=MONTH_USD):
    """Called inside the writer transaction which records the dispatch."""
    if not db.in_transaction or type(reservation) is not int or reservation <= 0:
        raise ProviderError('INVALID_REPLY_BUDGET_RESERVATION')
    spent = usage(db, now)
    ceiling = min(MONTH_USD, monthly_usd) * 1_000_000
    if spent['monthly'] + reservation > ceiling:
        raise ProviderError('LOCAL_MONTHLY_REPLY_LLM_LIMIT')
    if spent['day'] + reservation > DAY:
        raise ProviderError('LOCAL_GEMINI_24H_LIMIT')
    if not viewer and spent['automatic'] + reservation > AUTOMATIC:
        raise ProviderError('LOCAL_GEMINI_AUTO_24H_LIMIT')
    if spent['burst'] + reservation > BURST:
        raise ProviderError('LOCAL_GEMINI_10M_LIMIT')
    if spent['monthly'] < ceiling * 4 // 5 <= spent['monthly'] + reservation:
        logging.getLogger(__name__).warning('GEMINI_BUDGET_80_PERCENT month=%s used_microusd=%d',
                                            spent['month'], spent['monthly'] + reservation)
    return spent['month']


def settle(db, key):
    """Settle once, in the transaction accepting the response, using only saved provider counts."""
    settle_keys = ','.join('?' for _ in SETTLE)
    db.execute(f"""UPDATE provider_calls AS p SET summary=json_set(summary,
            '$.reply_reservation_before_settle',json_extract(summary,'$.reply_reserved_microusd'),
            '$.reply_reserved_microusd',(3*a.input_tokens+9)/10+(5*(a.total_tokens-a.input_tokens)+1)/2)
        FROM api_usage AS a WHERE p.id=? AND p.id=a.id AND p.attempted=1 AND p.state='accepted'
        AND p.provider='gemini' AND p.operation='generate' AND a.mode='cloud'
        AND json_extract(summary,'$.gemini_attempts')=1
        AND (json_extract(summary,'$.ja_news_prep_slot') IS NOT NULL
             OR json_extract(summary,'$.purpose') IN ({settle_keys}))
        AND json_extract(summary,'$.reply_reservation_before_settle') IS NULL
        AND a.model='gemini-3.5-flash-lite' AND a.response_model=a.model
        AND a.input_tokens>0 AND a.output_tokens>=0 AND COALESCE(a.thought_tokens,0)>=0
        AND a.total_tokens=a.input_tokens+a.output_tokens+COALESCE(a.thought_tokens,0)""",
        (key, *SETTLE))


def main():
    """Read the same counters used by admission without accessing provider credentials."""
    import argparse
    from contextlib import closing
    import json
    from pathlib import Path
    import sqlite3
    import time

    parser = argparse.ArgumentParser(description='Ray scheduled Gemini limits and dispatch usage (USD)')
    parser.add_argument('--db', type=Path, default=Path('state/conversation.sqlite3'))
    args = parser.parse_args()
    now = time.time()
    from ravora.database import reader
    with reader(args.db) as db:
        spent = usage(db, now)
        prep = db.execute("""SELECT json_extract(summary,'$.ja_news_prep_slot') AS slot,
            SUM(json_extract(summary,'$.reply_reserved_microusd')) FROM provider_calls
            WHERE provider='gemini' AND attempted=1 AND json_extract(summary,'$.ja_news_prep_slot') IS NOT NULL
            GROUP BY slot ORDER BY slot DESC LIMIT 1""").fetchone()
    result = {'as_of': datetime.fromtimestamp(now, JST).isoformat(timespec='seconds'), 'month': spent['month']}
    caps = dict(monthly=MONTH_USD*1_000_000, day=DAY, automatic=AUTOMATIC, burst=BURST)
    if prep:
        result['latest_slot'] = datetime.fromtimestamp(prep[0], JST).isoformat(timespec='minutes')
        caps['latest_prep'] = NEWS_SLOT
        spent['latest_prep'] = prep[1]
    for name, limit in caps.items():
        result[name] = dict(used=spent[name]/1e6, limit=limit/1e6, remaining=max(0,limit-spent[name])/1e6)
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
