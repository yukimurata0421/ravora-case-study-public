"""日本語19時枠のモデル移行調査。本文や識別子は読み出さず、集計だけを返す。"""
import argparse
from collections import Counter, deque
from contextlib import closing
from datetime import date, datetime, time, timedelta, timezone
import json
from pathlib import Path
import sqlite3

from ravora import luna_budget
from ravora.luna_news import MAX_OUTPUT, profile_for
from ravora.luna_transport import PROFILE
from ravora.openai_voice import MAX_INPUT_BYTES

JST = timezone(timedelta(hours=9))
MAX_RESERVATION = profile_for('ja_news_write', MAX_OUTPUT).reserve(MAX_INPUT_BYTES)
STAGES = {'desk_tier', 'desk_tier_review', 'viewer_reply'}
# 機微な処理と未知の処理は一般のテキスト生成から分離する。
LOCAL = {'extract_memory', 'memory', 'moderation_review', 'review_moderation',
         'embed', 'embedding', 'embed_memory', 'memory_extraction'}
SQL = """
 SELECT u.created_at,u.input_tokens,u.output_tokens,u.total_tokens,u.thought_tokens,
        u.status,p.state,p.operation,coalesce(json_extract(p.summary,'$.luna_news_stage'),
                                             json_extract(p.summary,'$.purpose')),
        json_extract(p.summary,'$.ja_news_prep_slot'),json_extract(p.summary,'$.ja_prewrite_slot'),
        t.usage_session=?,t.usage_session=?,i.session=?,p.attempted,p.provider=u.provider,
        json_extract(p.summary,'$.luna_sent_at'),json_extract(p.summary,'$.gemini_sent_at'),
        json_extract(p.summary,'$.gemini_viewer'), i.test,p.turn_id=u.turn_id,p.updated
 FROM api_usage u
 LEFT JOIN provider_calls p ON p.id=u.id
 LEFT JOIN conversation_turns t ON t.turn_id=u.turn_id
 LEFT JOIN studio_inputs i ON i.turn_id=u.turn_id
 WHERE u.provider=? AND u.attempted=1 AND u.created_at>=? AND u.created_at<?
 ORDER BY u.created_at
"""


def peak(entries):
    """半開区間 (t - 3600, t] で合計する。"""
    q = deque()
    current = maximum = 0
    for at, n in sorted(entries):
        while q and q[0][0] <= at - 3600:
            current -= q.popleft()[1]
        q.append((at, n))
        current += n
        maximum = max(current, maximum)
    return maximum


def peak_held(events):
    """仮に各要求が最大予約で始まり、当時の完了時刻で精算された場合。結果不明は予約を維持。"""
    window = deque()
    maximum = 0
    for at, end, amount in sorted(events, key=lambda r:r[0]):
        while window and window[0][0] <= at-3600:
            window.popleft()
        window.append((at,end,amount))
        # 同時刻は精算より予約を先に扱う。同じ秒に複数の送信があっても過小計上しない。
        maximum = max(maximum,sum(n if n and finish and finish < at else max(n or 0,MAX_RESERVATION)
                                   for _,finish,n in window))
    return maximum


def viewer_counts(db, session):
    """言語は返信の音声選択による。コメントの母語、内容、アカウントは集計しない。"""
    result = {}
    for lang, written, completed, expired, gemini, luna in db.execute("""SELECT
            CASE json_extract(t.metrics,'$.tts_route.language')
                WHEN 'ja' THEN 'ja' WHEN 'en' THEN 'en' ELSE 'unknown' END,
            i.status='played' AND i.played_at IS NOT NULL AND i.last_written>i.first_written,
            t.played=1 AND t.status='completed',t.status='source_expired',
            EXISTS(SELECT 1 FROM provider_calls p WHERE p.turn_id=t.turn_id AND p.attempted=1
                AND p.provider='gemini' AND p.operation IN ('generate','stream_generate')
                AND json_extract(p.summary,'$.purpose') IS NULL),
            EXISTS(SELECT 1 FROM provider_calls p WHERE p.turn_id=t.turn_id AND p.attempted=1
                AND p.provider='openai' AND json_extract(p.summary,'$.purpose')='viewer_reply')
        FROM studio_inputs i JOIN conversation_turns t ON t.turn_id=i.turn_id
        WHERE i.session=? AND i.source='twitch' AND i.reply_kind='individual' AND i.test=0""",(session,)):
        counts = result.setdefault(lang,Counter())
        counts['selected'] += 1
        counts['program_written'] += int(bool(written))
        counts['turn_completed_and_played'] += int(bool(completed))
        counts['source_expired'] += int(bool(expired))
        counts['gemini_requests'] += gemini
        counts['luna_requests'] += luna
        counts['both'] += gemini and luna
    return result


def category(purpose, operation, viewer):
    from ravora.luna_news import LIVE_PURPOSES, PURPOSES
    from ravora.luna_budget import DESK_ACTIONS, ON_AIR_ACTIONS
    if purpose in STAGES:
        return purpose
    if purpose in PURPOSES:
        return purpose.split('_')[1]
    if purpose in LIVE_PURPOSES or purpose in ON_AIR_ACTIONS or purpose == 'live_host_reply':
        return 'program'
    if operation in LOCAL or purpose in LOCAL or purpose == 'twitch_review':
        return 'private_auxiliary'
    if purpose == 'public_reply_extension':
        return 'reply_extension'
    if purpose in DESK_ACTIONS or purpose == 'desk_addition':
        return 'interactive'
    if viewer and operation in ('generate', 'stream_generate'):
        return 'viewer_unclassified'
    return 'other'


