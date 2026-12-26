import importlib.util
import unittest
if not importlib.util.find_spec('av') or not importlib.util.find_spec('numpy') or not importlib.util.find_spec('requests'):
    raise unittest.SkipTest('Install the youtube-live extra for this integration test.')

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import io
import json
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from ravora.article_reading import Article, EDITIONS, Line, Reading
from ravora.comments import Comment
from ravora.conversation import ConversationBridge, MemoryStore
from ravora.conversation_series import ConversationSeries, SeriesOpening
from ravora.input_pipeline import InputPipeline
from ravora.live_program import LiveProgram
from ravora.ray_character import CharacterOpening
from ravora.safety import TurnFence
from ravora.settings import ProviderSettings
from ravora.topic_ending import DECISION_TIMEOUT, QUIET_SECONDS, REPLY_GRACE, TopicEnding
from ravora.twitch_boot import Boot, eligible
from ravora.twitch_fresh import WAIT_CODES, recover
from ravora.twitch_schedule import Slot, reserve_slot_restart, slot_held
from ravora.world_topics import Options, WorldTopics
from support import Reaction, Text
from test_twitch_playout import _wav_bytes

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from ravora import twitch_schedule_cli as scheduler


class EditorialEndingTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = MemoryStore(self.root / 'studio.db')
        settings = replace(ProviderSettings(), comment_source='twitch', memory_enabled=False,
                           character_max_initiatives=-1)
        voice = Mock(local=True, voice='fixture')
        def speak(text, path, **kwargs):
            Path(path).write_bytes(_wav_bytes(.3, rate=16000))
            return {'duration': .3, 'source': 'fixture'}
        voice.create.side_effect = speak
        bridge = ConversationBridge(settings, self.store, self.root, TurnFence(), threading.RLock(),
                                    providers=(Text(), Reaction(), voice))
        self.pipe = InputPipeline(settings, self.store, bridge, [])
        self.pipe.reader = SimpleNamespace(status='reading', code=None)
        self.app = LiveProgram(self.pipe, self.root, prefetch=True, interrupt_initiatives=True)
        self.addCleanup(self.app.close)
        now = time.time()
        self.mono = 100.0
        self.wall = now
        self.slot = Slot(int(now)-120, 'en-09')
        obs = self.app.observe('twitch')
        obs.audience(now, 'live', 'stream', 4)
        self.pipe.audience_size = obs.audience_size
        self.decide = Mock(return_value='end_slot')
        self.ending = TopicEnding(self.slot, self.pipe.inbox, self.decide,
                                  clock=lambda: self.mono, wall=lambda: self.wall)
        self.app.topic_ending = self.ending
        # テスト用DBを片付ける前に、終了挨拶の準備ワーカーを回収する。
        self.addCleanup(self.ending.executor.shutdown, wait=True, cancel_futures=True)
        self.addCleanup(self.ending.close)
        world = WorldTopics(self.root/'topics.db', self.store, self.pipe.inbox.session, self.slot,
                            Options('en','US','US',0,''), get=lambda *_: b'{}')
        self.pipe.world_topics = world
        self.series_clock = 0.
        self.series = self.pipe.series = ConversationSeries(
            self.pipe, (settings,None,voice), clock=lambda: self.series_clock, prepared_only=True)
        self.lines = ('The tide is rising.', 'The water falls again.')
        self.article = Article(EDITIONS[-1], self.lines, 'tides', (), now+3600)
        world.articles = (self.article,)

    def advance(self, seconds):
        self.mono += seconds
        self.wall += seconds

    def step(self):
        self.series_clock += .05
        stage, pcm = self.app.next_frame()
        self.app.encoded(stage)
        return stage, pcm

    def until(self, predicate):
        deadline = time.monotonic()+5
        while time.monotonic() < deadline:
            stage, pcm = self.step()
            if predicate(stage, pcm):
                return
            time.sleep(.006)
        self.fail((self.app.last_error, self.series.error, self.ending.pending, self.app.completed))

    def read(self, *, previous=0):
        reading = Reading(self.article, tuple(Line('text', i, t) for i, t in enumerate(self.lines, 1)))
        self.assertTrue(self.series.stage_reading(reading))
        for line in self.lines:
            self.until(lambda stage, pcm: stage.caption == line and any(pcm))
            self.decide.assert_not_called()
        self.until(lambda *_: self.ending.pending)
        self.assertEqual(self.app.completed, previous+2)
        self.assertEqual(self.ending.future.result(2), 'end_slot')
        self.decide.assert_called_once()
        context = self.decide.call_args.args[1]
        self.assertEqual(context['article_title'], self.article.edition.title)
        self.assertEqual(context['ray_words'], '')
        self.assertNotIn(self.lines[1], str(context))

    def bind(self):
        with self.store.connect() as db:
            db.execute('UPDATE twitch_schedule_runs SET session=? WHERE scheduled_start=?',
                       (self.pipe.inbox.session, self.slot.start))

    def test_aired_topic_then_durable_close_only_this_slot(self):
        def studio(argv, *, scheduled):
            self.assertEqual(self.slot, scheduled)
            self.bind()
            self.read()
            self.advance(REPLY_GRACE-.1)
            self.step()
            self.assertFalse(self.ending.ended)
            self.advance(.2)
            self.step()
            self.until(lambda *_: self.ending.ended)
        self.assertEqual(scheduler.launch(self.slot, self.store, studio, clock=lambda: self.wall), 'stopped_early')
        # Reopen the persistent ledger as a newly launched scheduler would.
        restored = MemoryStore(self.store.path)
        with restored.connect() as db:
            result = db.execute('SELECT result,reason FROM twitch_schedule_runs').fetchone()
            self.assertEqual(result, ('stopped_early','RAY_TOPIC_COMPLETE'))
            row = db.execute("""SELECT e.turn_id,i.status,s.first_written,s.played_at FROM twitch_topic_endings e
                                JOIN comment_inbox i USING(turn_id) JOIN studio_inputs s USING(turn_id)""").fetchone()
            self.assertEqual(row[:2], (self.decide.call_args.args[0], 'played'))
            self.assertTrue(row[2] and row[3])
            self.assertTrue(slot_held(db,self.slot))
            self.assertFalse(eligible(db,self.slot,Boot('next-boot',self.slot.start+123)))
            self.assertFalse(slot_held(db,Slot(self.slot.end,'en-11')))
        studio = Mock(side_effect=AssertionError('unexpected publisher'))
        self.assertEqual(scheduler.launch(self.slot, restored, studio), 'slot_held')
        self.assertEqual(recover(restored,self.root,self.slot,self.pipe.inbox.session,
                                 next(iter(WAIT_CODES)),threading.Event(),studio), 'fresh_slot_ended')
        with self.assertRaisesRegex(ValueError,'RESTART_CANCELLED'):
            reserve_slot_restart(restored,self.slot,self.pipe.inbox.session)

    def put_viewer(self):
        self.pipe.inbox.put(Comment('twitch','stream','human','v','Viewer','Hello Ray!',time.time()))

    def test_permanent_reading_failure_advances_to_audio_of_next_article(self):
        from ravora.providers import ProviderError
        world = self.pipe.world_topics
        second = replace(self.article,edition=replace(self.article.edition,url='https://example.org/second'),
                         sentences=('A different tide is coming.',))
        world.articles = (self.article, second)
        speak = self.series.voice.create.side_effect

        def broken(text, path, **kwargs):
            if text == self.lines[0]:
                raise ProviderError('LOCAL_TTS_FAILED')
            return speak(text,path,**kwargs)

        self.series.voice.create.side_effect = broken
        for article in world.articles:
            self.series.stage_reading(Reading(article,(Line('text',1,article.sentences[0]),)))
        self.until(lambda stage,pcm: stage.caption == second.sentences[0] and any(pcm))
        with self.store.connect() as db:
            rows = db.execute("SELECT outcome,written_samples FROM reading_failures ORDER BY recorded_at").fetchall()
        self.assertEqual(rows,[('retry',0),('skipped',0)])
        self.assertNotIn(self.article.edition.url,self.series.finished_articles)

    def test_rejected_ack_after_final_frame_releases_cursor(self):
        self.series.stage_reading(Reading(self.article,tuple(Line('text',n,t) for n,t in enumerate(self.lines,1))))
        original = self.pipe.bridge.mark_played
        acknowledgements = []
        def reject_first(*args,**kwargs):
            acknowledgements.append(args[0]['turn_id'])
            return False if len(acknowledgements) == 1 else original(*args,**kwargs)
        with patch.object(self.pipe.bridge,'mark_played',side_effect=reject_first):
            self.until(lambda stage,pcm: stage.caption == self.lines[1] and any(pcm))
        self.assertEqual(len(acknowledgements),1)
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT status,reason FROM comment_inbox WHERE turn_id=?',
                                        (acknowledgements[0],)).fetchone(),('failed','PLAYOUT_ACK_REJECTED'))

    def test_written_prefix_is_never_restarted_and_dependent_commentary_is_skipped(self):
        from ravora.article_reading import speech_parts
        from ravora.providers import ProviderError
        long_line = ' '.join(f'At station {i}, waves reached the shore before sunset.' for i in range(8))
        pieces = speech_parts(long_line,'en')
        self.assertGreater(len(pieces),1)
        first = replace(self.article,sentences=(long_line,))
        second = replace(first,edition=replace(first.edition,url='https://example.org/next'),
                         sentences=('Venus rises in the east.',))
        self.pipe.world_topics.articles = (first,second)
        signal = threading.Event()
        speak = self.series.voice.create.side_effect

        def fail_tail(text,path,**kwargs):
            if text == pieces[1]:
                if not signal.wait(3):
                    raise AssertionError('opening did not reach program audio')
                raise ProviderError('LOCAL_TTS_FAILED')
            return speak(text,path,**kwargs)

        self.series.voice.create.side_effect = fail_tail
        self.series.stage_reading(Reading(first,(Line('text',1,long_line),Line('reaction',1,'My take on the waves.'))))
        self.series.stage_reading(Reading(second,(Line('text',1,second.sentences[0]),)))
        try:
            self.until(lambda stage,pcm: stage.speaker == 'Ray' and any(pcm))
        finally:
            signal.set()
        self.until(lambda stage,pcm: stage.caption == second.sentences[0] and any(pcm))
        with self.store.connect() as db:
            rows = db.execute("SELECT outcome,written_samples,turn_id FROM reading_failures").fetchall()
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0][0],'skipped')
        self.assertGreater(rows[0][1],0)
        self.assertTrue(rows[0][2])
        self.assertNotIn(first.edition.url,self.series.finished_articles)

    def test_standalone_end_records_own_aired_turn_and_preserves_operator_hold(self):
        from ravora.topic_ending import FiniteBroadcast
        self.ending.slot = FiniteBroadcast(int(self.wall)-2, int(self.wall)+3600, 'en')
        with self.store.connect() as db:
            db.execute("INSERT INTO twitch_slot_stop_intent VALUES(?, ?, 'operator')",(self.slot.start,self.wall))
        self.read()
        self.advance(REPLY_GRACE+.2)
        self.until(lambda *_: self.ending.ended)
        with self.store.connect() as db:
            self.assertTrue(slot_held(db,self.slot))
            self.assertFalse(db.execute('SELECT 1 FROM twitch_schedule_runs').fetchone())
            self.assertAlmostEqual(db.execute("SELECT json_extract(metrics,'$.manual_broadcast_end') FROM conversation_turns WHERE id=?",
                         (self.decide.call_args.args[0],)).fetchone()[0], self.wall, places=4)

    def test_comment_in_grace_reaches_actual_reply(self):
        self.read()
        self.advance(REPLY_GRACE-.1)
        self.put_viewer()
        self.advance(.2)
        self.until(lambda stage, pcm: stage.selected >= 0 and stage.speaker == 'Ray' and any(pcm))
        self.until(lambda *_: self.app.completed == 3)
        self.assertFalse(self.ending.ended)
        self.assertIsNone(self.ending.pending)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT status FROM comment_inbox WHERE source='twitch'").fetchone(), ('played',))
            self.assertFalse(db.execute('SELECT * FROM twitch_topic_endings').fetchall())

    def offer(self):
        self.app.last_spoken = 'I like the second harmony.'
        with patch.object(self.app, 'last_signal', (100,time.time())):
            self.ending.consider(self.app, CharacterOpening('music'), 't', False)

    def play_reviewed_rundown(self, language):
        region = 'JP' if language == 'ja' else 'US'
        self.slot = replace(self.slot, arm='ja-19' if language == 'ja' else 'en-11')
        self.ending.slot = self.pipe.world_topics.slot = self.slot
        self.pipe.world_topics.opts = replace(self.pipe.world_topics.opts, language=language,
                                              google_region=region, x_region=region, article_reading=True)
        self.series.lang = self.app.initiative_language = language
        self.series.settings = replace(self.series.settings, language=language)
        articles = []
        for i in range(1, 11):
            title = f'潮の観測記録 {i}' if language == 'ja' else f'Tide report {i}'
            sentence = f'{i}番の地点で潮位を観測しました。' if language == 'ja' else f'The tide was measured at station {i}.'
            edition = replace(self.article.edition, language=language, subject=title, title=title, url=f'https://example.org/tide/{i}')
            article = replace(self.article, edition=edition, sentences=(sentence,))
            if language == 'ja':
                article = replace(article, trend=title, discovery='google_trends', discovery_region=region,
                                  google_poll=2, google_observed=self.wall, google_ranks=(i,))
            articles.append(article)

        def studio(argv, *, scheduled):
            self.bind()
            self.pipe.world_topics.articles = tuple(articles)
            for item in articles:
                line = Line('text',1,item.sentences[0])
                if language == 'ja':
                    line = Line('discussion',0,item.sentences[0],item.edition.url,item.edition.title,
                                item.edition.title,'a'*64)
                self.assertTrue(self.series.stage_reading(Reading(item,(line,))))
            # Any intentional delay on the series clock would prevent the following article from starting.
            self.series.clock = lambda: 100
            for item in articles:
                self.until(lambda stage, pcm: stage.speaker == 'Ray' and stage.current_topic
                           and stage.current_topic.url == item.edition.url and any(pcm))
                self.decide.assert_not_called()
            self.until(lambda *_: self.ending.pending)
            self.assertEqual(self.app.completed, len(articles))
            self.assertEqual(len(self.pipe.world_topics.completed_topics),10)
            self.assertEqual(self.ending.future.result(timeout=2), 'end_slot')
            self.decide.assert_called_once()
            self.advance(REPLY_GRACE + .2)
            self.until(lambda *_: self.ending.ended)
        self.assertEqual(scheduler.launch(self.slot, self.store, studio, clock=lambda: self.wall), 'stopped_early')

        world = self.pipe.world_topics
        expected = world.completed_topics
        world.completed_topics = world.explained_topics = frozenset()
        world.restore_completed_topics(['another-session'])
        self.assertFalse(world.completed_topics)
        world.restore_completed_topics([self.pipe.inbox.session])
        self.assertEqual(world.completed_topics, expected)

    def test_english_reviewed_rundown_plays_all_ten_then_can_close(self):
        self.play_reviewed_rundown('en')

    def test_japanese_reviewed_rundown_plays_all_ten_then_can_close(self):
        # Scale the lower limit to this test's voiced 300 ms fixture; the boundary test uses real seconds.
        with patch('ravora.article_reading.FEATURE_MIN_SECONDS',.25):
            self.play_reviewed_rundown('ja')

    def news_desk(self):
        from ravora.japanese_news_desk import Desk
        world = self.pipe.world_topics
        self.slot = self.ending.slot = world.slot = replace(self.slot, arm='ja-19')
        world.opts = Options('ja','JP','JP',0,'',article_reading=True)
        world.state = 'ready'
        world.japanese_news_desk = Desk()
        self.series.lang = self.app.initiative_language = 'ja'
        self.series.settings = replace(self.series.settings,language='ja')
        edition = replace(self.article.edition,language='ja',subject='試験運行',title='バスの試験運行',
                          url='https://news.yahoo.co.jp/articles/'+'a'*40,
                          references=('https://news.yahoo.co.jp/pickup/1234567',))
        self.article = replace(self.article,edition=edition,origin='publisher_event',
                               discovery='yahoo_jp_news', discovery_region='JP')
        world.articles = (self.article,)
        world.finished_briefs.update(str(i) for i in range(9))
        return world

    def test_greeting_plays_once_even_when_only_the_article_waits_for_viewers(self):
        from ravora import youtube_live

        world = self.news_desk()
        world.finished_briefs.clear()
        self.app.news_show = True
        self.pipe.audience_size = lambda: None
        args = SimpleNamespace(restart_twitch_session=None, fresh_source=None)
        self.app.news_greeting = youtube_live.news_greeting_for_launch(args, self.slot, None, self.series)
        self.app.transport = Mock()
        self.app.transport.status.return_value = {'state':'waiting_keyframe'}
        line = Line('discussion', 0, '地元紙によると、週末にバスが試験運行されます。', self.article.edition.url,
                    '試験運行', 'ja-news/report/0', 'a'*64)
        view = replace(line, text='買い物の帰りに乗れる時間が大事だと思うよ。', check='ja-news/view/1')
        self.assertTrue(self.series.stage_reading(Reading(self.article, (line, view), brief=True)))
        self.series.news_writer_opened()
        for _ in range(6):
            stage, pcm = self.step()
            self.assertFalse(stage.bookend or any(pcm))
        self.assertIsNotNone(self.app.news_greeting)
        self.app.transport.status.return_value = {'state':'writing'}
        self.until(lambda stage, pcm: stage.bookend == 'opening' and any(pcm))
        self.pipe.audience_size = lambda: 0
        self.assertIsNone(self.app.news_greeting)
        self.until(lambda *_: self.app.completed == 1)
        self.assertEqual(self.app.bookend_chunks, 1)
        self.assertFalse(world.finished_briefs or world.completed_topics or self.ending.news_review)
        self.assertEqual(self.series.read_index, 0)
        for _ in range(5):
            stage, pcm = self.step()
            self.assertFalse(stage.bookend or any(pcm))
        self.pipe.audience_size = lambda: 1
        self.until(lambda stage, pcm: not stage.bookend and stage.caption == line.text and any(pcm))
        self.until(lambda *_: self.app.completed == 3)
        self.assertEqual(world.finished_briefs, {self.article.topic_key})
        self.decide.assert_not_called()
        with self.store.connect() as db:
            played = db.execute("""SELECT text FROM utterances WHERE playback_ack_at IS NOT NULL
                                   ORDER BY playback_ack_at""").fetchall()
        self.assertEqual(played, [(youtube_live.JA_NEWS_GREETING,), (line.text,), (view.text,)])
        from ravora.studio_report import news_playout
        self.app.observations.close(self.app.frame, 'reading')
        self.app.observations = None
        with self.store.connect() as db:
            stats = news_playout(db, self.pipe.inbox.session)
        self.assertIsNotNone(stats['opening'])
        self.assertEqual(stats['first_speech'], stats['opening'])
        self.assertEqual([a['turns'] for a in stats['articles']], [2])

    def test_fixed_deadline_plays_one_closing_without_audience_or_early_stop(self):
        self.news_desk()
        self.app.news_show = True
        self.pipe.audience_size = lambda: 0
        self.ending.schedule_close(self.series, self.mono + 110)
        timer = self.ending.timed
        self.until(lambda *_: timer.beat)
        self.assertFalse(timer.started)
        self.advance(91)
        self.until(lambda stage, pcm: stage.bookend == 'closing' and any(pcm))
        self.until(lambda *_: timer.played)
        self.assertTrue(timer.started)
        self.assertFalse(timer.offer())
        self.assertFalse(self.ending.ended)
        self.assertEqual(self.app.completed, 1)
        self.assertFalse(self.pipe.world_topics.completed_topics)
        self.decide.assert_not_called()
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT text FROM utterances WHERE playback_ack_at IS NOT NULL').fetchall(),
                             [(timer.lines[0],)])
            self.assertFalse(db.execute('SELECT * FROM twitch_topic_endings').fetchall())

    def test_slot_tail_reserves_questions_audio_and_signoff(self):
        from ravora.conversation_series import news_reading_seconds
        self.ending.schedule_close(self.series, self.mono + 60)
        self.assertIsNone(self.ending.timed)
        self.news_desk()
        self.ending.schedule_close(self.series, self.mono + 60)
        lines = (Line('discussion', 0, '今夜は決勝だよ。', check='ja-news/report/1'),
                 Line('discussion', 0, 'どっちを応援する？', check='ja-news/question/2'))
        reading = Reading(self.article, lines)
        duration = news_reading_seconds(reading, {l.text:('',{'duration':9}) for l in lines}, 8)
        self.assertAlmostEqual(duration, 34.2)
        self.assertTrue(self.ending.timed.fits(duration))
        self.advance(29)
        self.assertFalse(self.ending.timed.fits(duration))
        self.assertTrue(self.ending.timed.fits(10))

    def test_japanese_reply_holds_news_but_not_a_second_viewer_comment(self):
        from ravora.on_air_thread import OnAirThread
        from ravora.live_media import FPS
        world = self.news_desk()
        world.finished_briefs.clear()
        self.app.news_show = True
        thread = self.app.on_air_thread = self.pipe.inbox.on_air_thread = OnAirThread()
        line = Line('discussion', 0, '地元紙によると、週末にバスが試験運行されるよ。', self.article.edition.url,
                    '試験運行', 'ja-news/report/0', 'a'*64)
        view = replace(line, text='買い物の帰りに乗れる時間が大事だと思うよ。', check='ja-news/view/1')
        self.assertTrue(self.series.stage_reading(Reading(self.article, (line, view), brief=True)))
        self.series.news_writer_opened()
        self.put_viewer()
        self.until(lambda *_: self.app.completed == 1)
        self.assertAlmostEqual(thread.news_pause.until - self.app.frame/FPS, 4, delta=.1)
        self.pipe.inbox.put(Comment('twitch', 'stream', 'again', 'v', 'Viewer', 'One more', time.time()))
        self.until(lambda *_: self.app.completed == 2)
        self.assertAlmostEqual(thread.news_pause.until - self.app.frame/FPS, 12, delta=.1)
        for _ in range(20):
            self.app.next_check = 0
            self.assertFalse(any(self.step()[1]))
        self.assertEqual(self.series.read_index, 0)
        self.app.frame = int(thread.news_pause.until*FPS)+1
        self.until(lambda stage, pcm: stage.caption == line.text and any(pcm))

    def test_japanese_question_waits_only_after_it_plays(self):
        from ravora.on_air_thread import OnAirThread
        from ravora.live_media import FPS
        self.news_desk().finished_briefs.clear()
        self.app.news_show = True
        thread = self.app.on_air_thread = self.pipe.inbox.on_air_thread = OnAirThread()
        lines = tuple(Line('discussion', 0, text, self.article.edition.url, '試験運行', 'ja-news/'+kind, 'a'*64)
                      for kind, text in (
                          ('report/0', '地元紙によると、週末にバスが試験運行されるよ。'),
                          ('view/1', '買い物の帰りに乗れる時間が大事だと思うよ。'),
                          ('question/2', '乗るなら窓側と通路側のどっちがいい？'),
                          ('view/answer-3', '私は景色が見える窓側がいいな。')))
        self.assertTrue(self.series.stage_reading(Reading(self.article, lines, brief=True)))
        self.series.news_writer_opened()
        self.until(lambda stage, pcm: stage.caption == lines[2].text and any(pcm))
        self.assertEqual(thread.news_pause.until, 0)
        self.until(lambda *_: self.app.completed == 3)
        self.assertAlmostEqual(thread.news_pause.until - self.app.frame/FPS, 15, delta=.1)
        self.series_clock += 16
        self.app.frame = int((thread.news_pause.until-1)*FPS)
        for _ in range(10):
            self.app.next_check = 0
            self.assertFalse(any(self.step()[1]))
        self.app.frame = int(thread.news_pause.until*FPS)+1
        self.until(lambda stage, pcm: stage.caption == lines[3].text and any(pcm))

    def test_japanese_last_brief_plays_then_fresh_empty_check_allows_durable_choice(self):
        world = self.news_desk()
        def studio(argv, *, scheduled):
            self.bind()
            lines = tuple(Line('discussion',0,text,self.article.edition.url,'試験運行',
                               'ja-news/'+kind, 'a'*64) for text,kind in (
                ('地元紙によると、週末にバスが試験運行されます。','report/0'),
                ('買い物の帰りに乗れる時間が大事だと思うよ。','view/1')))
            self.assertTrue(self.series.stage_reading(Reading(self.article,lines,brief=True)))
            self.until(lambda *_: self.ending.news_review)
            self.assertEqual(self.app.completed,2)
            self.assertEqual(len(world.finished_briefs),10)
            self.assertFalse(world.completed_topics)
            self.assertTrue(world.needs_topics())
            self.assertEqual(world.news_reports[self.article.topic_key][1],(lines[0].text,))
            self.series.prepared_only = False
            self.advance(QUIET_SECONDS+1)
            self.step()
            self.decide.assert_not_called()
            world.news_checked_at = self.wall
            self.advance(1)
            self.step()
            self.assertEqual(self.ending.future.result(timeout=2),'end_slot')
            self.assertTrue(self.decide.call_args.args[1]['news_exhausted'])
            self.assertFalse(self.ending.ended)
            self.until(lambda stage,pcm: stage.bookend == 'closing' and any(pcm))
            self.until(lambda *_: self.ending.signoff_at is not None)
            self.assertEqual(self.app.bookend_chunks, 3)
            self.assertIn('バス', self.ending.signoff.lines[0])
            self.assertFalse(self.ending.ended)
            self.advance(REPLY_GRACE+.2)
            self.until(lambda *_: self.ending.ended)
        self.assertEqual(scheduler.launch(self.slot,self.store,studio,clock=lambda:self.wall),'stopped_early')
        with self.store.connect() as db:
            self.assertTrue(slot_held(db,self.slot))
        world.news_reports.clear()
        world.feature_units.clear()
        world.finished_briefs.clear()
        world.restore_completed_topics([self.pipe.inbox.session])
        self.assertIn(self.article.topic_key,world.news_reports)
        self.assertIn(self.article.topic_key,world.finished_briefs)

    def test_news_close_needs_completed_brief_and_healthy_empty_queue_and_respects_chat(self):
        world = self.news_desk()
        self.series.prepared_only = False
        world.articles = ()
        self.app.last_spoken = '帰りに乗れると便利だね。'
        beat = SeriesOpening('learning',article_url=self.article.edition.url,
                             article_citation=dict(brief_end=True,topic_key=self.article.topic_key))
        with patch.object(self.app,'last_signal',(100,time.time())):
            self.ending.consider(self.app,beat,'test',True)
            self.assertIsNone(self.ending.news_review)
            world.finished_briefs.add(self.article.topic_key)
            self.ending.consider(self.app,beat,'test',True)
        self.advance(QUIET_SECONDS+1)
        world.news_checked_at = self.wall
        world.japanese_news_desk.pending.append('pickup')
        self.ending.observe(self.app)
        world.japanese_news_desk.pending.clear()
        world.japanese_news_desk.deep.append(replace(self.article,edition=replace(
            self.article.edition,subject='次の深掘り',url='https://news.yahoo.co.jp/articles/'+'c'*40)))
        self.advance(1)
        self.ending.observe(self.app)
        self.decide.assert_not_called()
        world.japanese_news_desk.deep.clear()
        self.series.article_backoff = 30
        self.advance(1)
        self.ending.observe(self.app)
        self.series.article_backoff = 0
        self.decide.assert_not_called()
        self.advance(1)
        self.ending.observe(self.app)
        self.assertIsNotNone(self.ending.pending)
        self.put_viewer()
        self.advance(REPLY_GRACE+1)
        self.ending.observe(self.app)
        self.assertFalse(self.ending.ended)
        self.assertIsNone(self.ending.pending)
        self.assertIsNone(self.ending.news_review)

    def test_news_arriving_during_grace_cancels_ray_choice(self):
        world = self.news_desk()
        world.finished_briefs.add(self.article.topic_key)
        self.series.prepared_only = False
        self.app.last_spoken = '帰りに乗れると便利だね。'
        beat = SeriesOpening('learning',article_url=self.article.edition.url,
                             article_citation=dict(brief_end=True,topic_key=self.article.topic_key))
        with patch.object(self.app,'last_signal',(100,time.time())):
            self.ending.consider(self.app,beat,'test',True)
        self.advance(QUIET_SECONDS+1)
        world.news_checked_at = self.wall
        self.ending.observe(self.app)
        self.assertEqual(self.ending.future.result(timeout=2),'end_slot')
        world.articles = (replace(self.article,edition=replace(self.article.edition,
                          subject='新しい話題',url='https://news.yahoo.co.jp/articles/'+'b'*40)),)
        self.advance(REPLY_GRACE+1)
        with patch.object(self.ending,'commit') as commit:
            self.ending.observe(self.app)
            commit.assert_not_called()
        self.assertIsNone(self.ending.pending)
        self.assertIsNone(self.ending.news_review)

    def test_empty_news_inventory_at_nine_does_not_end_slot(self):
        world = self.pipe.world_topics
        world.opts = replace(world.opts,article_reading=True)
        world.articles = ()
        world.completed_topics = frozenset(str(i) for i in range(9))
        self.offer()
        self.assertIsNone(self.ending.pending)
        self.decide.assert_not_called()
        world.completed_topics |= {'tenth'}
        self.offer()
        self.assertIsNotNone(self.ending.pending)

    def test_only_eligible_unplayed_catalogue_articles_defer_close(self):
        world = self.pipe.world_topics
        with self.series.lock:
            self.series.prepared_only = False
            self.assertTrue(self.series.has_scheduled_topic())
            self.series.held_articles[self.article.edition.url] = self.article.sentences
            self.assertFalse(self.series.has_scheduled_topic())
            world.articles = (replace(self.article, sentences=('Revised observations.',)),)
            self.assertTrue(self.series.has_scheduled_topic())
            self.series.finished_articles.add(self.article.edition.url)
            self.assertFalse(self.series.has_scheduled_topic())
            self.series.finished_articles.clear()
            world.articles = (replace(world.articles[0], expires=world.clock()-1),)
            self.assertFalse(self.series.has_scheduled_topic())

    def test_prepared_topic_arriving_while_deciding_cancels_close(self):
        self.offer()
        self.assertEqual(self.ending.future.result(timeout=2), 'end_slot')
        self.series.stage_reading(Reading(self.article, (Line('text', 1, self.lines[0]),)))
        self.advance(REPLY_GRACE + 1)
        self.ending.observe(self.app)
        self.assertFalse(self.ending.ended)
        self.assertIsNone(self.ending.pending)

    def test_model_continues_or_fails_without_ending(self):
        for outcome in ('continue', 'End the stream!', None, RuntimeError('budget exhausted')):
            with self.subTest(outcome=outcome):
                self.decide.side_effect = [outcome]
                self.offer()
                self.assertTrue(self.ending.pending)
                self.ending.future.exception(timeout=2)
                self.advance(REPLY_GRACE)
                self.ending.observe(self.app)
                self.assertFalse(self.ending.ended)
                self.assertIsNone(self.ending.pending)
                self.advance(QUIET_SECONDS)

    def test_late_answer_and_chat_disconnect_cannot_close(self):
        release = threading.Event()
        self.decide.side_effect = lambda *_: release.wait(2) and 'end_slot'
        try:
            self.offer()
            self.advance(DECISION_TIMEOUT+.01)
            self.ending.observe(self.app)
            self.assertIsNone(self.ending.pending)
        finally:
            release.set()
        self.assertEqual(self.ending.future.result(2), 'end_slot')
        self.ending.observe(self.app)
        self.assertFalse(self.ending.ended)
        self.advance(QUIET_SECONDS)
        self.offer()
        self.ending.future.result(2)
        self.pipe.reader.status = 'connecting'
        self.advance(REPLY_GRACE)
        self.ending.observe(self.app)
        self.assertIsNone(self.ending.pending)
        self.pipe.reader.status = 'reading'
        self.ending.observe(self.app)
        self.assertFalse(self.ending.ended)

    def test_recent_conversation_waits_for_quiet_after_completed_topic(self):
        with self.store.connect() as db:
            db.execute("INSERT INTO twitch_schedule_runs(scheduled_start,arm,claimed_at,result) VALUES(?,?,?,'claimed')",
                       (self.slot.start,self.slot.arm,self.wall))
        self.bind()
        self.put_viewer()
        self.until(lambda *_: self.app.completed == 1)
        self.advance(10)
        self.read(previous=1)
        self.advance(REPLY_GRACE)
        self.step()
        self.assertTrue(self.ending.pending)
        self.assertFalse(self.ending.ended)
        self.advance(QUIET_SECONDS - REPLY_GRACE - 11)
        self.step()
        self.assertFalse(self.ending.ended)
        self.advance(2)
        self.step()
        self.until(lambda *_: self.ending.ended)

    def test_budgeted_decision_uses_enum_and_accounts_once(self):
        turn = 'editorial'
        self.store.start(turn,'ray-initiative:test','music',usage_session=self.pipe.inbox.session)
        settings = replace(self.pipe.s, mode='cloud', api_enabled=True, monthly_reply_llm_usd=1,
                           gemini_model='gemini-3.5-flash-lite')
        model_answer = {'candidates':[{'finishReason':'STOP','content':{'parts':[{'text':'"continue"'}]}}],
                        'usageMetadata':{'promptTokenCount':40,'candidatesTokenCount':2}}
        policy = TopicEnding.for_program(self.slot,self.app,settings)
        self.addCleanup(policy.close)
        with patch('ravora.providers.Transport.open',return_value=io.StringIO(json.dumps(model_answer))) as provider:
            self.assertEqual(policy.decide(turn,{'topic_category':'music'}), 'continue')
            payload = provider.call_args.args[-1]
            self.assertEqual(payload['generationConfig']['responseJsonSchema']['enum'], ['continue','end_slot'])
            self.assertEqual(provider.call_count,1)
        with self.store.connect() as db:
            self.assertEqual(db.execute("""SELECT state,p.attempted, json_extract(p.summary,'$.purpose'),
                a.input_tokens, a.output_tokens FROM provider_calls p JOIN api_usage a USING(id)""").fetchone(),
                ('accepted',1,'topic_end_decision',40,2))
    def test_no_decision_while_busy_or_topic_unfinished(self):
        self.enterContext(patch.object(self.app, 'last_signal', (10,time.time())))
        self.app.last_spoken = 'hello'
        for opening in (None, CharacterOpening('music',greeting=True), SeriesOpening('learning',article_url='url'),
                        SeriesOpening('music',sections=('another part',))):
            self.ending.consider(self.app,opening,'t',False)
        self.app.viewer_receipt = 'currently replying'
        self.ending.observe(self.app)
        self.offer()
        self.decide.assert_not_called()
        self.assertFalse(self.ending.ended)

    def test_persisted_comment_blocks_commit_even_without_revision_notice(self):
        with self.store.connect() as db:
            db.execute("INSERT INTO twitch_schedule_runs(scheduled_start,arm,claimed_at,result) VALUES(?,?,?,'claimed')",
                       (self.slot.start,self.slot.arm,self.wall))
        self.bind()
        self.read()
        self.put_viewer()
        self.ending.revision = self.pipe.inbox.display_revision
        self.advance(REPLY_GRACE)
        # A timing row can briefly hold SQLite's write lock. Retry the same
        # decision without consuming the queued comment or changing its revision.
        deadline = time.monotonic()+2
        while self.ending.pending and time.monotonic()<deadline:
            self.ending.observe(self.app)
            if self.ending.pending:
                time.sleep(.006)
        self.assertIsNone(self.ending.pending)
        self.assertFalse(self.ending.ended)

    def test_unknown_broadcast_identity_does_not_authorize_close(self):
        with self.store.connect() as db:
            db.execute("INSERT INTO twitch_schedule_runs(scheduled_start,arm,claimed_at,result) VALUES(?,?,?,'claimed')",
                       (self.slot.start,self.slot.arm,self.wall))
        self.bind()
        self.read()
        with self.store.connect() as db:
            db.execute("UPDATE studio_sessions SET identity_conflict=1 WHERE session=?", (self.pipe.inbox.session,))
        self.advance(REPLY_GRACE)
        self.until(lambda *_: self.ending.pending is None)
        self.assertFalse(self.ending.ended)

    def test_database_contention_yields_on_program_thread(self):
        self.offer()
        self.ending.future.result(2)
        self.advance(REPLY_GRACE)
        with self.store.connect() as writer:
            writer.execute('BEGIN IMMEDIATE')
            start = time.monotonic()
            self.ending.observe(self.app)
            self.assertLess(time.monotonic()-start,.5)
            self.advance(1)
            self.ending.observe(self.app)
        self.assertIsNone(self.ending.pending)
        self.assertFalse(self.ending.ended)


