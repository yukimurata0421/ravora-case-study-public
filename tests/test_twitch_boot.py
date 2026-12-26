import importlib.util
import unittest
if not importlib.util.find_spec('requests'):
    raise unittest.SkipTest('Install the youtube-live extra for this integration test.')

from datetime import datetime
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import requests
from ravora.database import Database
from ravora.twitch_boot import BOOT_REASON, Boot, eligible, note_stop, recover_boot
from ravora.twitch_chat import TwitchError
from ravora.twitch_fresh import record_attempt
from ravora.twitch_schedule import JST, slot_at
from test_twitch_schedule import command


class BootRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict('os.environ', RAVORA_TWITCH_CHANNEL='example_channel'))
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = Database(root / 'fixture.sqlite3')
        self.now = int(datetime(2026,11,26,12,34,tzinfo=JST).timestamp())
        self.slot = slot_at(self.now)
        self.boot = Boot('boot-B', self.now - 90)
        self.stop = threading.Event()
        self.enterContext(patch('time.time', side_effect=lambda: self.now))
        self.timer = self.enterContext(patch('ravora.twitch_boot.scheduled_timer_enabled', return_value=True))

    def allowed(self, boot=None):
        with self.db.connect() as db:
            return eligible(db, self.slot, boot or self.boot)

    def insert_original(self, result):
        with self.db.connect() as db:
            db.execute("""INSERT INTO twitch_schedule_runs(scheduled_start,arm,claimed_at,result)
                VALUES(?,?,?,?)""", (self.slot.start,self.slot.arm,self.slot.start,result))

    def attempt(self, boot=None):
        return record_attempt(self.db, self.slot, boot or self.boot, BOOT_REASON, self.stop)

    def test_reconcile_missed_slot_or_interrupted_original(self):
        self.assertTrue(self.allowed())
        self.assertFalse(self.allowed(Boot('old', self.slot.start-1)))
        self.assertTrue(self.allowed(Boot('crossed-boundary', self.slot.start-30, self.slot.start+90)))
        self.insert_original('claimed')
        with self.attempt() as (attempt, old):
            self.assertFalse(self.allowed())
            self.assertEqual(old,set())
            with self.assertRaisesRegex(TwitchError, 'WINDOW_CLOSED'), self.attempt():
                self.fail('second writer')
        self.assertFalse(self.allowed())
        with self.db.connect() as db:
            self.assertEqual(db.execute('SELECT result,reason FROM twitch_schedule_runs').fetchone(),
                             ('interrupted','HOST_REBOOT_RECONCILED_OFFLINE'))
            self.assertEqual(db.execute('SELECT attempt,boot_id FROM twitch_boot_attempts').fetchone(),
                             (attempt,self.boot.id))

    def test_hard_reboot_again_after_unfinished_attempt_requires_offline_and_new_boot(self):
        self.insert_original('claimed')
        with self.db.connect() as db:
            db.execute("""INSERT INTO twitch_slot_fresh_runs(scheduled_start,started_at,trigger_reason,result)
                VALUES(?,?,?,'starting')""", (self.slot.start,self.now,BOOT_REASON))
            db.execute("INSERT INTO twitch_boot_attempts VALUES(1,?,?)",(self.boot.id,self.boot.started))
        self.assertFalse(self.allowed())
        new_boot = Boot('boot-C',self.now+60)
        self.now += 90
        self.assertTrue(self.allowed(new_boot))
        with self.attempt(new_boot):
            pass
        with self.db.connect() as db:
            self.assertEqual(db.execute('SELECT result,reason FROM twitch_slot_fresh_runs ORDER BY attempt').fetchall(),
                             [('failed','HOST_REBOOT_RECONCILED_OFFLINE'),('closed',None)])

    def test_completed_manual_stop_disabled_timer_and_expiry(self):
        self.insert_original('stopped_early')
        self.assertFalse(self.allowed())
        note_stop(self.db, self.slot, 'host_shutdown')
        self.assertTrue(self.allowed())
        self.timer.return_value = False
        with self.assertRaisesRegex(TwitchError, 'WINDOW_CLOSED'), self.attempt(): self.fail()
        self.timer.return_value = True
        note_stop(self.db, self.slot, 'operator')
        note_stop(self.db, self.slot, 'host_shutdown')
        self.assertFalse(self.allowed())
        self.assertEqual(command.launch(self.slot,self.db,Mock(),clock=lambda:self.now), 'slot_held')
        self.now = self.slot.end
        worker = Mock()
        self.assertEqual(recover_boot(self.db,None,self.slot,self.boot,self.stop,worker),'boot_recovery_stopped')
        worker.assert_not_called()

    def test_network_returns_then_offline_then_retryable_transport_and_one_completion(self):
        attempts = []
        def studio(slot, boot, cause, stop):
            self.assertEqual((slot,boot,cause,stop),(self.slot,self.boot,BOOT_REASON,self.stop))
            with self.attempt() as (number, _):
                attempts.append(number)
                if len(attempts) == 1: raise TwitchError('PUBLISH_RECOVERY_EXHAUSTED')
        reads = [requests.Timeout(), TwitchError('TWITCH_CHANNEL_ALREADY_LIVE'), {'offline':None},
                 {'offline':True}, {'offline':True}]
        with (patch('ravora.twitch_boot.prepare_channel',side_effect=reads) as fetch,
              patch.object(self.stop,'wait') as delay):
            self.assertEqual(recover_boot(self.db,None,self.slot,self.boot,self.stop,studio),'boot_session_closed')
            self.assertEqual(fetch.call_count,5)
            self.assertEqual(delay.call_count,4)
        self.assertEqual(attempts,[1,2])
        self.assertFalse(self.allowed())

    def test_recovery_entry_point_and_operator_hold(self):
        from ravora import youtube_live
        def studio(slot, boot, cause, stop):
            with record_attempt(self.db,slot,boot,cause,stop):
                pass
        with (patch.object(command, 'DB', self.db.path),
              patch('ravora.twitch_boot.Boot.current',return_value=self.boot),
              patch('ravora.twitch_boot.prepare_channel',return_value={'offline':True}),
              patch('signal.signal'), patch.object(youtube_live,'start_fresh',side_effect=studio) as sender):
            command.main(['boot-recover','--hour','11'])
            command.main(['boot-recover','--hour','11'])
            self.assertEqual(sender.call_count,1)
        note_stop(self.db, self.slot, 'operator')
        with self.db.connect() as db:
            self.assertEqual(db.execute('SELECT kind FROM twitch_slot_stop_intent').fetchone(),('operator',))

    def test_clock_crosses_boundary_during_provider_read_and_identity_conflict(self):
        def late(*a,**kw):
            self.now = self.slot.end
            return {'offline':True}
        studio = Mock()
        with patch('ravora.twitch_boot.prepare_channel',side_effect=late):
            recover_boot(self.db,None,self.slot,self.boot,self.stop,studio)
        studio.assert_not_called()
        self.now -= 60
        self.insert_original('claimed')
        with self.db.connect() as db:
            db.execute("""INSERT INTO studio_sessions(session,platform,mode,sample_rate,fps,prefetch,chat_source,
                started,stream_id,identity_conflict) VALUES('old','twitch','cloud',48000,30,1,'twitch',?,'old-id',1)""",
                       (self.slot.start,))
            db.execute("UPDATE twitch_schedule_runs SET session='old'")
        with self.assertRaisesRegex(TwitchError,'SOURCE_MISMATCH'), self.attempt(): self.fail()
