"""日本語枠の送出停止を検知する。送出する権限や復旧権限は持たない。

監視親が生成した子プロセスとの専用パイプだけを使う。DBの時刻、朗読の遅れ、
外部監視ファイルの欠測だけでは送出停止と判定しない。
"""

from dataclasses import dataclass
import os
import select
import signal
import subprocess
import sys
import threading
import time


# 内蔵の75秒の再接続、最後の接続・書き込みの時間を先に確保する。
NO_PROGRESS = 100.0
CLOSED_GRACE = 4.0
CLEANUP_GRACE = 35.0
EXIT_GRACE = 8.0
CHANNEL = 'RAY_JA_DELIVERY_FD'
RECOVERABLE = frozenset(('PUBLISH_RECOVERY_EXHAUSTED', 'JA_OUTPUT_STALLED', 'JA_OUTPUT_CLOSED'))
RESTART_TRIGGER = 'JA_CONFIRMED_OUTPUT_STOP'
_writer = None
_owner = None


@dataclass
class Progress:
    last: tuple | None = None
    last_time: float | None = None
    changed: float | None = None
    ended: float | None = None

    def observe(self, now, status):
        """同じ送出器で連続した観測だけ。移動中の瞬断・復旧中・正常な待機画面は対象外。"""
        sample = status.get('packets_muxed'), status.get('muxed_bytes')
        if any(type(n) is not int or n < 0 for n in sample):
            self.last_time = None
            return
        if self.last_time is None or not 0 <= now - self.last_time <= 5 or sample != self.last:
            self.last = sample
            self.changed = now
            self.ended = None
        self.last_time = now
        state = status.get('state')
        if state in ('closed', 'failed', 'stopped_during_recovery', 'stopped_without_media'):
            if self.ended is None:
                self.ended = now
            if now - self.ended >= CLOSED_GRACE:
                if status.get('error') == 'PUBLISH_RECOVERY_EXHAUSTED':
                    return status['error']
                if status.get('error') or state == 'failed' or min(sample) == 0:
                    return 'JA_OUTPUT_FAILED'
                return 'JA_OUTPUT_CLOSED'
        else:
            self.ended = None
        if (
            min(sample) > 0
            and state in ('writing', 'retry_wait', 'connecting', 'waiting_keyframe')
            and now - self.changed >= NO_PROGRESS
        ):
            return 'JA_OUTPUT_STALLED'


def child_channel():
    """指定された子の起動時だけ受け取る。他のツールや次の子には継承しない。"""
    global _writer, _owner
    value = os.environ.pop(CHANNEL, None)
    if value is not None:
        import stat

        fd = int(value)
        if fd <= 2 or not stat.S_ISFIFO(os.fstat(fd).st_mode):
            raise ValueError('INVALID_JA_MONITOR_FD')
        os.set_inheritable(fd, False)
        _writer = fd
        _owner = os.getpid()


def send(event):
    if _writer is not None and _owner == os.getpid():
        try:
            os.write(_writer, event)
        except OSError:
            print('JA_DELIVERY_PIPE_UNAVAILABLE', file=sys.stderr, flush=True)


def monitored(slot):
    return _writer is not None and _owner == os.getpid() and slot.arm == 'ja-19'


def eligible(db, slot):
    """元の送出が確定終了し、予約または停止意思のない枠だけ。未確定の行は補わない。"""
    if slot.arm != 'ja-19':
        return None
    row = db.execute(
        """
        SELECT r.session,r.result,r.reason FROM twitch_schedule_runs r
        JOIN studio_sessions s ON s.session=r.session
        WHERE r.scheduled_start=? AND r.arm=? AND r.finished_at IS NOT NULL
          AND s.stopped IS NOT NULL AND s.platform='twitch' AND s.mode='cloud'
          AND s.stream_id IS NOT NULL AND s.stream_id<>'' AND s.identity_conflict=0
          AND NOT EXISTS (SELECT 1 FROM twitch_slot_stop_intent WHERE scheduled_start=r.scheduled_start)
          AND NOT EXISTS (SELECT 1 FROM twitch_topic_endings WHERE scheduled_start=r.scheduled_start)
          AND NOT EXISTS (SELECT 1 FROM twitch_slot_restarts WHERE scheduled_start=r.scheduled_start)
          AND NOT EXISTS (SELECT 1 FROM twitch_slot_fresh_runs WHERE scheduled_start=r.scheduled_start)
        """,
        (slot.start, slot.arm),
    ).fetchone()
    if row and (
        (row[1] == 'failed' and row[2] in RECOVERABLE) or (row[1] == 'stopped_early' and row[2] is None)
    ):
        return row[0]
    return None


