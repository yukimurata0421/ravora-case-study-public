import importlib.util
import unittest
if not importlib.util.find_spec('av') or not importlib.util.find_spec('numpy') or not importlib.util.find_spec('requests'):
    raise unittest.SkipTest('Install the youtube-live extra for this integration test.')

from datetime import datetime
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import requests

from ravora.speech_priority import SpeechPriority
from ravora.database import Database
from ravora.twitch_fresh import record_attempt, recover, systemd_restart_failure
from ravora.twitch_schedule import JST, Slot, next_slot, predecessor, slot_at
from ravora.twitch_chat import TwitchError
from test_twitch_schedule import command


class FreshBroadcastTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict('os.environ', RAVORA_TWITCH_CHANNEL='example_channel'))
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(folder)
        self.db = Database(self.root/'state/conversation.sqlite3')
        self.now = datetime(2026,11,26,12,34,tzinfo=JST).timestamp()
        self.slot = slot_at(self.now)
        self.stop = threading.Event()
        self.cause = 'PUBLISH_RECOVERY_EXHAUSTED'
        self.insert_session('original','old')
        self.insert_session('resumed',None)
        with self.db.connect() as db:
            db.execute("INSERT INTO twitch_schedule_runs VALUES(?,?,?,?,'failed',?,'original')",
                       (self.slot.start,self.slot.arm,self.slot.start,self.now,self.cause))
            db.execute("INSERT INTO twitch_slot_restarts VALUES(?,?,'resumed')",(self.slot.start,self.now))
        self.enterContext(patch('ravora.twitch_fresh.time.time',side_effect=lambda:self.now))
        self.enterContext(patch.object(self.stop,'wait',side_effect=self.advance))
        self.offline = self.enterContext(patch('ravora.twitch_schedule_api.prepare_channel',
                                               return_value={'offline':True,'matches_slot':True}))
        self.env = dict(MONITOR_UNIT='ray-twitch-slot@11.service',MONITOR_INVOCATION_ID='a'*32,
                        MONITOR_SERVICE_RESULT='exit-code')

    def insert_session(self, session, stream):
        with self.db.connect() as db:
            db.execute("""INSERT INTO studio_sessions(session,platform,mode,sample_rate,fps,prefetch,
                chat_source,started,stopped,stream_id) VALUES(?,'twitch','cloud',48000,30,1,'twitch',?,?,?)""",
                (session,self.slot.start,self.now,stream))

    def advance(self, seconds):
        self.now += seconds
        return self.stop.is_set()

    def recover(self, studio):
        return recover(self.db,None,self.slot,'original',self.cause,self.stop,studio,clock=lambda:self.now)

    def test_recover_after_timeout_live_and_failed_new_broadcast(self):
        self.offline.side_effect=[requests.Timeout(),TwitchError('TWITCH_CHANNEL_ALREADY_LIVE'),{'offline':None,'matches_slot':True},
                                  {'offline':True,'matches_slot':True},{'offline':True,'matches_slot':True}]
        streams=[]
        def studio(slot, original, cause, stop):
            with record_attempt(self.db,slot,original,cause,stop) as (attempt, prior):
                self.assertEqual(prior,set(['old',*streams]))
                name='new'+str(attempt)
                self.insert_session(name,name)
                with self.db.connect() as db:
                    db.execute('UPDATE twitch_slot_fresh_runs SET session=? WHERE attempt=?',(name,attempt))
                streams.append(name)
                if len(streams)==1:
                    raise TwitchError(self.cause)
        self.assertEqual(self.recover(studio),'fresh_session_closed')
        self.assertEqual(self.offline.call_count,5)
        self.assertIsNone(predecessor(self.db,Slot(self.slot.end+7200,'en-11')))
        self.assertEqual(predecessor(self.db,next_slot(self.now)),('new2',))
        self.assertEqual(predecessor(self.db,Slot(self.slot.end, 'en-11')),('new2',))
        with self.db.connect() as db:
            self.assertEqual(db.execute('SELECT result,session FROM twitch_slot_fresh_runs ORDER BY attempt').fetchall(),
                             [('retryable','new1'),('closed','new2')])
            self.assertEqual(db.execute('SELECT result,session FROM twitch_schedule_runs').fetchone(),('failed','original'))
            self.assertEqual(db.execute('SELECT session FROM twitch_slot_restarts').fetchone(),('resumed',))
        with self.assertRaisesRegex(TwitchError,'ALREADY_HANDLED'):
            self.recover(Mock())

    def test_slot_expiry_during_offline_read_never_opens_sender(self):
        def slow_read(*_,**kwargs):
            self.now=self.slot.end
            return {'offline':True,'matches_slot':True}
        self.offline.side_effect=slow_read
        studio=Mock()
        self.assertEqual(self.recover(studio),'fresh_slot_ended')
        studio.assert_not_called()
        with self.assertRaisesRegex(TwitchError,'WINDOW_CLOSED'):
            with record_attempt(self.db,self.slot,'original',self.cause,self.stop):
                self.fail()

    def test_operator_stop_during_outage_and_permanent_failures(self):
        self.offline.side_effect=requests.Timeout()
        self.stop.wait.side_effect=lambda _: self.stop.set()
        studio=Mock()
        self.assertEqual(self.recover(studio),'fresh_recovery_stopped')
        self.stop.clear()
        for error in (TwitchError('TWITCH_SCHEDULE_AUTHORIZATION_MISMATCH'),requests.exceptions.SSLError()):
            self.offline.side_effect=error
            with self.assertRaises(type(error)):
                self.recover(studio)
        studio.assert_not_called()

    def test_running_restart_and_unresolved_fresh_attempt_block_other_senders(self):
        with self.db.connect() as db:
            db.execute("UPDATE studio_sessions SET stopped=NULL WHERE session='resumed'")
        with self.assertRaisesRegex(TwitchError,'SOURCE_MISMATCH'):
            self.recover(Mock())
        self.offline.assert_not_called()
        with self.db.connect() as db:
            db.execute("UPDATE studio_sessions SET stopped=? WHERE session='resumed'",(self.now,))
        with record_attempt(self.db,self.slot,'original',self.cause,self.stop):
            with self.assertRaisesRegex(TwitchError,'ALREADY_HANDLED'):
                with record_attempt(self.db,self.slot,'original',self.cause,self.stop):
                    self.fail()

    def test_failed_restart_in_scheduler_persists_typed_trigger_and_matches_invocation(self):
        with self.db.connect() as db:
            db.execute('DELETE FROM twitch_slot_restarts')
            db.execute('DELETE FROM twitch_schedule_runs')
        def studio(args, *, scheduled):
            with self.db.connect() as db:
                if '--restart-twitch-session' in args:
                    db.execute("INSERT INTO twitch_slot_restarts VALUES(?,?,'resumed')",(scheduled.start,self.now))
                else:
                    db.execute("UPDATE twitch_schedule_runs SET session='original' WHERE scheduled_start=?",(scheduled.start,))
            raise SystemExit(self.cause)
        with patch.dict('os.environ',{'INVOCATION_ID':'a'*32}):
            with self.assertRaisesRegex(SystemExit,self.cause):
                command.launch(self.slot,self.db,studio,clock=lambda:self.now,stopping=self.stop)
        with patch('ravora.twitch_fresh.subprocess.run') as journal:
            self.assertEqual(systemd_restart_failure(self.db,self.slot,self.env),self.cause)
            self.assertIsNone(systemd_restart_failure(self.db,self.slot,{**self.env,'MONITOR_INVOCATION_ID':'b'*32}))
            journal.assert_not_called()

    def test_legacy_scheduler_requires_restart_transition_and_final_failure_from_same_process(self):
        with self.db.connect() as db:
            db.execute('UPDATE schema_migrations SET applied_at=? WHERE version=29',(self.now,))
        with patch('ravora.twitch_fresh.subprocess.run') as journal:
            journal.return_value.returncode=0
            for lines,expected in ((self.cause,None),('TWITCH_SLOT_TRANSPORT_RESTART\nPUBLISH_ACCESS_DENIED',None),
                                   ('TWITCH_SLOT_TRANSPORT_RESTART\n'+self.cause,self.cause)):
                journal.return_value.stdout=lines
                self.assertEqual(systemd_restart_failure(self.db,self.slot,self.env),expected)
            self.assertIn('_SYSTEMD_INVOCATION_ID='+'a'*32,journal.call_args.args[0])
            journal.reset_mock()
            self.assertIsNone(systemd_restart_failure(self.db,self.slot,{}))
            journal.assert_not_called()

    def test_fresh_studio_rechecks_under_lock_and_sends_new_encoded_session(self):
        import io
        import os
        import av
        from contextlib import contextmanager, redirect_stdout
        from types import SimpleNamespace
        from ravora import youtube_live
        from ravora.live_dell_mic import DellCapture
        from ravora.live_transport import rtmps_output
        from ravora.youtube_auth import publisher_lock, YouTubeError

        (self.root/'config.toml').write_text('[program_avatar]\nrenderer="ray-v4"\n[twitch_live]\nscheduled_audience_idle_seconds=120\n'
                                           '[developer_voice]\ninput_source="dell"\ndell_device="Device,0"\n')
        mic = self.enterContext(patch('ravora.live_dell_mic.DellCapture', wraps=DellCapture))
        probe = self.enterContext(patch('ravora.live_dell_mic.capture_command', side_effect=AssertionError))
        target=self.root/'receiver.flv'
        frame=av.VideoFrame(160,96,'yuv420p')
        scene=SimpleNamespace(render=lambda _:frame,avatar=None,clip=None)
        @contextmanager
        def mux_local(_url, streams):
            with rtmps_output(str(target),streams) as output:
                yield output
        healthy={'offline':True,'matches_slot':True,'user_id':'41','client_id':'test'}
        def check(*args, **kwargs):
            self.assertFalse(kwargs['update'])
            with self.assertRaisesRegex(YouTubeError,'BUSY'), publisher_lock(self.root/'state/youtube',busy_code='BUSY'):
                self.fail()
            return healthy
        args=['--mode','cloud','--publish-twitch','--host-language','en','--scene-dir',str(self.root),
              '--seconds','1','--port','0']
        env={'RAVORA_API_ENABLED':'true','RAVORA_CHARACTER_INITIATIVE_ENABLED':'false',
             'GEMINI_API_KEY':'a','JEV_API_KEY':'b','GOOGLE_TTS_API_KEY':'c',
             'TWITCH_STREAM_KEY':'dummy-publish-key-for-test','GEMINI_MODEL':'gemini-3.5-flash-lite'}
        self.enterContext(patch.dict(os.environ,env,clear=True))
        self.enterContext(patch.object(youtube_live,'ROOT',self.root))
        self.enterContext(patch.object(youtube_live.signal,'signal'))
        # This transport fixture supplies a static frame and a local receiver.
        gpu = self.enterContext(patch('ravora.slot_gpu.validate_launch'))
        self.enterContext(patch('ravora.twitch_voice.warm_twitch_voices'))
        self.enterContext(patch('ravora.live_media.Scene',return_value=scene))
        self.enterContext(patch('ravora.live_media.SIZE',(160,96)))
        self.enterContext(patch('ravora.live_transport.rtmps_output',mux_local))
        self.enterContext(patch('ravora.twitch_ack.TwitchPeer._resolve'))
        self.enterContext(patch('ravora.twitch_audience.TwitchAudience'))
        self.enterContext(patch('ravora.input_pipeline.InputPipeline.start'))
        self.enterContext(redirect_stdout(io.StringIO()))
        with patch('ravora.twitch_schedule_api.prepare_channel',side_effect=[healthy,TwitchError('TWITCH_CHANNEL_ALREADY_LIVE')]):
            with self.assertRaisesRegex(SystemExit,'TWITCH_CHANNEL_ALREADY_LIVE'):
                youtube_live.main(args,scheduled=self.slot,operator_stop=self.stop,fresh_source=('original',self.cause))
        self.assertFalse(target.exists())
        with patch('ravora.twitch_schedule_api.prepare_channel',side_effect=check) as preflight:
            youtube_live.main(args,scheduled=self.slot,operator_stop=self.stop,fresh_source=('original',self.cause))
        gpu.assert_not_called()
        self.assertEqual(preflight.call_count,2)
        self.assertEqual(mic.call_args.args[0], 'Device,0')
        probe.assert_not_called()
        with self.db.connect() as db:
            session,result,policy=db.execute("""SELECT a.session,a.result,p.policy FROM twitch_slot_fresh_runs a
                JOIN studio_speech_policies p USING(session)""").fetchone()
            self.assertEqual((result,policy),('closed',SpeechPriority(board=True).version))
            self.assertNotIn(session,('original','resumed'))
        with av.open(str(target)) as received:
            self.assertEqual(received.streams.audio[0].codec_context.name,'aac')
            self.assertEqual(received.streams.video[0].codec_context.name,'h264')
            self.assertTrue(next(received.decode(video=0)).key_frame)
        with av.open(str(target)) as received:
            self.assertGreater(next(received.decode(audio=0)).samples,0)

        # Missed the 19:00 slot while the host was off. Start well outside the four-minute
        # launch grace. With --until-stopped the slot deadline alone ends the local sender.
        from ravora.twitch_boot import Boot, BOOT_REASON
        self.slot = slot_at(datetime(2026,11,26,19,tzinfo=JST).timestamp())
        self.now = self.slot.end - 1
        boot = Boot('new-boot',self.now-15)
        target = self.root/'boot-receiver.flv'
        args[args.index('--seconds'):args.index('--seconds')+2] = ['--until-stopped']
        with (patch('ravora.twitch_boot.scheduled_timer_enabled',return_value=True),
              patch('ravora.twitch_schedule_api.prepare_channel',return_value=healthy) as check):
            youtube_live.main(args,scheduled=self.slot,operator_stop=self.stop,fresh_source=(boot,BOOT_REASON))
        gpu.assert_called_once()
        self.assertEqual([call.kwargs['update'] for call in check.call_args_list], [True, False])
        with self.db.connect() as db:
            row=db.execute('SELECT b.boot_id,a.result,a.trigger_reason,a.session FROM twitch_boot_attempts b '
                           'JOIN twitch_slot_fresh_runs a USING(attempt)').fetchone()
        self.assertEqual(row[:3],(boot.id,'closed',BOOT_REASON))
        histories = (self.root/'.runtime').glob('twitch-live-*/transport.jsonl')
        finals = [json.loads(path.read_text().splitlines()[-1]) for path in histories]
        self.assertCountEqual([(r['studio_session'], r['event']) for r in finals],
                              [(session, 'final'), (row[3], 'final')])
        with av.open(str(target)) as received:
            self.assertEqual(received.streams.video[0].codec_context.name,'h264')
            self.assertTrue(next(received.decode(video=0)).key_frame)
        with av.open(str(target)) as received:
            self.assertEqual(received.streams.audio[0].codec_context.name,'aac')
            self.assertGreater(next(received.decode(audio=0)).samples,0)
        self.assertFalse(self.stop.is_set())

    def test_manual_resume_failure_uses_same_worker_and_keeps_operator_stop(self):
        from ravora import youtube_live
        args=['--mode','cloud','--publish-twitch','--restart-twitch-session','original','--until-stopped']
        (self.root/'config.toml').write_text('[twitch_live]\nja_generation="mixed"\n')
        with (patch.object(youtube_live,'ROOT',self.root),
              patch.object(youtube_live,'execute',side_effect=SystemExit(self.cause)),
              patch('ravora.twitch_fresh.recover') as worker):
            youtube_live.main(args,operator_stop=self.stop)
            self.assertEqual(worker.call_args.args[2:6],(self.slot,'original',self.cause,self.stop))
            self.stop.set()
            with self.assertRaisesRegex(SystemExit,self.cause):
                youtube_live.main(args,operator_stop=self.stop)
            self.assertEqual(worker.call_count,1)

    def test_current_slot_failure_entry_and_independent_budget_costs(self):
        from ravora.studio_report import scheduled_audience_costs
        from ravora import youtube_live
        with self.db.connect() as db:
            db.execute('INSERT INTO twitch_fresh_triggers VALUES(?,?,?,?)',
                       (self.slot.start,'a'*32,self.cause,self.now))
        with (patch.dict('os.environ',self.env),patch.object(command,'DB',self.db.path),
              patch('signal.signal'),patch('ravora.twitch_fresh.recover') as worker):
            command.main(['recover','--hour','11'])
            args=worker.call_args.args
            self.assertEqual(args[2:5],(self.slot,'original',self.cause))
            self.assertIs(args[-1],youtube_live.start_fresh)
        with record_attempt(self.db,self.slot,'original',self.cause,self.stop) as (idx,_):
            self.insert_session('new','new-id')
            with self.db.connect() as db:
                db.execute("UPDATE twitch_slot_fresh_runs SET session='new' WHERE attempt=?",(idx,))
                db.execute("INSERT INTO studio_audience(session,observed,status,stream_id,viewers) VALUES('new',?,'live','new-id',1)",(self.now,))
        with self.db.connect() as db:
            totals=scheduled_audience_costs(db,self.slot.start,self.slot.end)['slots'][self.slot.arm]
            self.assertEqual((totals['claimed'],totals['with_session'],totals['audience']['positive']['samples']),(1,1,1))
