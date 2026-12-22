from contextlib import contextmanager, nullcontext, redirect_stdout
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import io
import os
import sys
import unittest
from unittest.mock import Mock, patch

try:
    import requests
except ModuleNotFoundError as exc:
    raise unittest.SkipTest("studio extra required") from exc

from ravora.database import Database
from ravora.twitch_chat import TwitchError
from ravora.twitch_schedule import slots_on
from ravora.twitch_schedule_api import METADATA_SCOPE, prepare_channel
from ravora.youtube_auth import read_private, save_private

from ravora import youtube_live, twitch_schedule_cli as twitch_schedule

CHANNEL = 'fixture_channel'


class AuthTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {'RAVORA_TWITCH_CHANNEL':CHANNEL}))
        self.grant = root/'schedule-oauth.json'
        save_private(self.grant, dict(client_id='cli', user_id='42', access_token='old', refresh_token='first'))
        cli = root/'cli'
        cli.write_text('CLIENTID=cli\n')
        cli.chmod(0o600)
        self.enterContext(patch('ravora.twitch_schedule_api.cli_config_path', return_value=cli))
        self.http = Mock()
        self.enterContext(patch('ravora.twitch_schedule_api.requests.Session',return_value=nullcontext(self.http)))
        self.http.post.return_value = self.response(200, dict(access_token='new',refresh_token='second'))
        self.calls = []
        self.rejected = 'streams'
        self.applied = True
        self.http.get.side_effect = self.get

    @staticmethod
    def response(status,data=None):
        return SimpleNamespace(status_code=status,json=lambda:data)

    def get(self,url,**kw):
        endpoint = url.rsplit('/',1)[-1]
        bearer = kw['headers']['Authorization']
        self.calls.append((endpoint,bearer))
        if endpoint == 'validate':
            return self.response(200,dict(user_id='42',client_id='cli',login=CHANNEL,scopes=[METADATA_SCOPE]))
        if endpoint == self.rejected and bearer == 'Bearer old':
            return self.response(401)
        data = {'streams':[], 'games':[dict(id='9',name='Just Chatting')],
                'channels':[dict(broadcaster_id='42',broadcaster_login=CHANNEL,game_id='9',tags=['VTuber'],
                                 broadcaster_language='ja' if self.applied else 'en')]}
        return self.response(200,{'data':data[endpoint]})

    def prepare(self):
        return prepare_channel(self.grant.parent,'ja',update=True,independent_chat=True)

    def test_helix_401_after_successful_validation_retries_rejected_get(self):
        self.assertTrue(self.prepare()['matches_slot'])
        self.assertEqual([v for k,v in self.calls if k=='streams'],['Bearer old','Bearer new'])
        self.http.post.assert_called_once()
        self.assertEqual(read_private(self.grant)['refresh_token'],'second')

    def test_401_on_metadata_write_retries_confirmed_rejection_only(self):
        self.rejected = None
        self.applied = False
        def write(url,**kw):
            if kw['headers']['Authorization']=='Bearer old':
                return self.response(401)
            self.applied=True
            return self.response(204)
        self.http.patch.side_effect=write
        self.assertTrue(self.prepare()['matches_slot'])
        self.assertEqual(self.http.patch.call_count,2)
        self.http.post.assert_called_once()

    def test_401_on_readback_does_not_repeat_metadata_write(self):
        self.applied = False
        self.rejected = None
        def write(url,**kw):
            self.applied=True
            self.rejected='channels'
            return self.response(204)
        self.http.patch.side_effect=write
        self.assertTrue(self.prepare()['matches_slot'])
        self.http.patch.assert_called_once()
        self.http.post.assert_called_once()

    def test_rotation_by_another_caller_and_repeated_401(self):
        def reject(url,**kw):
            if url.endswith('/streams'):
                grant=read_private(self.grant)
                grant.update(access_token='other',refresh_token='other-refresh')
                save_private(self.grant,grant)
                return self.response(401)
            return self.get(url,**kw)
        self.http.get.side_effect=reject
        with self.assertRaisesRegex(TwitchError,'TWITCH_HELIX_HTTP_401'):
            self.prepare()
        self.http.post.assert_not_called()

    def test_unconfirmed_metadata_write_is_not_replayed_after_failed_get(self):
        self.rejected=None
        self.applied=False
        def timeout(url,**kw):
            self.http.get.side_effect=requests.Timeout()
            raise requests.Timeout()
        self.http.patch.side_effect=timeout
        with patch('ravora.twitch_schedule_api.time.sleep'), self.assertRaisesRegex(TwitchError,'UNCONFIRMED'):
            self.prepare()
        self.http.patch.assert_called_once()


