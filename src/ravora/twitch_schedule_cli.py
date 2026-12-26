#!/usr/bin/env python3
"""Plan or run the current Twitch slot and its independent market observer."""
import argparse
from contextlib import ExitStack
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import sys
import time
import threading

ROOT=Path.cwd()

from ravora.database import Database, route
from ravora.luna_program import schedule_store
from ravora.twitch_schedule import JST, PREPARE_SECONDS, SAMPLE_PERIOD, ARMS, DAILY_SCHEDULE_START, next_slot, promotion_time, recorded_slot, sample_slots, slot_at, slot_held, slots_on
from ravora.twitch_identity import TwitchError, channel_login
from ravora.youtube_auth import publisher_lock

DB=ROOT/'state/conversation.sqlite3'
DIRECTORY=ROOT/'state/twitch'


def plan_promotions(database, stamp):
    day = datetime.fromtimestamp(stamp,JST).date()
    slots = [s for offset in range(15) for s in slots_on(day+timedelta(days=offset))]
    plans = [(s.start, promotion_time(s), int(stamp)) for s in slots if s.start>=DAILY_SCHEDULE_START and promotion_time(s) and promotion_time(s)>=stamp]
    expected = {start for start, _, _ in plans}
    with database.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        future = db.execute("""SELECT scheduled_start FROM twitch_schedule_promotions WHERE
            outcome='planned' AND posted_at IS NULL AND planned_at>=? AND scheduled_start<=?""",
            (stamp,slots[-1].start)).fetchall()
        db.executemany("""DELETE FROM twitch_schedule_promotions WHERE scheduled_start=? AND outcome='planned'
                       AND posted_at IS NULL AND planned_at>=?""", [(start,stamp) for start, in future if start not in expected])
        db.executemany("""INSERT INTO twitch_schedule_promotions(scheduled_start,planned_at,outcome,updated_at)
                       VALUES(?,?,'planned',?) ON CONFLICT(scheduled_start) DO NOTHING""",plans)


def record_promotion(database, slot, posted_at, now):
    if posted_at is not None and not slot.start <= posted_at <= now:
        raise ValueError('INVALID_POST_TIME')
    if posted_at is not None and posted_at >= slot.end:
        raise ValueError('POST_OUTSIDE_SLOT')
    if posted_at is None and now < slot.end:
        raise ValueError('SLOT_NOT_FINISHED')
    outcome = 'posted' if posted_at is not None else 'skipped'
    with database.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        old = db.execute('SELECT outcome,posted_at FROM twitch_schedule_promotions WHERE scheduled_start=?',(slot.start,)).fetchone()
        if old and old[0]!='planned' and old!=(outcome,posted_at):
            raise ValueError('POST_ALREADY_RECORDED')
        db.execute("""INSERT INTO twitch_schedule_promotions(scheduled_start,planned_at,outcome,posted_at,updated_at)
            VALUES(?,?,?,?,?) ON CONFLICT(scheduled_start) DO UPDATE SET outcome=excluded.outcome,
            posted_at=excluded.posted_at,updated_at=excluded.updated_at""",
            (slot.start,promotion_time(slot),outcome,posted_at,int(now)))
    return outcome


def jst_time(value):
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=JST)
    return int(stamp.timestamp())