def defer_restart(database, slot, stopping, now):
    """同じ起動の失敗だけを既存のOnFailureへ渡す。ここでは送出も再試行もしない。"""
    import re
    from ravora.twitch_schedule import slot_at

    invocation = os.environ.get('INVOCATION_ID', '')
    if (
        not monitored(slot)
        or not re.fullmatch('[a-f0-9]{32}', invocation)
        or slot_at(now) != slot
        or (stopping is not None and stopping.is_set())
    ):
        return False
    with database.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if not eligible(db, slot):
            return False
        return bool(
            db.execute(
                """INSERT INTO twitch_fresh_triggers VALUES(?,?,?,?)
                      ON CONFLICT(scheduled_start) DO NOTHING""",
                (slot.start, invocation, RESTART_TRIGGER, now),
            ).rowcount
        )


class Watch:
    def __init__(self, transport, slot, stop):
        self.transport = transport
        self.slot = slot
        self.stop = stop
        self.finished = threading.Event()
        self.failed = threading.Event()
        self.reason = None
        self.thread = None

    def start(self):
        if (
            _writer is not None
            and self.slot is not None
            and self.slot.arm == 'ja-19'
            and self.transport is not None
        ):
            self.thread = threading.Thread(target=self._watch, daemon=True, name='ray-output-watch')
            self.thread.start()
        return self

    def _watch(self):
        tracker = Progress()
        while not self.finished.wait(1):
            if self.stop.is_set() or time.time() >= self.slot.end:
                return
            try:
                state = self.transport.status()
                fault = tracker.observe(time.monotonic(), state)
            except Exception:
                tracker = Progress()
                continue
            if fault and not self.finished.is_set() and not self.stop.is_set() and time.time() < self.slot.end:
                self.reason = fault
                self.failed.set()
                send(b'X')
                print(fault, file=sys.stderr, flush=True)
                return

    def check(self):
        if self.failed.is_set() and not self.stop.is_set():
            from ravora.live_transport import PublishError

            raise PublishError(self.reason)

    def finish(self):
        self.finished.set()
        if self.thread is not None:
            self.thread.join(0.25)


def supervise(command, *, grace=CLEANUP_GRACE, exit_grace=EXIT_GRACE):
    """実行中の子だけを監督。例外後も残った非daemonスレッドがOnFailureを遅らせない。"""
    read, write = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
    child = None
    previous = {}
    cancelled = False
    due = None
    try:

        def forward(signum, frame):
            nonlocal cancelled
            if signum in (signal.SIGINT, signal.SIGTERM):
                cancelled = True
            if child is not None and child.poll() is None:
                child.send_signal(signum)

        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGUSR1, signal.SIGHUP):
            previous[sig] = signal.signal(sig, forward)
        if cancelled:
            return 0
        child = subprocess.Popen(command, pass_fds=(write,), env={**os.environ, CHANNEL: str(write)})
        os.close(write)
        write = None
        if cancelled:
            child.terminate()
        failed = False
        while child.poll() is None:
            if read is None:
                time.sleep(0.2)
            elif select.select([read], [], [], 0.25)[0]:
                packet = os.read(read, 128)
                if not packet:
                    os.close(read)
                    read = None
                for event in packet:
                    if event not in (ord('X'), ord('F')):
                        continue
                    failed = True
                    limit = time.monotonic() + (exit_grace if event == ord('F') else grace)
                    due = min(limit, due) if due is not None else limit
            if not cancelled and due is not None and time.monotonic() >= due and child.poll() is None:
                print('JA_FAILED_CHILD_CLEANUP_TIMEOUT', file=sys.stderr, flush=True)
                child.kill()
                child.wait(timeout=5)
                return 1
        if cancelled:
            return 0 if child.returncode in (0, -signal.SIGTERM, -signal.SIGINT) else 1
        return int(failed or child.returncode != 0)
    finally:
        for fd in (read, write):
            if fd is not None:
                os.close(fd)
        for sig, handler in previous.items():
            signal.signal(sig, handler)
