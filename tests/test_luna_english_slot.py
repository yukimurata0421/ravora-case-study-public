"""英語枠の起動、原稿審査、視聴者返信を、外部通信のない配信台帳で検査する。"""
import importlib.util
import unittest
if not importlib.util.find_spec('av') or not importlib.util.find_spec('numpy') or not importlib.util.find_spec('requests'):
    raise unittest.SkipTest('Install the youtube-live extra for this integration test.')

from dataclasses import replace
import json
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_luna_full as chat
import test_luna_news_launch as fixture
from ravora import luna_program
from ravora.article_reading import Article, EDITIONS
from ravora.conversation_series import ConversationSeries
from ravora.news_followup import Check, feature_chapters, shape, S
from ravora.providers import ProviderError
from ravora.settings import SettingsError
from ravora.studio_observations import StudioObservations
from ravora.twitch_schedule import Slot


class English(unittest.TestCase):
    selected = fixture.Launch.selected
    post = chat.Complete.post
    run_turn = chat.Complete.run_turn

    def setUp(self):
        fixture.Launch.setUp(self)
        self.window = Slot(fixture.SLOT-8*3600,'en-11')
        self.clock.return_value = self.window.start+3
        self.config['twitch_live'].update(en_generation='luna_only',allow_luna_english_articles=True)
        self.options.update(public_interactions=True,public_board=True,judge_public_features=True)
        self.policy_file.write_text(json.dumps(self.options))

    def tearDown(self):
        fixture.Launch.tearDown(self)
        with self.db.connect() as db:
            self.assertFalse(db.execute("SELECT 1 FROM provider_calls WHERE provider='gemini' AND attempted=1").fetchone())

    def start(self, *, opening=False):
        policy = self.selected()
        self.shutdown = threading.Event()
        local = luna_program.live_settings(self.settings,policy,google_tts=False)
        self.profiles = fixture.live.slot_profiles(local,self.config,twitch=True,policy=policy)
        with patch.object(luna_program,'WebSocket',chat.Connection):
            self.store,self.pipe = fixture.live.slot_pipeline(self.stack,self.ledger,self.window,
                self.profiles['en'][0],self.root,self.profiles,policy,budgeted=True,launch_stop=self.shutdown)
        self.stack.callback(self.pipe.close)
        self.inbox = self.pipe.inbox
        self.inbox.clock = self.clock
        self.session = self.inbox.session
        self.control = self.pipe.bridge.controller
        self.live = self.control.luna_live
        self.app = SimpleNamespace(reply_profiles=self.profiles,initiative_language='en',
                                   pipeline=self.pipe,_receive_pcm=self.fail)
        self.pipe.series = ConversationSeries(self.pipe,self.profiles['en'],article_first=True)
        self.news = self.pipe.luna_news.transport
        if opening:
            return
        self.bind()

    def bind(self):
        session = StudioObservations(self.inbox,'twitch',True,'twitch','12345678','twitch_helix',
                                     sample_rate=48000,fps=30)
        self.stack.callback(session.close,0,'closed')
        with self.store.connect() as db:
            db.execute("INSERT INTO twitch_schedule_runs VALUES(?,'en-11',?,NULL,'claimed',NULL,?)",
                       (self.window.start,self.window.start-60,self.session))
        self.clock.return_value += 2

    def ask(self, *args, key='story'):
        return self.pipe.series._request(key,*args)

    def article(self, key='story'):
        self.store.start(key,'series-preparation:en','Prepare next feature',usage_session=self.session)

    def test_opt_in_and_separate_slot(self):
        settings = self.selected()
        self.assertTrue(settings.viewer and settings.public_interactions)
        self.assertFalse(settings.tier or settings.public_board or settings.judge_public_features)
        with self.assertRaises(SettingsError):
            fixture.live.slot_pipeline(self.stack,self.ledger,Slot(fixture.SLOT,'ja-19'),self.settings,
                                       self.root,{},settings,budgeted=True)
        self.config['twitch_live'].pop('allow_luna_english_articles')
        with self.assertRaises(SettingsError):
            self.selected()
        self.config['twitch_live'].pop('en_generation')
        self.assertIsNone(self.selected())

    def test_no_tier_or_fallback_and_actual_comment_route(self):
        self.start()
        self.assertEqual(set(self.live.sockets),{'viewer','review','program'})
        self.assertFalse(self.control.memory_worker.remote)
        for settings, text, _ in self.profiles.values():
            self.assertFalse(settings.gemini_key or text.http.enabled)
        reply = 'I like a quiet walk when the rain lets up.'
        self.live.sockets['viewer'].outputs.append(chat.answer(reply))
        turn = self.post('What do you like to do on a rainy morning?')
        self.run_turn(turn)
        self.assertEqual(turn.metrics['luna_reply']['language'],'en')
        self.assertEqual(self.lines,[reply])
        self.assertFalse(self.news.requests)

    def test_opening_uses_only_the_authorized_time_before_studio_binding(self):
        from ravora.llm.public import current_slot
        from ravora.twitch_schedule import PREPARE_SECONDS
        self.clock.return_value = self.window.start-PREPARE_SECONDS-1
        self.start(opening=True)
        self.article()
        self.news.outputs.extend([dict(text='A'),dict(text='B')])
        args = ('article_selection','Select an article.',dict(article='Ice.'),shape(text=S),128,0)
        with self.assertRaisesRegex(ProviderError,'INVALID_LUNA_NEWS_SOURCE'):
            self.ask(*args)
        self.clock.return_value += 2
        self.assertEqual(self.ask(*args),dict(text='A'))
        with self.store.connect() as db:
            self.assertFalse(current_slot(db,self.session,self.window))
        self.clock.return_value = self.window.start+1
        with self.assertRaisesRegex(ProviderError,'INVALID_LUNA_NEWS_SOURCE'):
            self.ask('article_review',*args[1:])
        self.bind()
        self.assertEqual(self.ask('article_review','Check this text.',*args[2:]),dict(text='B'))
        self.assertEqual(len(self.news.requests),2)

    def test_opening_with_a_claim_checks_operator_stop_before_spend(self):
        self.start(opening=True)
        self.article()
        with self.store.connect() as db:
            db.execute("INSERT INTO twitch_schedule_runs VALUES(?,'en-11',?,NULL,'claimed',NULL,NULL)",
                       (self.window.start,self.window.start-1))
        self.news.before = self.shutdown.set
        with self.assertRaisesRegex(ProviderError,'INVALID_LUNA_NEWS_SOURCE'):
            self.ask('article_review','Check this text.',{},shape(text=S),128,0)
        self.assertTrue(self.shutdown.is_set())
        self.assertFalse(self.news.requests)

    def test_recovery_uses_latest_authorized_session_and_honours_stop(self):
        from ravora.llm.public import current_slot
        self.start()
        stamp = self.window.start
        with self.store.connect() as db:
            def active():
                return current_slot(db,self.session,self.window)
            self.assertTrue(active())
            db.execute("UPDATE twitch_schedule_runs SET result='stopped_early',finished_at=?,session=NULL",(stamp,))
            self.assertFalse(active())
            db.execute("INSERT INTO twitch_slot_restarts VALUES(?,?,?)",(stamp, stamp+1,self.session))
            self.assertTrue(active())
            db.execute("""INSERT INTO twitch_slot_fresh_runs(scheduled_start,started_at,trigger_reason,result)
                VALUES(?,?,'test','starting')""",(stamp,stamp+2))
            self.assertFalse(active())
            db.execute("UPDATE twitch_slot_restarts SET session=NULL")
            db.execute("UPDATE twitch_slot_fresh_runs SET session=?",(self.session,))
            self.assertTrue(active())
            db.execute("INSERT INTO twitch_slot_stop_intent VALUES(?,?,'operator')",(stamp,stamp+2))
            self.assertFalse(active())
        self.article()
        with self.assertRaisesRegex(ProviderError,'INVALID_LUNA_NEWS_SOURCE'):
            self.ask('article_selection','Select from the supplied sources only.',{},shape(text=S),128,0)
        self.assertFalse(self.news.requests)

    def test_native_story_and_array_review_are_kept_together(self):
        self.start()
        self.article()
        article = Article(EDITIONS[-1],('A tide can be exceptionally high.',),'tides',(),1900000000,
                          x_poll=1,x_ranks=(1,))
        check = Check('moon/orbit and rotation','moon','orbit and rotation',
                      'https://example.org/observations','The Moon takes the same length of time to rotate and to orbit Earth.')
        checks = [replace(check,publisher=article.edition.publisher),
                  replace(check,publisher='Observatory',url='https://example.org/table')]
        question = 'Why does one face of the Moon always point towards us?'
        aside = 'I would mark one edge of the model before moving it around the lamp.'
        close = 'In a full orbit the Moon also turns once around its own axis.'
        body = [question+' This unverified sentence should disappear.',aside,close]
        decisions = [dict(index=i,heading=h,sources=[int(i>0)],personal=[0] if i==1 else [],
                          cuts=[1] if i==0 else []) for i,h in enumerate(['Puzzle','Model','Answer'])]
        self.news.outputs.extend([dict(question=question,paragraphs=body),dict(items=decisions)])
        result = feature_chapters(article,checks,self.ask)
        self.assertEqual([' '.join(line.text for line in group) for group in result],
                         [question,'This part comes from Observatory. '+aside,close])
        self.assertEqual(len(self.news.requests),2)
        for wire in self.news.requests:
            body = json.loads(wire)
            self.assertIn('conversational English',body['input'][0]['content'])
            self.assertNotIn('女性語',body['input'][0]['content'])
            self.assertEqual(body['text']['format']['schema']['type'],'object')
        with self.store.connect() as db:
            self.assertEqual(db.execute("""SELECT count(*) FROM provider_calls WHERE provider='openai'
                AND json_extract(summary,'$.luna_slot')=? AND state='accepted'""",
                                        (self.window.start,)).fetchone(),(2,))

    def test_cancel_on_session_change_at_send(self):
        self.start()
        self.article()
        def swapped():
            with self.store.connect() as db:
                db.execute("UPDATE twitch_schedule_runs SET arm='ja-19'")
        self.news.before = swapped
        with self.assertRaises(ProviderError):
            self.ask('article_selection','Select from the supplied sources only.',{},shape(text=S),128,0)
        self.assertFalse(self.news.requests)

    def test_unknown_or_japanese_purpose_and_wrong_controller_are_rejected(self):
        self.start()
        self.article()
        with self.assertRaises(ValueError):
            ConversationSeries(self.pipe,self.profiles['ja'])
        for purpose in ('ja_news_write','ja_deep_plan','extract_memory','viewer_reply'):
            with self.subTest(purpose=purpose), self.assertRaises(ProviderError):
                self.ask(purpose,'Unrelated route.',{},shape(text=S),128,0)
        self.assertFalse(self.news.requests)

    def test_same_request_is_held_across_turns(self):
        self.start()
        self.news.outputs.append(dict(items=[1]))
        self.article()
        query = ('feature_evidence_review','Review source numbers.',dict(article='example'),
                 dict(type='array',items=dict(type='integer')),128,0)
        self.assertEqual(self.ask(*query),[1])
        self.article('other')
        with self.assertRaisesRegex(ProviderError,'DUPLICATE_LUNA_DISPATCH'):
            self.ask(*query,key='other')
        self.assertEqual(len(self.news.requests),1)

    def test_revised_script_can_be_checked_once_without_retrying_the_same_text(self):
        self.start()
        self.article()
        self.news.outputs.extend([dict(items=[]),dict(items=[])])
        def veto(stage, text):
            return self.ask(stage, 'Flag only unsupported claims.', dict(proposed=text),
                            dict(type='array',items=shape(index=dict(type='integer'))),128,0)
        original = 'feature_story_source_veto'
        revised = 'feature_story_revision_source_veto'
        self.assertEqual(veto(original,'The moon has an orbit.'),[])
        with self.assertRaisesRegex(ProviderError,'DUPLICATE_LUNA_DISPATCH'):
            veto(revised,'The moon has an orbit.')
        self.assertEqual(veto(revised,'The Moon travels around Earth.'),[])
        with self.assertRaisesRegex(ProviderError,'DUPLICATE_LUNA_DISPATCH'):
            veto(revised,'The Moon orbits Earth.')
        self.assertEqual(len(self.news.requests),2)