def launch(slot, database, studio, *, clock=None, stopping=None):
    from ravora.ja_delivery import RECOVERABLE, defer_restart, monitored
    if clock is None:
        clock = time.time
    try:
        result = _launch_original(slot,database,studio,clock)
    except (SystemExit, Exception) as exc:
        if monitored(slot):
            if str(exc) in RECOVERABLE:
                defer_restart(database,slot,stopping,clock())
            raise
        if (str(exc) != 'PUBLISH_RECOVERY_EXHAUSTED' or slot_at(clock()) != slot
                or stopping is not None and stopping.is_set()):
            raise
        with database.connect() as db:
            prior = db.execute("""SELECT r.session FROM twitch_schedule_runs r JOIN studio_sessions s USING(session)
                WHERE r.scheduled_start=? AND r.result='failed' AND r.reason='PUBLISH_RECOVERY_EXHAUSTED'
                  AND s.stopped IS NOT NULL AND s.stream_id IS NOT NULL AND s.identity_conflict=0
                  AND NOT EXISTS(SELECT 1 FROM twitch_slot_restarts f WHERE f.scheduled_start=r.scheduled_start)""",
                (slot.start,)).fetchone()
        if not prior:
            raise
    else:
        if (result=='stopped_early' and monitored(slot)
                and (stopping is None or not stopping.is_set()) and slot_at(clock())==slot):
            with database.connect() as db:
                if slot_held(db,slot):
                    return result
            defer_restart(database,slot,stopping,clock())
            raise TwitchError('JA_OUTPUT_CLOSED')
        return result
    # run() acquires the publisher lock, reserves once, then rechecks channel identity/offline.
    print('TWITCH_SLOT_TRANSPORT_RESTART',flush=True)
    try:
        studio(['--mode','cloud','--publish-twitch','--restart-twitch-session',prior[0],
                '--until-stopped','--prefetch','--port','0'],scheduled=slot)
    except (SystemExit, Exception) as exc:
        from ravora.twitch_fresh import WAIT_CODES
        invocation=os.environ.get('INVOCATION_ID')
        if (invocation and str(exc) in WAIT_CODES and slot_at(clock()) == slot
                and not (stopping is not None and stopping.is_set())):
            with database.connect() as db:
                db.execute("""INSERT INTO twitch_fresh_triggers VALUES(?,?,?,?)
                    ON CONFLICT(scheduled_start) DO NOTHING""",(slot.start,invocation,str(exc),clock()))
        raise
    return 'restart_session_closed'


def recover_delivery(database, slot, original, stopping, studio, fresh):
    """送出子の終了後に1回だけ、既存の排他・予約・オフライン照合を通す。"""
    from ravora.ja_delivery import RESTART_TRIGGER
    from ravora.twitch_boot import scheduled_timer_enabled
    from ravora.twitch_fresh import WAIT_CODES, recover, systemd_restart_failure
    if (stopping.is_set() or slot_at(time.time())!=slot or not scheduled_timer_enabled(slot)
            or systemd_restart_failure(database,slot,os.environ)!=RESTART_TRIGGER):
        return 'delivery_restart_ineligible'
    try:
        # youtube_live が publisher_lock 内で reserve_slot_restart を確定し、
        # recovery_channel と送出直前の confirm_channel でオフラインを確認する。
        studio(['--mode','cloud','--publish-twitch','--restart-twitch-session',original,
                '--until-stopped','--prefetch','--port','0'],scheduled=slot,operator_stop=stopping)
    except (SystemExit,Exception) as exc:
        if (str(exc) not in WAIT_CODES or stopping.is_set() or slot_at(time.time())!=slot
                or not scheduled_timer_enabled(slot)):
            raise
        return recover(database,DIRECTORY,slot,original,str(exc),stopping,fresh)
    return 'restart_session_closed'


def _launch_original(slot,database,studio,clock):
    with database.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if slot_held(db, slot):
            return 'slot_held'
        claimed=db.execute("""INSERT INTO twitch_schedule_runs(scheduled_start,arm,claimed_at,result)
            VALUES(?,?,?,'claimed') ON CONFLICT(scheduled_start) DO NOTHING""",
            (slot.start,slot.arm,clock())).rowcount
    if not claimed:
        return 'already_claimed'
    result, reason='interrupted', None
    try:
        studio(['--mode','cloud','--publish-twitch','--host-language',slot.language,'--prefetch',
                '--seconds',str(max(1,slot.end-int(clock()))),'--port','0'], scheduled=slot)
        if clock() < slot.end-2:
            result = 'stopped_early'
        else:
            with database.connect() as db:
                confirmed = db.execute('''SELECT 1 FROM twitch_schedule_runs r JOIN studio_sessions s USING(session)
                    JOIN studio_audience a ON a.session=s.session AND a.stream_id=s.stream_id AND a.status='live'
                    WHERE r.scheduled_start=? AND s.identity_conflict=0 LIMIT 1''', (slot.start,)).fetchone()
            result = 'finished' if confirmed else 'unconfirmed'
    except (SystemExit, Exception) as exc:
        code=str(exc)
        reason=code if code.isascii() and code.replace('_','').isalnum() and code.isupper() and len(code)<80 else 'STUDIO_FAILED'
        result='blocked' if reason in ('RAY_PUBLISHER_ALREADY_RUNNING','TWITCH_CHANNEL_ALREADY_LIVE',
                                       'TWITCH_CHANNEL_AUTHORIZATION_REQUIRED','TWITCH_SLOT_EXPIRED') else 'failed'
        raise
    finally:
        with database.connect() as db:
            if result == 'stopped_early' and db.execute(
                    'SELECT 1 FROM twitch_topic_endings WHERE scheduled_start=?',(slot.start,)).fetchone():
                reason = 'RAY_TOPIC_COMPLETE'
            db.execute('UPDATE twitch_schedule_runs SET result=?,reason=?,finished_at=? WHERE scheduled_start=?',
                       (result,reason,clock(),slot.start))
    return result