class SlotExitTests(unittest.TestCase):
    def test_scheduled_publisher_closes_writer_on_editorial_end(self):
        import os
        from contextlib import redirect_stdout
        from ravora import youtube_live

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root/'config.toml').write_text('[twitch_live]\nray_can_end_slot=true\n')
        store = MemoryStore(root/'state/conversation.sqlite3')
        slot = Slot(int(time.time())-5, 'en-09')
        channel = dict(matches_slot=True, user_id='4', client_id='fixture')
        scene = SimpleNamespace(avatar=None,clip=None)
        writer = Mock(transport=None, encoded_bytes=0, frames=0)
        writer.video.codec_context.name = 'fixture'
        def write(stage, pcm):
            writer.frames += 1
        writer.write.side_effect = write
        # The separate playout tests produce this decision from an acknowledged topic.
        ending = Mock(ended=False, pending=None)
        def tick(program):
            ending.ended = program.frame >= 3
        ending.observe.side_effect = tick
        env = dict(RAVORA_API_ENABLED='true', RAVORA_CHARACTER_INITIATIVE_ENABLED='true',
                   GEMINI_API_KEY='a', JEV_API_KEY='b', GOOGLE_TTS_API_KEY='c',
                   GEMINI_MODEL='gemini-3.5-flash-lite', TWITCH_STREAM_KEY='fixture-publish-key')
        stop = threading.Event()
        with (patch.object(youtube_live,'ROOT',root), patch.object(youtube_live.signal,'signal'),
              patch.dict(os.environ,env,clear=True), patch('ravora.twitch_schedule.slot_at',return_value=slot),
              patch('ravora.twitch_schedule_api.prepare_channel',return_value=channel),
              patch('ravora.live_media.Scene',return_value=scene),
              patch('ravora.live_media.ProgramWriter',return_value=writer),
              patch('ravora.input_pipeline.InputPipeline.start'), patch('ravora.twitch_audience.TwitchAudience'),
              patch('ravora.twitch_voice.warm_twitch_voices'), patch('ravora.world_topics.start_scheduled'),
              patch('ravora.topic_ending.TopicEnding.for_program',return_value=ending) as configured,
              redirect_stdout(io.StringIO()) as stdout):
            def launch(argv, *, scheduled):
                youtube_live.main(['--mode','cloud','--publish-twitch','--prefetch','--host-language','en',
                                   '--seconds','4','--port','0','--scene-dir',str(root),
                                   '--env',str(root/'.env')], scheduled=scheduled,operator_stop=stop)
            scheduler.launch(slot,store,launch)
        configured.assert_called_once()
        self.assertEqual(writer.write.call_count,3)
        writer.close.assert_called()
        ending.close.assert_called_once()
        self.assertFalse(stop.is_set())
        self.assertIn('TWITCH_SLOT_ENDED_BY_RAY',stdout.getvalue())
        summary, = (root/'.runtime').glob('twitch-live-*/summary.json')
        self.assertEqual(json.loads(summary.read_text())['end_reason'], 'RAY_TOPIC_COMPLETE')