def equivalent(input_count, out, total, thought):
    """他社のトークン数を同数と仮定した上限検討用の参考値。新モデルの実料金ではない。"""
    thought = 0 if thought is None else thought
    if (not all(type(v) is int and v >= 0 for v in (input_count, out, total, thought))
            or input_count <= 0 or total != input_count + out + thought):
        return None
    price = PROFILE.price(dict(input_tokens=input_count, output_tokens=out+thought,
                               cached_input_tokens=0, cache_write_tokens=0))
    return (price+999)//1000


def audit_day(db, day, *, now):
    start = int(datetime.combine(day, time(19), JST).timestamp())
    found = db.execute("""SELECT r.session, r.result, s.started, s.stopped,
        s.identity_conflict=0 AND s.platform='twitch' AND s.mode='cloud' AND s.chat_source='twitch'
            AND s.binding_source='twitch_helix' AND length(s.stream_id)>0 AND s.frames>0
            AND r.finished_at IS NOT NULL AND r.finished_at<=?
        FROM twitch_schedule_runs r LEFT JOIN studio_sessions s ON s.session=r.session
        WHERE r.arm='ja-19' AND r.scheduled_start=?""", (now,start)).fetchall()
    if len(found) != 1:
        return dict(day=day.isoformat(), status='missing_or_ambiguous', runs=len(found))
    session, result, started, stopped, verified = found[0]
    if not (session and result == 'finished' and started and stopped and verified
            and start-300 <= started < stopped <= now and stopped <= start+10800):
        return dict(day=day.isoformat(), status='not_finished_or_unverified')
    # モデレーションは api_usage と異なる台帳。予約を送信成功として加算しない。
    reviews = db.execute("""SELECT COUNT(*), COUNT(reserved_microusd),
            COUNT(*) FILTER (WHERE request_state='accepted'),
            COUNT(*) FILTER (WHERE request_state IN ('outcome_unknown','dispatched'))
        FROM twitch_moderation_incidents WHERE session=?""", (session,)).fetchone()
    counters = {}
    reference = []
    stress = []
    counts = Counter()
    windows = {}
    for provider in ('gemini', 'openai'):
        by_group = {}
        # 16時以前の準備と終了処理を含める。時間帯だけでは当該枠に帰属させない。
        args = (session, f'ja-news-prep-{start}', session, provider, start-19*3600, stopped+1)
        for row in db.execute(SQL, args):
            (stamp, tokens, out, total, thought, status, state, op, purpose, prep, prewrite,
             same, bank, joined, attempted, bound, actual, original, viewer, test, owner, updated) = row
            if test or not (same or bank or joined or prep == start or prewrite == start):
                if start-10800 <= stamp < start+7200:
                    counts['unassigned_in_16_21'] += 1
                continue
            phase = ('early' if stamp < start-10800 else '16-19' if stamp < start else
                     '19-21' if stamp < start+7200 else 'tail')
            route = category(purpose, op, viewer)
            bucket = by_group.setdefault(route, Counter())
            bucket['attempted'] += 1
            windows.setdefault(provider, {}).setdefault(phase, Counter())[route] += 1
            counts['attempted'] += 1
            ts = actual if provider == 'openai' else original
            if not isinstance(ts, (float, int)) or not stamp-1 <= ts <= stopped+1:
                ts = stamp
                counts['created_time_proxy'] += 1
            if (not attempted or not bound or not owner or status != state or
                    any(slot is not None and slot != start for slot in (prep, prewrite))):
                bucket['inconsistent'] += 1
                counts['unknown'] += 1
                stress.append((ts,None,None))
                continue
            if state == 'accepted':
                bucket['accepted'] += 1
                counts['accepted'] += 1
            amount = equivalent(tokens, out, total, thought)
            if amount is None or state != 'accepted':
                counts['unknown'] += 1
                stress.append((ts,None,None))
                continue
            finish = updated if isinstance(updated,(float,int)) and updated>=ts else None
            stress.append((ts,finish,amount))
            bucket['same_tokens_microusd'] += amount
            reference.append((ts, amount))
        counters[provider] = by_group
    return dict(day=day.isoformat(), status='finished', counts=counts, providers=counters,
                viewer_voice=viewer_counts(db,session),
                moderation=dict(zip(('incidents','reserved','accepted','unresolved'),reviews)),
                by_creation_jst=windows, same_tokens_microusd=sum(n for t,n in reference),
                peak_60m_with_max_reservations_microusd=peak_held(stress),
                peak_60m_same_tokens_microusd=peak(reference))


def audit(path, first, last):
    if not 0 <= (last-first).days < 31:
        raise ValueError('USE_ONE_TO_31_DAYS')
    with closing(sqlite3.connect(path.resolve(strict=True).as_uri()+'?mode=ro', uri=True, timeout=1)) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('PRAGMA busy_timeout=1000')
        rows = []
        now = datetime.now(JST).timestamp()
        for n in range(1+(last-first).days):
            # 日ごとに読取りを解放して、長時間WALの回収を止めない。
            with db:
                db.execute('BEGIN')
                rows.append(audit_day(db, first+timedelta(days=n), now=now))
    return dict(version=3, reference_only=True, unit='microUSD', hour_limit=luna_budget.HOUR,
                max_single_reservation=MAX_RESERVATION,
                day_limit=luna_budget.DAY, days=rows)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', required=True, type=Path)
    parser.add_argument('--first', required=True, type=date.fromisoformat)
    parser.add_argument('--last', required=True, type=date.fromisoformat)
    args = parser.parse_args()
    print(json.dumps(audit(args.db, args.first, args.last), indent=2, sort_keys=True))