def collect(slots, dbfile, stamp):
    from ravora.twitch_market import sample

    if not slots:
        return 'outside_schedule'
    database = Database(dbfile)
    pending = []
    with database.connect() as db:
        for slot in slots:
            tick = int(stamp-slot.start) // SAMPLE_PERIOD
            recorded = db.execute('SELECT 1 FROM twitch_schedule_market WHERE scheduled_start=? AND tick=?',
                                  (slot.start, tick)).fetchone()
            if not recorded:
                pending.append((slot, tick))
    if not pending:
        return 'already_sampled'
    # Two adjacent slots can use different Twitch category languages.
    observations = {}
    for slot, tick in pending:
        if slot.language not in observations:
            observations[slot.language] = sample(DIRECTORY, slot)
        market, peers = observations[slot.language]
        with database.connect() as db:
            db.execute('INSERT INTO twitch_schedule_market VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING',
                       (slot.start, tick, stamp, *market, *peers))
    if any(market[0]=='error' or peers[0] is None for market,peers in observations.values()):
        raise TwitchError('TWITCH_MARKET_SAMPLE_INCOMPLETE')
    return 'partial' if any(market[0]=='partial' for market,_ in observations.values()) else 'complete'


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command',choices=('plan','check','authorize','authorize-pin','authorize-irc','run','recover','boot-recover','sample','plan-posts','mark-post','review','audience-costs',
                                           'moderation-list','moderation-show','moderation-approve','moderation-dismiss','moderation-unblock'))
    parser.add_argument('--incident',help='Exact incident ID shown by moderation-list')
    parser.add_argument('--prepare-before-slot', action='store_true', help='Start private preparation in the two minutes before this slot')
    parser.add_argument('--hour',type=int,choices=range(24))
    parser.add_argument('--slot-start', type=jst_time, help='JST slot start, YYYY-MM-DDTHH:00')
    parser.add_argument('--from-jst',type=jst_time,help='First included slot start for audience-costs')
    parser.add_argument('--until-jst',type=jst_time,help='Exclusive slot start for audience-costs')
    group=parser.add_mutually_exclusive_group()
    group.add_argument('--posted-at',type=jst_time, help='Actual time of the manual post, JST')
    group.add_argument('--skipped',action='store_true')
    args=parser.parse_args(argv)
    previous_mask = os.umask(0o077)
    try:
        return run_command(args, parser)
    finally:
        os.umask(previous_mask)


