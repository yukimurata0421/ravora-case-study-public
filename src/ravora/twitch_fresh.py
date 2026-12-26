"""New Twitch broadcasts after an unsuccessful same-slot restart."""
from contextlib import contextmanager
import re
import subprocess
import time

from ravora.twitch_chat import TwitchError
from ravora.twitch_schedule import ARMS, slot_at, slot_held
from ravora.twitch_schedule_api import fresh_channel, transient_read

POLL_SECONDS = 15
WAIT_CODES = frozenset({
    'PUBLISH_RECOVERY_EXHAUSTED', 'RAY_PUBLISHER_ALREADY_RUNNING',
    'TWITCH_CHANNEL_ALREADY_LIVE', 'TWITCH_SLOT_EXPIRED', 'TWITCH_NETWORK_UNAVAILABLE',
    'TWITCH_OFFLINE_UNCONFIRMED', 'TWITCH_HELIX_INVALID_DATA',
    *(f'{prefix}{status}' for prefix in ('TWITCH_HELIX_HTTP_', 'TWITCH_CHAT_VALIDATE_HTTP_')
      for status in (429, 500, 502, 503, 504)),
})


def systemd_restart_failure(database, slot, env):
    """Include already-running schedulers. Match the final reason from this invocation only."""
    unit = f'ray-twitch-slot@{ARMS[slot.arm]:02d}.service'
    invocation = env.get('MONITOR_INVOCATION_ID', '')
    if (env.get('MONITOR_UNIT') != unit or env.get('MONITOR_SERVICE_RESULT') != 'exit-code'
            or not re.fullmatch('[0-9a-f]{32}', invocation)):
        return None
    with database.connect() as db:
        if slot_held(db,slot):
            return None
        trigger = db.execute('SELECT invocation,reason FROM twitch_fresh_triggers WHERE scheduled_start=?',
                             (slot.start,)).fetchone()
        if trigger:
            from ravora.ja_delivery import RESTART_TRIGGER, eligible
            if trigger[0] == invocation and trigger[1] == RESTART_TRIGGER:
                return RESTART_TRIGGER if eligible(db,slot) else None
            return trigger[1] if trigger[0] == invocation and trigger[1] in WAIT_CODES else None
        legacy = db.execute("""SELECT 1 FROM twitch_schedule_runs r JOIN schema_migrations m ON m.version=29
            WHERE r.scheduled_start=? AND r.claimed_at<m.applied_at""",(slot.start,)).fetchone()
    if not legacy:
        return None
    # Slots already running at deployment have no typed trigger. Their scheduler
    # logged the transition; require both it and the terminal code, on this boot.
    result = subprocess.run(['journalctl', '--user', '-b', '--quiet', '--no-pager', '-o', 'cat',
                             '--since', '@'+str(slot.start), '_SYSTEMD_USER_UNIT='+unit,
                             '_SYSTEMD_INVOCATION_ID='+invocation, '--grep', '^[A-Z][A-Z0-9_]+$'],
                            capture_output=True, text=True, timeout=8)
    if result.returncode != 0:
        return None
    events = result.stdout.splitlines()
    if 'TWITCH_SLOT_TRANSPORT_RESTART' in events and events[-1] in WAIT_CODES:
        return events[-1]
    return None


