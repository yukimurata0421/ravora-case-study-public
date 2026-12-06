"""Read-only topic diagnostics joined to the studio's own program clock."""
from collections import Counter
import json
import sqlite3
import time

from ravora.studio_report import elapsed, estimate, jst, timing


def report(main, cache, session, *, excluded=(), now=None):
    now = time.time() if now is None else now
    main.row_factory = cache.row_factory = sqlite3.Row
    studio = main.execute('SELECT * FROM studio_sessions WHERE session=?',(session,)).fetchone()
    if not studio:
        raise ValueError('UNKNOWN_STUDIO_SESSION')
    cfg = cache.execute('SELECT * FROM sessions WHERE session=?',(session,)).fetchone()
    entries = list(main.execute('SELECT * FROM studio_inputs WHERE session=? ORDER BY received',(session,)))
    windows = {r['receipt']:r for r in cache.execute('SELECT * FROM offers WHERE session=?',(session,))}
    attempts = [] if not cfg else list(cache.execute("""SELECT p.*,
      (SELECT outcome FROM polls prior WHERE prior.slot=p.slot AND prior.source=p.source AND prior.region=p.region
       AND prior.id<p.id ORDER BY prior.id DESC LIMIT 1) AS previous FROM polls p WHERE slot=? ORDER BY started""",(cfg['slot'],)))
    blocked = Counter()
    eligible = []
    # A reviewed spam incident supplies a bounded time window, never a permanent account label.
    spam = list(main.execute("SELECT viewer,opened,COALESCE(claimed_at,opened) FROM twitch_moderation_incidents "
                             "WHERE session=? AND verdict='spam'",(session,)))
    for r in entries:
        if r['source'] not in ('twitch','youtube'):
            continue
        reason = None
        if r['test']:
            reason = 'test'
        elif r['viewer'] in excluded:
            reason = 'known_operator_or_bot'
        elif r['status'] == 'removed' or r['intake_reason'] in ('startup_history','future_timestamp','comment_too_old'):
            reason = 'removed_or_ineligible'
        elif any(r['viewer']==v and a<=r['received']<=b for v,a,b in spam):
            reason = 'reviewed_spam_window'
        if reason:
            blocked[reason] += 1
        else:
            eligible.append(r)
    audience = list(main.execute("SELECT observed,viewers FROM studio_audience WHERE session=? AND status='live' "
                                 "AND viewers IS NOT NULL ORDER BY observed",(session,))) if not studio['identity_conflict'] else []
    used_polls = Counter()
    selected = [r for r in entries if r['receipt'] in windows]
    # A successful poll may serve a restarted slot as well. Allocate once across all
    # selected receipts that used it, including held attempts.
    relevant = {n for r in selected for n in json.loads(windows[r['receipt']]['polls'])}
    reservations = {}
    locations = {}
    for n in relevant:
        receipts = [r[0] for r in cache.execute("SELECT receipt FROM offers,json_each(offers.polls) WHERE value=?",(n,))]
        used_polls[n] = main.execute('SELECT COUNT(*) FROM studio_inputs WHERE receipt IN (SELECT value FROM json_each(?))',
                                     (json.dumps(receipts),)).fetchone()[0]
        polled = cache.execute('SELECT reserved,source,region FROM polls WHERE id=?',(n,)).fetchone()
        reservations[n] = polled['reserved']
        locations[n] = (polled['source'],polled['region'])
    segments = []
    openings = sorted(r['first_written'] for r in entries if r['first_written'] is not None
                      and r['source'] in ('ray-initiative','live-host'))
    for r in selected:
        card = windows[r['receipt']]
        start = r['first_written']
        end = None
        if start is not None:
            end = min([start+120, studio['stopped'] or now]+[s for s in openings if s>start])
        comments = [x for x in eligible if start is not None and start<=x['received']<end]
        samples = [v for at,v in audience if start is not None and start<=at<end]
        costs = [estimate(x) for x in main.execute('SELECT * FROM api_usage WHERE turn_id=? AND attempted=1 AND mode=\'cloud\'',
                                                    (r['turn_id'],))]
        split = sum(reservations[n]/used_polls[n]
                    for n in json.loads(card['polls']))
        earlier = cache.execute("""SELECT receipt FROM offers WHERE entity=? AND session=? AND issued<=? AND receipt!=?""",
                                (card['entity'],session,card['issued'],r['receipt'])).fetchall()
        resumed = any(i['receipt']==old[0] and i['first_written'] is not None and start is not None and i['first_written']<start
                      for old in earlier for i in entries)
        decision = main.execute("""SELECT reply,json_extract(metrics,'$.world_topic_choice') AS choice
                                   FROM conversation_turns WHERE turn_id=?""",(r['turn_id'],)).fetchone()
        segments.append(dict(entity=card['entity'],revision=card['revision'],sources=json.loads(card['sources']),
                             discovery_regions=dict(locations[n] for n in json.loads(card['polls'])),
                             model_choice=decision['choice'] if decision else None,
                             acknowledged_speech=decision['reply'] if decision and r['played_at'] is not None else None,
                             fact=json.loads(card['fact']),status=r['status'],reason=r['reason'],resumed_within_session=resumed,
                             selected_jst=jst(r['received']),first_written_jst=jst(start),last_written_jst=jst(r['last_written']),
                             acknowledged_jst=jst(r['played_at']),detected_to_selected_ms=elapsed(card['first_seen'],r['received']),
                             signal_age_s=round(r['received']-card['observed'],2),program_duration_ms=elapsed(start,r['last_written']),
                             response_window_end_jst=jst(end),comments=len(comments),unique_commenters=len({x['viewer'] for x in comments}),
                             first_comment_ms=elapsed(start,comments[0]['received']) if comments else None,
                             viewer_change=samples[-1]-samples[0] if len(samples)>=2 else None,audience_samples=len(samples),
                             known_generation_estimate_usd=sum(x for x in costs if x is not None),
                             unpriced_calls=costs.count(None),allocated_discovery_estimate_usd=split/1e6))
    sources = {}
    for provider in ('google','x'):
        rows = [r for r in attempts if r['source']==provider]
        calls = [r for r in rows if r['outcome'] not in ('no_credentials','budget','cancelled_before_send')]
        retries = [r for r in calls if r['previous'] not in (None,'ok','no_credentials','budget','cancelled_before_send')]
        successes = sum(r['outcome']=='ok' for r in calls)
        sources[provider] = dict(attempts=len(calls),scheduled_after_failure=len(retries),
                                 after_failure_reserved_usd=sum(r['reserved'] for r in retries)/1e6,successes=successes,success_rate=successes/len(calls) if calls else None,
                                 outcomes=dict(Counter(r['outcome'] for r in rows)),deduplicated=sum(r['duplicates'] for r in rows),
                                 last_outcome=rows[-1]['outcome'] if rows else None)
    budget = None
    if cfg:
        from ravora.world_topics import month_of
        month = month_of(cfg['slot'])
        n, cost = cache.execute("SELECT count(*),COALESCE(sum(reserved),0) FROM polls WHERE month=? AND reserved>0",(month,)).fetchone()
        budget = dict(month_jst=month,attempts=n,reserved_usd=cost/1e6,cap_usd=cfg['budget']/1e6,
                      fraction=cost/cfg['budget'] if cfg['budget'] else None)
    resumes = [dict(entity=e,received_jst=jst(t),first_written_jst=jst(w),status=st) for e,t,w,st in main.execute("""
        SELECT json_extract(c.metrics,'$.world_topic_resume'),i.received,i.first_written,i.status FROM studio_inputs i
        JOIN conversation_turns c USING(turn_id) WHERE i.session=? AND json_extract(c.metrics,'$.world_topic_resume') IS NOT NULL
        ORDER BY i.received""",(session,))]
    # Program speech spans end when an independently observed turn takes the floor.
    # Semantic continuations count only when the studio actually supplied that topic to the model.
    history = []
    seen = set()
    active = None
    entities = dict(main.execute("""SELECT i.receipt,json_extract(c.metrics,'$.world_topic_resume')
         FROM studio_inputs i JOIN conversation_turns c USING(turn_id) WHERE i.session=? AND
         json_extract(c.metrics,'$.world_topic_resume') IS NOT NULL""",(session,)))
    entities.update({receipt:card['entity'] for receipt,card in windows.items()})
    for turn in sorted((i for i in entries if i['first_written'] is not None),key=lambda i:i['first_written']):
        entity = entities.get(turn['receipt'])
        if active and entity != active['entity']:
            active.update(ended_jst=jst(turn['first_written']),end_reason='next_program_turn')
            active = None
        if entity:
            if not active:
                active = dict(entity=entity,kind='resumed' if entity in seen else 'opened',
                              started_jst=jst(turn['first_written']),ended_jst=None,end_reason=None)
                history.append(active)
                seen.add(entity)
                began = turn['first_written']
            active['last_audio_jst'] = jst(turn['last_written'])
            active['observed_span_ms'] = elapsed(began,turn['last_written'])
    if active and studio['stopped'] is not None:
        active.update(ended_jst=jst(studio['stopped']),end_reason='session_stopped')
    arm = main.execute('SELECT arm FROM twitch_schedule_runs WHERE session=?',(session,)).fetchone()
    return dict(session=session,topic_history=history,viewer_topic_returns=resumes,cohort='topics_enabled' if cfg else 'ordinary_or_unrecorded',
                language=cfg['language'] if cfg else (arm[0][:2] if arm else None), started_jst=jst(studio['started']),
                duration_s=(studio['stopped'] or now)-studio['started'],eligible_comments=len(eligible),
                unique_commenters=len({x['viewer'] for x in eligible}),excluded=dict(blocked),
                received_to_first_program_audio=timing([elapsed(r['received'],r['first_written']) for r in eligible]),
                topics=segments,sources=sources,budget=budget,
                slot_discovery_reservation_usd=sum(r['reserved'] for r in attempts)/1e6,
                detail_status=dict(cache.execute('SELECT outcome,count(*) FROM details WHERE language=? GROUP BY outcome',
                                                 (cfg['language'],))) if cfg else {})