def run_command(args, parser):
    now=time.time()
    if args.command.startswith('moderation-'):
        import re
        import sqlite3
        from ravora.twitch_moderation import inspect_review, list_reviews, resolve
        action = args.command.removeprefix('moderation-')
        if action != 'list' and not re.fullmatch(r'[0-9a-f]{64}', args.incident or ''):
            parser.error('moderation decision requires --incident with an exact ID')
        with Database.existing(DB, readonly=action in ('list','show')).connect() as db:
            if action=='list':
                db.row_factory = sqlite3.Row
                print(json.dumps([dict(row) for row in list_reviews(db)], ensure_ascii=False, indent=2))
            elif action=='show':
                details = inspect_review(db, args.incident, now)
                if details is None:
                    parser.error('unknown moderation incident')
                print(json.dumps(details, ensure_ascii=False, indent=2))
            elif not resolve(db, args.incident, action=action):
                if action == 'approve':
                    parser.error('approval requires a reviewed spam verdict and intact, unexpired evidence')
                parser.error('incident is not eligible for this moderation decision')
            else:
                print('moderation_'+action)
        return
    if args.command=='plan-posts':
        database=Database(DB)
        plan_promotions(database,now)
        with database.connect() as db:
            for slot,stamp,state in db.execute("SELECT scheduled_start, planned_at, outcome FROM twitch_schedule_promotions WHERE planned_at>=? ORDER BY scheduled_start",(int(now),)):
                current = slot_at(slot)
                if current and current.start == slot:
                    print(datetime.fromtimestamp(stamp,JST).isoformat(timespec='minutes'),current.arm,state)
        return
    if args.command=='mark-post':
        slot=slot_at(args.slot_start) if args.slot_start is not None else None
        if (slot is None and args.slot_start is not None and args.slot_start < now
                and (route(DB) is not None or DB.is_file())):
            with Database.existing(DB, readonly=True).connect() as db:
                row = db.execute('SELECT arm FROM twitch_schedule_runs WHERE scheduled_start=?',(args.slot_start,)).fetchone()
            if row:
                slot = recorded_slot(args.slot_start, row[0])
        if not slot or slot.start!=args.slot_start or (args.posted_at is None and not args.skipped):
            parser.error('mark-post requires an exact slot start and --posted-at or --skipped')
        print(record_promotion(Database(DB),slot,args.posted_at,now))
        return
    if args.command=='audience-costs':
        from ravora.studio_report import scheduled_audience_costs
        with Database.existing(DB,readonly=True).connect() as db:
            db.execute('BEGIN')
            value=scheduled_audience_costs(db,args.from_jst if args.from_jst is not None else 0,
                                          args.until_jst if args.until_jst is not None else now)
        print(json.dumps(value,ensure_ascii=False,indent=2))
        return
    if args.command=='review':
        from ravora.ray_public import project
        with Database.existing(DB,readonly=True).connect() as db:
            db.execute('BEGIN')
            print(json.dumps(project(db,now)['experiment']['exploration'],ensure_ascii=False,indent=2))
        return
    if args.command=='plan':
        day=datetime.fromtimestamp(now,JST).date()
        for delta in range(7):
            for slot in slots_on(day+timedelta(days=delta)):
                print(slot.start_jst,datetime.fromtimestamp(slot.end,JST).strftime('%H:%M'),slot.arm)
        slot=next_slot(now)
        print('Next:',slot.start_jst,slot.arm)
        return
    channel_login()
    if args.command=='authorize-irc':
        from ravora.twitch_schedule_api import authorize_channel
        authorize_channel(DIRECTORY/'irc-oauth.json', ('chat:read',))
        print('TWITCH_IRC_READ_AUTHORIZED')
        return
    if args.command=='authorize-pin':
        from ravora.twitch_schedule_api import authorize_pin
        authorize_pin(DIRECTORY)
        print('TWITCH_WELCOME_PIN_AUTHORIZED')
        return
    if args.command=='authorize':
        from ravora.twitch_schedule_api import authorize_metadata
        authorize_metadata(DIRECTORY)
        print('TWITCH_SCHEDULE_AUTHORIZED')
        return
    if args.command=='check':
        from ravora.twitch_schedule_api import prepare_channel
        with publisher_lock(ROOT/'state/youtube',busy_code='RAY_PUBLISHER_ALREADY_RUNNING'):
            print(json.dumps(prepare_channel(DIRECTORY,next_slot(now).language,update=False)))
        return
    if args.command=='sample':
        print(collect(sample_slots(now), DB, now))
        return
    slot = slot_at(now, launching=args.command == 'run')
    if slot is None and args.prepare_before_slot and args.command == 'run' and args.hour is not None:
        upcoming = next_slot(now)
        if ARMS[upcoming.arm] == args.hour and 0 < upcoming.start-now <= PREPARE_SECONDS:
            run_scheduled(upcoming, preroll=True)
            return
    if slot is None or (args.hour is not None and args.hour != ARMS[slot.arm]):
        print('outside_requested_slot')
        return
    if args.command == 'boot-recover':
        import signal
        from ravora.twitch_boot import Boot, note_signal, recover_boot, scheduled_timer_enabled
        boot = Boot.current()
        if not boot.overlaps(slot) or not scheduled_timer_enabled(slot):
            print('no_enabled_slot_interrupted_by_boot')
            return
        from ravora import youtube_live
        stopping = threading.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: stopping.set())
        database = schedule_store(ROOT,slot,DB)
        try:
            print(recover_boot(database, DIRECTORY, slot, boot, stopping, youtube_live.start_fresh))
        finally:
            if stopping.is_set():
                note_signal(database, slot)
        return
    if args.command=='recover':
        import signal
        from ravora.ja_delivery import RESTART_TRIGGER
        from ravora.twitch_fresh import recover, systemd_restart_failure
        if args.hour is None:
            return
        stopping=threading.Event()
        for signum in (signal.SIGTERM,signal.SIGINT):
            signal.signal(signum,lambda *_: stopping.set())
        database=schedule_store(ROOT,slot,DB)
        cause=systemd_restart_failure(database,slot,os.environ)
        if cause is None:
            return
        with database.connect() as db:
            row=db.execute('SELECT session FROM twitch_schedule_runs WHERE scheduled_start=?',(slot.start,)).fetchone()
        if row and row[0]:
            from ravora import youtube_live
            try:
                if cause==RESTART_TRIGGER:
                    print(recover_delivery(database,slot,row[0],stopping,youtube_live.main,youtube_live.start_fresh))
                else:
                    print(recover(database,DIRECTORY,slot,row[0],cause,stopping,youtube_live.start_fresh))
            finally:
                if stopping.is_set():
                    from ravora.twitch_boot import note_signal
                    note_signal(database,slot)
        return
    run_scheduled(slot)


