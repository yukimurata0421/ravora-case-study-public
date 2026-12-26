"""配信や通知先を使わず、送出停止から失敗の引き継ぎを確認する。"""
import importlib.util
import unittest
if not importlib.util.find_spec('requests'):
    raise unittest.SkipTest('Install the youtube-live extra for this integration test.')


from contextlib import redirect_stdout
from datetime import datetime
import io
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ravora import ja_delivery as monitor
from scripts import guard_ja_slot, ja_slot_failure
from ravora import twitch_schedule_cli as schedule
from ravora.database import Database
from ravora.twitch_fresh import systemd_restart_failure
from ravora.twitch_schedule import JST, slot_at, reserve_slot_restart


def state(n, status='writing'):
    return {'state': status, 'packets_muxed': n, 'muxed_bytes': n * 20}


class Delivery(unittest.TestCase):
    def test_progress_and_recoveries(self):
        clock = monitor.Progress()
        for second in range(380):
            self.assertIsNone(clock.observe(second, state(1 + second // 78, 'retry_wait')))
        self.assertIsNone(clock.observe(450, state(200)))
        self.assertIsNone(clock.observe(900, state(200)))
        self.assertIsNone(clock.observe(901, {}))
        self.assertIsNone(clock.observe(902, state(200)))

    def test_connected_without_progress_not_a_reading_timeout(self):
        clock = monitor.Progress()
        for second in range(100):
            self.assertIsNone(clock.observe(second, state(40)))
        self.assertEqual(clock.observe(100, state(40)), 'JA_OUTPUT_STALLED')
        self.assertIsNone(clock.observe(101, state(41)))

    def test_no_initial_positive_sample(self):
        clock = monitor.Progress()
        for second in range(120):
            self.assertIsNone(clock.observe(second, state(0, 'connecting')))

    def test_closed_requires_confirmation(self):
        clock = monitor.Progress()
        for t in range(4):
            self.assertIsNone(clock.observe(t, state(30, 'closed')))
        self.assertEqual(clock.observe(4, state(30, 'closed')), 'JA_OUTPUT_CLOSED')

    def test_unconfirmed_or_permission_failure_permits_no_restart(self):
        for sample in (
            dict(state(30, 'failed'), error='PUBLISH_ACCESS_DENIED'),
            state(0, 'stopped_without_media'),
        ):
            clock = monitor.Progress()
            for t in range(4):
                self.assertIsNone(clock.observe(t, sample))
            self.assertNotIn(clock.observe(4, sample), monitor.RECOVERABLE)

    def test_worker_exit_cannot_block_on_failed_interpreter_shutdown(self):
        # Pythonの終了時に非daemonの子スレッドが残る条件。所有する試験用の子だけを終了。
        for event in ('F', 'X'):
            code = f"""import os, threading, time
threading.Thread(target=time.sleep,args=(7,)).start()
os.write(int(os.environ['RAY_JA_DELIVERY_FD']),b'{event}')
raise SystemExit(1)
"""
            import time

            start = time.monotonic()
            self.assertEqual(
                monitor.supervise([sys.executable, '-I', '-B', '-c', code], grace=0.2, exit_grace=0.2), 1
            )
            self.assertLess(time.monotonic() - start, 5)
        self.assertEqual(monitor.supervise([sys.executable, '-I', '-c', 'pass']), 0)

    def test_cancelled_or_off_air_never_kills(self):
        stop = threading.Event()
        w = monitor.Watch(None, None, stop)
        w.start()
        self.assertIsNone(w.thread)
        w.failed.set()
        stop.set()
        w.check()
        w.finish()
        with self.assertRaises(ValueError):
            guard_ja_slot.main(['run', '--hour', '11'])

    def test_notice_bound_to_one_invocation_and_no_raw_data(self):
        with (
            patch.dict(
                os.environ, {'MONITOR_UNIT': 'ray-twitch-slot@19.service', 'MONITOR_INVOCATION_ID': 'a' * 32}
            ),
            patch.object(ja_slot_failure, 'notify', return_value=True) as msg,
            patch.object(
                ja_slot_failure.subprocess,
                'run',
                return_value=SimpleNamespace(stdout='JA_OUTPUT_STALLED\nnot-for-discord', returncode=0),
            ) as journal,
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(ja_slot_failure.main('ray-twitch-slot@19.service'), 0)
            self.assertIn('100秒', msg.call_args.args[0])
            self.assertNotIn('not-for-discord', msg.call_args.args[0])
            self.assertIn('_SYSTEMD_INVOCATION_ID=' + 'a' * 32, journal.call_args.args[0])
            self.assertEqual(ja_slot_failure.main('ray-twitch-boot@19.service'), 2)
            msg.assert_called_once()
            msg.return_value = False
            self.assertEqual(ja_slot_failure.main('ray-twitch-slot@19.service'), 1)


class Handoff(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = Database(root / 'conversation.sqlite3')
        self.now = datetime(2026, 12, 25, 19, 45, tzinfo=JST).timestamp()
        self.slot = slot_at(self.now)
        self.stop = threading.Event()
        self.env = dict(
            INVOCATION_ID='a' * 32,
            MONITOR_INVOCATION_ID='a' * 32,
            MONITOR_UNIT='ray-twitch-slot@19.service',
            MONITOR_SERVICE_RESULT='exit-code',
        )
        self.enterContext(patch.dict(os.environ, self.env))
        self.enterContext(patch.object(monitor, 'monitored', return_value=True))
        self.enterContext(patch('time.time', return_value=self.now))
        self.enabled = self.enterContext(patch('ravora.twitch_boot.scheduled_timer_enabled', return_value=True))
        with self.db.connect() as db:
            db.execute(
                """INSERT INTO studio_sessions(session,platform,mode,sample_rate,fps,prefetch,
                chat_source,started,stopped,stream_id) VALUES('old','twitch','cloud',48000,30,1,'twitch',?,?,'source')""",
                (self.slot.start, self.now),
            )

    def stopped(self, code='JA_OUTPUT_STALLED'):
        def original(args, *, scheduled):
            self.assertNotIn('--restart-twitch-session', args)
            with self.db.connect() as db:
                db.execute(
                    "UPDATE twitch_schedule_runs SET session='old' WHERE scheduled_start=?", (scheduled.start,)
                )
            if code:
                raise SystemExit(code)

        with self.assertRaisesRegex((SystemExit, schedule.TwitchError), code or 'JA_OUTPUT_CLOSED'):
            schedule.launch(self.slot, self.db, original, stopping=self.stop)

    def test_confirmed_exit_hands_off_one_reservation(self):
        self.stopped()
        self.assertEqual(systemd_restart_failure(self.db, self.slot, self.env), monitor.RESTART_TRIGGER)
        old = dict(self.env, MONITOR_INVOCATION_ID='b' * 32)
        self.assertIsNone(systemd_restart_failure(self.db, self.slot, old))

        def restart(args, *, scheduled, operator_stop):
            self.assertIn('--restart-twitch-session', args)
            self.assertEqual(reserve_slot_restart(self.db, scheduled, 'old'), 'source')

        studio = Mock(side_effect=restart)
        for expected in ('restart_session_closed', 'delivery_restart_ineligible'):
            self.assertEqual(
                schedule.recover_delivery(self.db, self.slot, 'old', self.stop, studio, self.fail), expected
            )
        studio.assert_called_once()

    def test_unfinished_session_blocks_even_after_trigger(self):
        self.stopped('PUBLISH_RECOVERY_EXHAUSTED')
        with self.db.connect() as db:
            db.execute("UPDATE studio_sessions SET stopped=NULL WHERE session='old'")
        self.assertIsNone(systemd_restart_failure(self.db, self.slot, self.env))

    def test_refuse_generic_failure(self):
        self.stopped('TWITCH_SCHEDULE_FAILED')
        self.assertIsNone(systemd_restart_failure(self.db, self.slot, self.env))

    def test_closed_with_no_fault_and_timer_disabled(self):
        self.stopped(None)
        self.enabled.return_value = False
        self.assertEqual(
            schedule.recover_delivery(self.db, self.slot, 'old', self.stop, self.fail, self.fail),
            'delivery_restart_ineligible',
        )

    def test_stop_after_signal(self):
        self.stopped()
        self.stop.set()
        self.assertEqual(
            schedule.recover_delivery(self.db, self.slot, 'old', self.stop, self.fail, self.fail),
            'delivery_restart_ineligible',
        )
