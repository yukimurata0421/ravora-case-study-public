"""Reconcile only the scheduled window interrupted or missed on this physical boot."""
from dataclasses import dataclass
from pathlib import Path
import subprocess
import time

from ravora.twitch_chat import TwitchError
from ravora.twitch_fresh import POLL_SECONDS, WAIT_CODES
from ravora.twitch_schedule import ARMS, slot_at, slot_held
from ravora.twitch_schedule_api import prepare_channel, transient_read

BOOT_REASON = 'TWITCH_HOST_REBOOT'


@dataclass(frozen=True)
class Boot:
    id: str
    started: int
    ready: int = 0

    def overlaps(self, slot):
        return self.started < slot.end and slot.start <= max(self.started, self.ready)

    @classmethod
    def current(cls):
        boot_id = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        stamp = next(line.split()[1] for line in Path('/proc/stat').read_text().splitlines()
                     if line.startswith('btime '))
        started = int(stamp)
        # The host can finish booting after the next slot boundary. Use the system
        # manager's boot completion, never the age of a restarted user manager.
        status = subprocess.run(['systemctl', 'show', '--property=FinishTimestampMonotonic', '--value'],
                                capture_output=True, text=True, timeout=5, check=True)
        finished_us = int(status.stdout.strip())
        elapsed = finished_us / 1_000_000 if finished_us else time.monotonic()
        return cls(boot_id, started, started + int(elapsed))


def scheduled_timer_enabled(slot):
    timer = f'ray-twitch-slot@{ARMS[slot.arm]:02d}.timer'
    return all(subprocess.run(['systemctl', '--user', query, '--quiet', timer], timeout=5).returncode == 0
               for query in ('is-enabled', 'is-active'))


def note_stop(database, slot, kind):
    with database.connect() as db:
        db.execute('''INSERT INTO twitch_slot_stop_intent VALUES(?,?,?)
            ON CONFLICT(scheduled_start) DO UPDATE SET observed_at=excluded.observed_at,kind=excluded.kind
            WHERE twitch_slot_stop_intent.kind!='operator' ''', (slot.start, time.time(), kind))


def host_stopping():
    try:
        state = subprocess.run(['systemctl', 'is-system-running'], timeout=3, capture_output=True, text=True)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return state.stdout.strip() == 'stopping'


def note_signal(database, slot):
    note_stop(database, slot, 'host_shutdown' if host_stopping() else 'operator')


def eligible(db, slot, boot):
    if not boot.overlaps(slot) or slot_held(db,slot):
        return False
    intent = db.execute('SELECT kind,observed_at FROM twitch_slot_stop_intent WHERE scheduled_start=?',
                        (slot.start,)).fetchone()
    run = db.execute('SELECT arm,claimed_at,result,reason FROM twitch_schedule_runs WHERE scheduled_start=?',
                     (slot.start,)).fetchone()
    if not run:
        return True
    if run[0] != slot.arm:
        return False
    fresh = db.execute('''SELECT a.started_at,a.result,a.reason,b.boot_id FROM twitch_slot_fresh_runs a
        LEFT JOIN twitch_boot_attempts b USING(attempt) WHERE a.scheduled_start=? ORDER BY attempt DESC LIMIT 1''',
                       (slot.start,)).fetchone()
    if fresh:
        started, result, reason, prior_boot = fresh
        if prior_boot == boot.id:
            return result == 'retryable' and reason in WAIT_CODES
        if started >= boot.started:
            return False
        return (result == 'starting' or result == 'retryable' and reason in WAIT_CODES
                or bool(result == 'closed' and intent and intent[1] >= started))
    if run[1] >= boot.started:
        return False
    restart = db.execute('''SELECT f.reserved_at,s.stopped,t.reason FROM twitch_slot_restarts f
        LEFT JOIN studio_sessions s USING(session) LEFT JOIN twitch_fresh_triggers t USING(scheduled_start)
        WHERE f.scheduled_start=?''', (slot.start,)).fetchone()
    if restart:
        return (restart[0] < boot.started and
                (restart[1] is None or restart[2] in WAIT_CODES or bool(intent and intent[1] >= restart[0])))
    return (run[2] == 'claimed' or run[2:4] == ('failed', 'PUBLISH_RECOVERY_EXHAUSTED')
            or bool(intent and intent[1] >= run[1] and run[2] in ('stopped_early','interrupted')))