def run_scheduled(slot, *, preroll=False):
    import signal
    from ravora import youtube_live
    database = schedule_store(ROOT,slot,DB)
    stopping = threading.Event()
    def save_stop_intent():
        if stopping.is_set():
            from ravora.twitch_boot import note_signal
            note_signal(database,slot)

    with ExitStack() as stack, ExitStack() as on_exit:
        if preroll:
            for sig in (signal.SIGINT, signal.SIGTERM):
                previous = signal.signal(sig, lambda *_: stopping.set())
                stack.callback(signal.signal, sig, previous)
        on_exit.callback(save_stop_intent)
        prep = None
        if preroll:
            from ravora.twitch_boot import scheduled_timer_enabled
            if not scheduled_timer_enabled(slot):
                print('slot_timer_disabled')
                return
            with database.connect() as db:
                if slot_held(db, slot):
                    print('slot_held')
                    return
            try:
                prep = youtube_live.prepare_slot(stack, slot, stopping)
            except Exception as exc:
                print('TWITCH_SLOT_PREPARATION_DEGRADED', type(exc).__name__, flush=True)
            while (remaining := slot.start-time.time()) > 0:
                if prep:
                    prep.prime()
                    if prep.article_first and prep.ready:
                        break
                if stopping.wait(min(remaining,.25)):
                    return
            if not scheduled_timer_enabled(slot):
                print('slot_timer_disabled')
                return
        if stopping.is_set() or not youtube_live.in_launch_window(slot, launching=True, preparation=prep):
            return
        plan_promotions(database,time.time())
        def studio(args, *, scheduled):
            options = {'slot_preparation':prep} if prep is not None else {}
            youtube_live.main(args, scheduled=scheduled, operator_stop=stopping, **options)
        print(launch(slot,database,studio,stopping=stopping))


def entrypoint():
    from ravora.ja_delivery import child_channel, send
    child_channel()
    try:
        main()
    except SystemExit as exc:
        if exc.code not in (None, 0):
            send(b'F')
        raise
    except Exception as exc:
        send(b'F')
        code=str(exc)
        sys.exit(code if isinstance(exc,TwitchError) or (code.isupper() and code.replace('_','').isalnum()) else 'TWITCH_SCHEDULE_FAILED')


if __name__ == '__main__':
    entrypoint()