def source_streams(db, slot, original, cause):
    source = db.execute("""SELECT s.stream_id,f.reserved_at,f.session,t.stream_id,t.stopped,t.identity_conflict
        FROM twitch_schedule_runs r JOIN studio_sessions s ON s.session=r.session
        LEFT JOIN twitch_slot_restarts f USING(scheduled_start)
        LEFT JOIN studio_sessions t ON t.session=f.session
        WHERE r.scheduled_start=? AND r.arm=? AND r.session=? AND r.finished_at IS NOT NULL
          AND (r.result='stopped_early' OR (r.result='failed' AND (r.reason='PUBLISH_RECOVERY_EXHAUSTED'
               OR (r.arm='ja-19' AND r.reason IN ('JA_OUTPUT_CLOSED','JA_OUTPUT_STALLED')
                   AND EXISTS(SELECT 1 FROM twitch_fresh_triggers g WHERE g.scheduled_start=r.scheduled_start
                              AND g.reason='JA_CONFIRMED_OUTPUT_STOP')))))
          AND s.platform='twitch' AND s.mode='cloud' AND s.stream_id IS NOT NULL
          AND s.stopped IS NOT NULL AND s.identity_conflict=0""",
        (slot.start,slot.arm,original)).fetchone()
    if (source is None or (source[1] is None and cause != 'RAY_PUBLISHER_ALREADY_RUNNING')
            or (source[2] is not None and (source[4] is None or source[5] != 0))):
        raise TwitchError('TWITCH_FRESH_SOURCE_MISMATCH')
    streams = {source[0]}
    if source[3]:
        streams.add(source[3])
    for result, session, stream, stopped, conflict in db.execute(
            """SELECT a.result,a.session,s.stream_id,s.stopped,s.identity_conflict FROM twitch_slot_fresh_runs a
               LEFT JOIN studio_sessions s USING(session) WHERE a.scheduled_start=?""",(slot.start,)):
        if result != 'retryable' or (session and (stopped is None or conflict != 0)):
            raise TwitchError('TWITCH_FRESH_ALREADY_HANDLED')
        if stream:
            streams.add(stream)
    from ravora.twitch_identity import retired_ids
    return streams | retired_ids(db,slot.start)


@contextmanager
def record_attempt(database, slot, original, cause, stop):
    # Caller holds publisher_lock. Recheck after setup and the last offline read.
    with database.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        from ravora.twitch_boot import BOOT_REASON, reserve_boot
        if cause == BOOT_REASON:
            attempt, old_ids = reserve_boot(db, slot, original, stop)
        else:
            if cause not in WAIT_CODES or stop.is_set() or slot_at(time.time()) != slot or slot_held(db, slot):
                raise TwitchError('TWITCH_FRESH_WINDOW_CLOSED')
            old_ids = source_streams(db,slot,original,cause)
            attempt = db.execute("""INSERT INTO twitch_slot_fresh_runs(scheduled_start,started_at,trigger_reason,result)
                VALUES(?,?,?,'starting') RETURNING attempt""",(slot.start,time.time(),cause)).fetchone()[0]
    result, reason = 'closed', None
    try:
        yield attempt, old_ids
        if stop.is_set():
            reason = 'OPERATOR_STOP'
    except BaseException as exc:
        code = str(exc)
        reason = code if re.fullmatch('[A-Z][A-Z0-9_]{0,79}',code) else 'TWITCH_FRESH_STUDIO_FAILED'
        result = 'retryable' if not stop.is_set() and reason in WAIT_CODES else 'failed'
        raise
    finally:
        with database.connect() as db:
            db.execute('UPDATE twitch_slot_fresh_runs SET result=?,reason=?,finished_at=? WHERE attempt=?',
                       (result,reason,time.time(),attempt))


def recover(database, directory, slot, original, cause, stop, studio, *, clock=time.time):
    """Poll read-only until reachable/offline. Each new broadcast has its own Studio session."""
    if cause not in WAIT_CODES:
        raise TwitchError('TWITCH_FRESH_INELIGIBLE')
    with database.connect() as db:
        if slot_held(db,slot):
            return 'fresh_slot_ended'
        source_streams(db, slot, original, cause)
    while not stop.is_set() and slot_at(clock()) == slot:
        try:
            # First observation outside the publisher lock. Studio rechecks under the lock.
            fresh_channel(directory,slot.language,stop)
            if stop.is_set() or slot_at(clock()) != slot:
                break
            studio(slot, original, cause, stop)
            return 'fresh_session_closed'
        except (Exception,SystemExit) as exc:
            if stop.is_set() or slot_at(clock()) != slot:
                break
            if str(exc) not in WAIT_CODES and not transient_read(exc):
                raise
        stop.wait(max(0, min(POLL_SECONDS, slot.end-clock())))
    return 'fresh_recovery_stopped' if stop.is_set() else 'fresh_slot_ended'
