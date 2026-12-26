"""Read finalized program receipts without joining the broadcast or contacting providers."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import re
import sqlite3
import tomllib


JST = timezone(timedelta(hours=9))


X_MICROS = 10_000


def monthly_limits(config):
    default = config.get('x_monthly_cents', 0)
    months = config.get('x_monthly_cents_by_month', {})
    if (type(default) is not int or default < 0 or not isinstance(months, dict)
            or any(not isinstance(month, str) or not re.fullmatch(r'[0-9]{4}-(?:0[1-9]|1[0-2])', month)
                   or type(cents) is not int or cents < 0 for month, cents in months.items())):
        raise ValueError('topic_configuration')
    return default * 10_000, {month: cents * 10_000 for month, cents in months.items()}


def readonly(path):
    from ravora.database import route
    selected = route(path)
    if selected is not None:
        return selected.connect(readonly=True,timeout=.2)
    return closing(sqlite3.connect(path.absolute().as_uri() + '?mode=ro', uri=True, timeout=.2))


def table_exists(db, table):
    if hasattr(type(db),'table_exists'):
        return db.table_exists(table)
    return db.execute('SELECT 1 FROM sqlite_master WHERE type=\'table\' AND name=?',(table,)).fetchone() is not None


def reading_health(db, session, now):
    result = dict(state='unobserved', timeouts=0, episodes=0, repeat_count=0, detected_at=None,
                  recovered_at=None, last_played_at=None, last_sentence=None, failures=0)
    # The selection marker is written even when generation never finishes. Older turns have only the final citation.
    units = 'studio_program_units' if table_exists(db,'studio_program_units') else (
        '(SELECT NULL turn_id,NULL topic_key,NULL phase,NULL sentence,NULL opened WHERE 0)')
    failures = 'reading_failures' if table_exists(db,'reading_failures') else (
        '(SELECT NULL turn_id,NULL unit_key,NULL session,NULL outcome,NULL reason,NULL recorded_at WHERE 0)')
    rows = db.execute(f"""
        SELECT COALESCE(json_extract(t.metrics,'$.conversation_series.article.url'),u.topic_key),
               COALESCE(u.sentence,json_extract(t.metrics,'$.conversation_series.article.sentence')),
               json_extract(t.metrics,'$.conversation_series.article.quote'),
               i.status,i.reason,COALESCE(i.played_at,t.closed_at) AS finished,
               COALESCE(u.opened,i.received) AS opened,s.stopped,
               json_extract(t.metrics,'$.conversation_series.article.unit_key') AS unit_key,NULL AS decision
        FROM studio_inputs i JOIN studio_sessions s USING(session)
        LEFT JOIN conversation_turns t ON t.turn_id=i.turn_id
        LEFT JOIN {units} u ON u.turn_id=i.turn_id
        WHERE i.session=? AND i.source='ray-initiative' AND i.test=0 AND i.received<=?
          AND (COALESCE(u.phase,json_extract(t.metrics,'$.conversation_series.article.kind')) IN ('text','quote')
               OR json_extract(t.metrics,'$.conversation_series.article.unit_key') IS NOT NULL)
          AND NOT EXISTS (SELECT 1 FROM {failures} f WHERE f.turn_id=i.turn_id AND f.recorded_at<=?)
        UNION ALL
        SELECT NULL,NULL,NULL,'failed',reason,recorded_at,recorded_at,NULL,unit_key,outcome
        FROM {failures} WHERE session=? AND recorded_at<=?
        ORDER BY opened""", (session, now, now, session, now))
    previous = issue = None
    count = 0
    for url, number, quote, status, reason, finished, opened, stopped, unit_key, decision in rows:
        if (not unit_key and (not url or not (number or quote))) or opened > now:
            continue
        key = unit_key or (url, number, quote or '')
        if status in ('claimed','generated','speaking') or (finished is not None and finished>now):
            if stopped is None or stopped>now:
                if now-opened >= 180:
                    result['state'] = 'overdue'
                elif result['state'] not in ('stalled','failed'):
                    result['state'] = 'waiting'
            continue
        if reason in ('human_input_priority','host_interrupt') and status != 'played':
            result['state'] = 'interrupted'
            continue
        if status == 'played' and finished is not None:
            result.update(last_played_at=finished,last_sentence=number if number and number>0 else None)
            if issue == key:
                result.update(state='recovered', recovered_at=finished)
                issue = None
            elif issue is not None:
                result['state'] = 'moved_on'
            elif result['state'] == 'retrying':
                result['state'] = 'recovered' if previous == key else 'moved_on'
            elif result['state'] != 'recovered':
                result['state'] = 'clear'
            previous, count = None, 0
            continue
        if status not in ('failed','held') or reason in ('cancelled','interrupted'):
            continue
        if decision:
            metric = 'timeouts' if reason in ('TURN_DEADLINE','LEAD_PROGRESS_TIMEOUT','READING_PROGRESS_TIMEOUT') else 'failures'
            result[metric] += 1
            count = count + 1 if previous == key else 1
            previous = key
            if decision == 'retry':
                result.update(state='retrying',repeat_count=count)
            else:
                issue = key
                result.update(state='stalled',episodes=result['episodes']+1,detected_at=finished,
                              recovered_at=None,repeat_count=count)
            continue
        if reason != 'TURN_DEADLINE':
            result.update(state='failed',failures=result['failures']+1)
            previous, count = None, 0
            continue
        if finished is None:
            finished = opened
        result['timeouts'] += 1
        count = count + 1 if previous == key else 1
        previous = key
        if count == 2:
            issue = key
            result.update(state='stalled', episodes=result['episodes'] + 1,
                          detected_at=finished, recovered_at=None, repeat_count=count)
        elif count > 2:
            result.update(state='stalled',repeat_count=count)
        elif issue is None:
            result['state'] = 'retrying'
        elif key != issue:
            result['state'] = 'moved_on'
    return result


def public_outcome(code):
    if code == 'http_429':
        return 'rate_limit'
    if code in ('budget','pending','no_credentials','cancelled_before_send','ok','unobserved'):
        return code
    return 'error'


def empty_slot(stamp, language, goal):
    sources = {name:dict(attempts=0,successes=0,last_success_at=None,last_outcome='unobserved')
               for name in ('x','google_trends','google_news')}
    return dict(slot=stamp,language=language,goal=goal,started_topics=None,completed_topics=None,
                reading_seconds=None,ray_seconds=None,timing_basis='unobserved',end_reason='unobserved',sources=sources)


def slot_observations(topics, now):
    slots = {}
    goals = table_exists(topics,'slot_goals')
    for stamp, language in topics.execute("""SELECT slot,language FROM sessions WHERE slot<=?
            OR EXISTS(SELECT 1 FROM polls WHERE polls.slot=sessions.slot AND started<=?)
            GROUP BY slot,language ORDER BY slot DESC LIMIT 10""",(now,now)):
        if language not in ('ja','en'):
            continue
        goal = topics.execute('SELECT goal FROM slot_goals WHERE slot=?',(stamp,)).fetchone() if goals else None
        record = empty_slot(stamp, language, goal[0] if goal else None)
        sources = record['sources']
        for source,at,outcome in topics.execute('SELECT source,started,outcome FROM polls WHERE slot=? AND started<=? ORDER BY started,id',(stamp,now)):
            key = 'google_trends' if source=='google' else source
            if key not in sources:
                continue
            item=sources[key]
            item['attempts'] += 1
            item['last_outcome'] = public_outcome(outcome)
            if outcome=='ok':
                item['successes'] += 1
                item['last_success_at'] = at
        sessions = [r[0] for r in topics.execute('SELECT session FROM sessions WHERE slot=?',(stamp,))]
        slots[stamp] = (sessions,record)
    return slots


def slot_progress(db, sessions, result, now):
    from ravora.article_reading import recorded_topic_key
    from ravora.world_sources import topic_key
    from ravora.world_topics import EXPLANATION_PHASES
    ids = ','.join('?' for _ in sessions)
    bindings = list(db.execute(f'SELECT session,sample_rate,stopped,timing_write_losses FROM studio_sessions WHERE session IN ({ids})',sessions))
    run = db.execute('SELECT result,reason,finished_at FROM twitch_schedule_runs WHERE scheduled_start=?',
                     (result['slot'],)).fetchone()
    if run and run[2] is not None and run[2]<=now:
        status, reason, _ = run
        result['end_reason'] = ('ray_topic_complete' if reason=='RAY_TOPIC_COMPLETE' else
            'operator_stop' if reason in ('OPERATOR_STOP','OPERATOR_REQUEST') else
            'scheduled_end' if status=='finished' else 'failed' if status in ('blocked','failed','interrupted') else 'other')
    elif any(stopped is None for _,_,stopped,_ in bindings) and result['slot']<=now<result['slot']+7200:
        result['end_reason'] = 'running'
    elif bindings and all(stopped is not None for _,_,stopped,_ in bindings):
        result['end_reason'] = 'other'
    if run and run[0]=='stopped_early' and run[1]!='RAY_TOPIC_COMPLETE' and table_exists(db,'twitch_slot_stop_intent'):
        if db.execute("SELECT 1 FROM twitch_slot_stop_intent WHERE scheduled_start=? AND kind='operator'",(result['slot'],)).fetchone():
            result['end_reason'] = 'operator_stop'
    if not bindings:
        return
    has_units = table_exists(db,'studio_program_units')
    units = 'studio_program_units' if has_units else (
        '(SELECT NULL turn_id,NULL topic_key,NULL phase,NULL clip_samples,NULL completed WHERE 0)')
    rows = db.execute(f"""SELECT i.first_sample,i.end_sample,s.sample_rate,i.status,
            u.turn_id,u.phase,u.topic_key,u.clip_samples,u.completed,
            json_extract(t.metrics,'$.conversation_series.article.kind'),
            json_extract(t.metrics,'$.conversation_series.article.trend'),
            json_extract(t.metrics,'$.conversation_series.article.url'),
            json_extract(t.metrics,'$.conversation_series.stance'),
            json_extract(t.metrics,'$.conversation_series.article.topic_key'),
            json_extract(t.metrics,'$.conversation_series.article.title')
        FROM studio_inputs i JOIN studio_sessions s USING(session)
        LEFT JOIN conversation_turns t ON t.turn_id=i.turn_id LEFT JOIN {units} u ON u.turn_id=i.turn_id
        WHERE i.session IN ({ids}) AND i.source='ray-initiative' AND i.test=0 AND i.received<=?
        ORDER BY i.received""",(*sessions,now))
    begun,explained,done = set(),set(),set()
    spans, clips = [0.,0.],[0.,0.]
    old = missing = False
    measured = False
    unidentified = False
    for first,end,rate,status,unit,phase,topic,samples,complete,old_phase,trend,url,stance,current_key,title in rows:
        if first is None and not samples:
            continue
        measured = True
        kind = phase or old_phase or stance
        lane = 0 if kind in ('text','quote','signal') else 1
        if kind != 'signal':
            if topic:
                subject = recorded_topic_key(topic,current_key,url,title)
                if kind in EXPLANATION_PHASES:
                    begun.add(subject)
                    if status == 'played' and samples:
                        explained.add(subject)
                if complete and status == 'played' and samples:
                    done.add(subject)
            elif unit is None and (trend or url):
                begun.add(topic_key(trend or url))
            elif unit is None and stance:
                unidentified = True
        if unit is None:
            old = True
        elif samples is None and status in ('played','failed','cancelled'):
            missing = True
        if end is not None and first is not None and end>=first and rate>0:
            spans[lane] += (end-first)/rate
        elif status in ('played','failed','cancelled'):
            missing = True
        if samples is not None and rate>0:
            clips[lane] += samples/rate
    losses = any(loss for _,_,_,loss in bindings)
    if measured:
        result['started_topics'] = None if unidentified or losses else len(begun)
        result['completed_topics'] = None if old or losses or missing else len(done & explained)
        if not losses and not missing:
            result['timing_basis'] = 'turn_span' if old else 'clip_frames'
            result['reading_seconds'],result['ray_seconds'] = (round(x,2) for x in (spans if old else clips))
    elif result['goal'] is not None and not losses:
        result.update(started_topics=0,completed_topics=0,reading_seconds=0,ray_seconds=0,timing_basis='clip_frames')


def collect(main_path, topic_path, config_path, now):
    value = dict(version=1, observed_at=now, slot=None, budget=None, x=None, reading=None)
    month = datetime.fromtimestamp(now, JST).strftime('%Y-%m')
    config = {}
    limit = None
    try:
        with config_path.open('rb') as src:
            config = tomllib.load(src)['world_topics']
        if not isinstance(config, dict):
            config = {}
            raise ValueError('topic_configuration')
        default, months = monthly_limits(config)
        limit = months.get(month, default)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    slots = {}
    session = None
    try:
        with readonly(topic_path) as db:
            db.execute('BEGIN')
            used, requests = db.execute("SELECT COALESCE(SUM(reserved),0),COUNT(NULLIF(reserved,0)) FROM polls WHERE month=? AND source='x' AND started<=?",
                               (month, now)).fetchone()
            if limit is not None:
                value['budget'] = dict(month=month, limit_usd=limit/1e6, reserved_usd=used/1e6,
                                       remaining_usd=max(0, limit-used)/1e6, request_usd=X_MICROS/1e6,
                                       reserved_requests=requests, can_fetch=used+X_MICROS <= limit)
            # Preroll receipts can precede the scheduled start. A session may resume in the same slot.
            row = db.execute("""SELECT session,slot,language,region FROM sessions
                WHERE slot<=? OR EXISTS (SELECT 1 FROM polls WHERE polls.slot=sessions.slot AND started<=?)
                ORDER BY slot DESC,rowid DESC LIMIT 1""", (now, now)).fetchone()
            slots = slot_observations(db, now)
            if row:
                session, slot, language, region = row
                value['slot'] = slot
                polls = list(db.execute("""SELECT region,started,outcome FROM polls WHERE source='x'
                    AND slot=? AND started<=? ORDER BY started,id""", (slot, now)))
                region = polls[-1][0] if polls else config.get(language+'_x_region',region)
                if region in ('JP','US','WORLD'):
                    selected = [(started, code) for area, started, code in polls if area == region]
                    denied = [t for t, code in selected if code == 'budget']
                    successes = [t for t, code in selected if code == 'ok']
                    last = selected[-1][1] if selected else 'unobserved'
                    last = public_outcome(last)
                    value['x'] = dict(region=region, last_outcome=last, denials=len(denied), successes=len(successes),
                                      last_denied_at=denied[-1] if denied else None,
                                      restored_at=next((t for t in successes if denied and t>denied[-1]),None),
                                      last_success_at=successes[-1] if successes else None)
    except sqlite3.Error:
        pass
    try:
        with readonly(main_path) as db:
            db.execute('BEGIN')
            if session is not None and db.execute('SELECT 1 FROM studio_sessions WHERE session=?',(session,)).fetchone():
                value['reading'] = reading_health(db, session, now)
            if table_exists(db,'twitch_schedule_runs'):
                first = min(slots) if slots else now-7*86400
                for at,arm,code in db.execute("""SELECT scheduled_start,arm,result FROM twitch_schedule_runs
                        WHERE scheduled_start BETWEEN ? AND ? ORDER BY scheduled_start DESC LIMIT 10""",(first,now)):
                    if at not in slots and arm[:2] in ('ja','en') and code in ('failed','blocked','interrupted'):
                        slots[at] = ([],empty_slot(at,arm[:2],None))
            for members,result in slots.values():
                slot_progress(db,members,result,now)
    except sqlite3.Error:
        pass
    value['slots'] = [slots[k][1] for k in sorted(slots,reverse=True)[:10]]
    if value['slots'] and value['slots'][0]['slot'] != value['slot']:
        value.update(slot=value['slots'][0]['slot'],x=None,reading=None)
    return value