def stream_ids(db, slot):
    sessions = db.execute('''SELECT s.stream_id,s.identity_conflict,s.platform FROM studio_sessions s
        JOIN (SELECT session FROM twitch_schedule_runs WHERE scheduled_start=?
              UNION SELECT session FROM twitch_slot_restarts WHERE scheduled_start=?
              UNION SELECT session FROM twitch_slot_fresh_runs WHERE scheduled_start=?) AS owners USING(session)''',
                          (slot.start,) * 3).fetchall()
    if any(conflict or platform != 'twitch' for _, conflict, platform in sessions):
        raise TwitchError('TWITCH_BOOT_SOURCE_MISMATCH')
    from ravora.twitch_identity import retired_ids
    return {stream for stream, _, _ in sessions if stream} | retired_ids(db,slot.start)


def boot_ready(db, slot, boot, stop):
    if (not scheduled_timer_enabled(slot) or stop.is_set() or slot_at(time.time()) != slot
            or not eligible(db, slot, boot)):
        raise TwitchError('TWITCH_BOOT_WINDOW_CLOSED')
    return stream_ids(db, slot)


def reserve_boot(db, slot, boot, stop):
    # Called with local publisher flock, a fresh offline provider read and BEGIN IMMEDIATE.
    old_ids = boot_ready(db, slot, boot, stop)
    now = time.time()
    db.execute("""INSERT INTO twitch_schedule_runs (scheduled_start,arm,claimed_at,finished_at,result,reason)
        VALUES(?,?,?,?,'interrupted','HOST_BOOT_MISSED_START') ON CONFLICT DO NOTHING""",
               (slot.start, slot.arm, now, now))
    db.execute("""UPDATE twitch_schedule_runs SET result='interrupted',reason='HOST_REBOOT_RECONCILED_OFFLINE',
        finished_at=? WHERE scheduled_start=? AND result='claimed' AND claimed_at<?""", (now, slot.start, boot.started))
    db.execute("""UPDATE twitch_slot_fresh_runs SET finished_at=?,result='failed',reason='HOST_REBOOT_RECONCILED_OFFLINE'
        WHERE scheduled_start=? AND result='starting' AND started_at<?""", (now, slot.start, boot.started))
    attempt = db.execute("""INSERT INTO twitch_slot_fresh_runs(scheduled_start,started_at,trigger_reason,result)
        VALUES(?,?,?,'starting') RETURNING attempt""", (slot.start, now, BOOT_REASON)).fetchone()[0]
    db.execute('INSERT INTO twitch_boot_attempts VALUES(?,?,?)', (attempt, boot.id, boot.started))
    return attempt, old_ids


def recover_boot(database, directory, slot, boot, stop, studio):
    while not stop.is_set() and slot_at(time.time()) == slot and scheduled_timer_enabled(slot):
        with database.connect() as db:
            if not eligible(db, slot, boot):
                return 'boot_slot_not_eligible'
            stream_ids(db, slot)
        try:
            # Read-only until the publisher lock is acquired by the scheduled studio.
            channel = prepare_channel(directory, slot.language, update=False, independent_chat=True, stop=stop)
            if channel.get('offline') is not True:
                raise TwitchError('TWITCH_OFFLINE_UNCONFIRMED')
            if stop.is_set() or slot_at(time.time()) != slot:
                break
            studio(slot, boot, BOOT_REASON, stop)
            return 'boot_session_closed'
        except (Exception, SystemExit) as exc:
            if str(exc) == 'TWITCH_BOOT_WINDOW_CLOSED':
                return 'boot_slot_not_eligible'
            if str(exc) not in WAIT_CODES and not transient_read(exc):
                raise
        stop.wait(max(0, min(POLL_SECONDS, slot.end-time.time())))
    return 'boot_recovery_stopped'