class PrestartTests(unittest.TestCase):
    def setUp(self):
        root=Path(self.enterContext(TemporaryDirectory()))
        self.db=Database(root/'state/conversation.sqlite3')
        self.slot=slots_on(date(2026,11,30))[-2]
        self.clock=float(self.slot.start)
        self.enterContext(patch.object(youtube_live,'ROOT',root))
        self.enterContext(patch.object(youtube_live.time,'time',side_effect=lambda:self.clock))
        self.delays=[]
        self.stop=Mock()
        self.stop.is_set.return_value=False
        def wait(delay):
            self.delays.append(delay)
            self.clock+=delay
            return False
        self.stop.wait.side_effect=wait

    def launch(self, run):
        def studio(args,*,scheduled):
            return youtube_live.main(args,scheduled=scheduled,operator_stop=self.stop)
        with patch.object(youtube_live,'run',side_effect=run):
            return twitch_schedule.launch(self.slot,self.db,studio,clock=lambda:self.clock)

    def test_single_claim_backoff_passes_start_grace_and_eventually_starts(self):
        def run(args,**kw):
            self.assertEqual(args.prestart_retry,bool(self.delays))
            if len(self.delays) < 5:
                raise requests.Timeout()
            self.clock=self.slot.end
        self.launch(run)
        self.assertEqual(self.delays,[60,120,240,300,300])
        with self.db.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM twitch_schedule_runs').fetchone()[0],1)

    @unittest.skipUnless(__import__("importlib.util").util.find_spec("av"), "studio extra required")
    def test_initial_slot_outputs_media_after_grace_with_original_claim(self):
        import av
        from ravora.live_transport import rtmps_output
        root=self.db.path.parent.parent
        (root/'config.toml').write_text('[twitch_live]\n')
        target=root/'receiver.flv'
        scene=SimpleNamespace(render=lambda _: av.VideoFrame(160,96,'yuv420p'),avatar=None,clip=None)
        @contextmanager
        def local_receiver(_destination,streams):
            with rtmps_output(str(target),streams) as out:
                yield out
        healthy=dict(offline=True,matches_slot=True,user_id='41',client_id='test')
        checks=[]
        def channel(*args,**kw):
            checks.append(kw['update'])
            if len(checks)<=3:
                raise TwitchError('TWITCH_HELIX_HTTP_503')
            return healthy
        env=dict(RAVORA_API_ENABLED='true', RAVORA_CHARACTER_INITIATIVE_ENABLED='false',
                 GEMINI_API_KEY='a',JEV_API_KEY='b',GOOGLE_TTS_API_KEY='c',
                 TWITCH_STREAM_KEY='dummy-publish-key-for-test')
        def studio(args, *, scheduled):
            args[args.index('--seconds')+1]='1'
            args.extend(['--scene-dir', str(root)])
            youtube_live.main(args,scheduled=scheduled,operator_stop=self.stop)
        with (patch.dict(os.environ,env,clear=True), redirect_stdout(io.StringIO()),
              patch.object(youtube_live.signal,'signal'), patch('ravora.live_media.SIZE',(160,96)),
              patch('ravora.live_media.Scene',return_value=scene),
              patch('ravora.twitch_voice.warm_twitch_voices', autospec=True),
              patch('requests.Session.request',side_effect=AssertionError('unexpected HTTP request')),
              patch('ravora.twitch_schedule_api.prepare_channel',side_effect=channel),
              patch('ravora.twitch_ack.TwitchPeer._resolve'), patch('ravora.twitch_audience.TwitchAudience'),
              patch('ravora.input_pipeline.InputPipeline.start'), patch('ravora.live_transport.rtmps_output',local_receiver)):
            twitch_schedule.launch(self.slot,self.db,studio,clock=lambda:self.clock)
        self.assertEqual(self.delays,[60,120,240])
        self.assertEqual(checks,[True,True,True,True,False])
        with self.db.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM twitch_schedule_runs r JOIN studio_sessions s USING(session)').fetchone()[0],1)
        for stream in ('video','audio'):
            with av.open(str(target)) as media:
                self.assertIsNotNone(next(media.decode(**{stream:0})))

    @unittest.skipUnless(__import__('importlib.util').util.find_spec('av'), 'studio extra required')
    def test_news_and_tier_share_one_scheduled_receiver(self):
        from test_twitch_playout import _wav_bytes
        self.slot = next(slot for slot in slots_on(date(2026,12,8)) if slot.arm == 'ja-19')
        self.clock = float(self.slot.start)
        def speak(text, path, **kwargs):
            Path(path).write_bytes(_wav_bytes(.1))
            return dict(duration=.1,source='fixture')
        generated_ranks = []
        def decide(prompt, data, schema, limit, temperature, dispatch, **kwargs):
            dispatch(512,limit)
            if data['action']=='tier_review':
                return dict(fit=True,edits=[],extra='',question='一番好きなのはどれ？'),{}
            rank = next(r for r in data['allowed'] if r != data['reference_rank'])
            generated_ranks.append(rank)
            return dict(rank=rank,before='ここは勢いを買いたい。',after='手間が減るのもいいね。',
                        question='違う見方はある？'),{}
        self.enterContext(patch('ravora.aivis_voice.KanonSpeech.create', side_effect=speak))
        self.enterContext(patch('ravora.providers.GeminiText.inquiry_request',side_effect=decide))
        self.enterContext(patch('ravora.providers.GeminiStreamConnection.prepare_for_turn',return_value=False))
        import av
        import numpy as np
        from ravora.live_transport import rtmps_output
        root=self.db.path.parent.parent
        config = root/'studio.toml'
        config.write_text('[youtube_live]\nbgm_tracks=["bed.mp3"]\n[twitch_live]\nja_program="news_tier"\n'
                          'conversation_series=true\n[world_topics]\nenabled=true\narticle_reading=true\n')
        series = None
        def newsroom(pipe, slot, profiles, *args, **kwargs):
            nonlocal series
            import time
            from ravora.article_reading import Article, EDITIONS, Line, Reading
            from ravora.conversation_series import ConversationSeries
            from ravora.world_topics import Options, WorldTopics
            world = pipe.world_topics = WorldTopics(root/'topics.db',pipe.inbox.store,pipe.inbox.session,
                    self.slot,Options('ja','JP','JP',0,''),clock=lambda:self.clock)
            world.thread = Mock()
            lines = ('新しい路線の運行が始まります。',)
            article = Article(EDITIONS[0],lines,'rail',(),self.slot.end)
            world.articles = (article,)
            series = pipe.series = ConversationSeries(pipe,profiles['ja'],prepared_only=True,article_first=True)
            self.assertTrue(series.stage_reading(Reading(article,(Line('text',1,lines[0]),))))
            deadline = time.monotonic()+4
            while not series.opening_headline():
                self.assertLess(time.monotonic(),deadline,series.error)
                time.sleep(.01)
            return world
        self.enterContext(patch('ravora.world_topics.start_scheduled',side_effect=newsroom))
        bed = np.tile(np.array([10000,-10000],dtype=np.int16),(4800,1))
        self.enterContext(patch('ravora.live_bgm.stereo_blocks',side_effect=lambda _:iter([bed])))
        target=root/'receiver.flv'
        cards = []
        news = []
        def render(stage):
            if stage.current_topic and stage.caption == '新しい路線の運行が始まります。':
                news.append(stage.caption)
                self.clock = self.slot.start + 3001
            if stage.desk_card:
                cards.append(stage.desk_card)
            return av.VideoFrame(160,96,'yuv420p')
        scene=SimpleNamespace(render=render,avatar=None,clip=None)
        @contextmanager
        def local_receiver(_destination,streams):
            with rtmps_output(str(target),streams) as out:
                yield out
        healthy=dict(offline=True,matches_slot=True,user_id='41',client_id='test')
        env=dict(RAVORA_API_ENABLED='true', RAVORA_CHARACTER_INITIATIVE_ENABLED='true',RAVORA_CHARACTER_MAX_INITIATIVES='-1',
                 GEMINI_API_KEY='a',JEV_API_KEY='b',GOOGLE_TTS_API_KEY='c',
                 TWITCH_STREAM_KEY='dummy-publish-key-for-test')
        output = io.StringIO()
        def studio(args, *, scheduled):
            args[args.index('--seconds')+1]='4'
            args.extend(['--scene-dir', str(root), '--config', str(config)])
            youtube_live.main(args,scheduled=scheduled,operator_stop=self.stop)
        # Keep the local receiver test off the host's GPU and voice sockets.
        with (patch.dict(os.environ,env,clear=True), redirect_stdout(output),
              patch('ravora.twitch_voice.warm_twitch_voices') as warm,
              patch.object(youtube_live.signal,'signal'), patch('ravora.live_media.SIZE',(160,96)),
              patch('ravora.live_media.Scene',return_value=scene),
              patch('requests.Session.request',side_effect=AssertionError('unexpected HTTP request')),
              patch('ravora.twitch_schedule_api.prepare_channel',return_value=healthy),
              patch('ravora.twitch_ack.TwitchPeer._resolve'), patch('ravora.twitch_audience.TwitchAudience'),
              patch('ravora.input_pipeline.InputPipeline.start'), patch('ravora.live_transport.rtmps_output',local_receiver)):
            twitch_schedule.launch(self.slot,self.db,studio,clock=lambda:self.clock)
        warm.assert_called_once()
        self.assertTrue(news and series.closed)
        self.assertIn('reason=article_boundary',output.getvalue())
        from ravora.database import Connection
        from ravora.desk_bank import DB_NAME
        self.assertTrue(generated_ranks, output.getvalue()[-600:])
        self.assertEqual(next(c.result for c in cards if c.board and c.result), generated_ranks[0])
        with Connection(root/'state'/DB_NAME, readonly=True) as db:
            heard = db.execute('SELECT title FROM plays WHERE slot=?', (self.slot.start,)).fetchall()
        self.assertEqual(heard, [(next(c.title for c in cards if c.board),)])
        with self.db.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM twitch_schedule_runs r JOIN studio_sessions s USING(session)').fetchone()[0],1)
        for stream in ('video','audio'):
            with av.open(str(target)) as media:
                self.assertIsNotNone(next(media.decode(**{stream:0})))

    def test_uncertain_publish_is_terminal(self):
        def run(args,**kw):
            args.publish_attempted=True
            raise TwitchError('TWITCH_HELIX_HTTP_401')
        with self.assertRaisesRegex(SystemExit,'TWITCH_HELIX_HTTP_401'):
            self.launch(run)
        self.assertEqual(self.delays,[])

    def test_non_retryable_identity_failure(self):
        with self.assertRaisesRegex(SystemExit,'AUTHORIZATION_MISMATCH'):
            self.launch(Mock(side_effect=TwitchError('TWITCH_SCHEDULE_AUTHORIZATION_MISMATCH')))
        self.assertEqual(self.delays,[])

    def test_received_operator_stop_during_backoff(self):
        self.stop.wait.side_effect=None
        self.stop.wait.return_value=True
        run=Mock(side_effect=TwitchError('TWITCH_HELIX_HTTP_503'))
        with self.assertRaisesRegex(SystemExit,'CANCELLED'):
            self.launch(run)
        run.assert_called_once()

    def test_stops_at_slot_boundary(self):
        def run(args,**kw):
            self.clock=self.slot.end-2
            raise TwitchError('TWITCH_HELIX_HTTP_503')
        with self.assertRaisesRegex(SystemExit,'SLOT_EXPIRED'):
            self.launch(run)
        self.assertEqual(self.delays,[2])
