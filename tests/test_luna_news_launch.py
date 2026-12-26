import importlib.util
import unittest
if not importlib.util.find_spec('av') or not importlib.util.find_spec('numpy') or not importlib.util.find_spec('requests'):
    raise unittest.SkipTest('Install the youtube-live extra for this integration test.')

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
"""日本語19時枠の事前準備・準備量検査・通常起動の境界を隔離して検査する。"""
from contextlib import ExitStack, redirect_stdout
from dataclasses import replace
from importlib import import_module
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from ravora import luna_budget, luna_program
from ravora.article_reading import EditionHeld
from ravora.conversation import MemoryStore
from ravora.japanese_news_desk import paragraphs
from ravora.luna_news import LunaBank
from ravora.news_followup import S, shape
from ravora.providers import GeminiStreamConnection, ProviderError, Transport
from ravora.settings import ProviderSettings, SettingsError
from ravora.twitch_schedule import Slot
from test_japanese_news_bank import SLOT, DRAFT, REVIEW, article, prep
from test_luna_live import Replies
from test_luna_migration import Local

ready = import_module('check_ja_slot_ready')
live = import_module('ravora.youtube_live')


def answer(body):
    schema = body['text']['format']['schema']
    if 'lines' in schema['properties']:
        anchor = schema['properties']['lines']['items']['properties']['anchor']['enum'][0]
        return dict(lines=[dict(row, anchor=anchor, note='') for row in DRAFT['lines']])
    return dict(REVIEW,notes=[])


class Launch(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.state = self.root/'state'
        self.ledger = self.state/'conversation.sqlite3'
        self.db = MemoryStore(self.ledger)
        self.window = Slot(SLOT,'ja-19')
        self.clock = self.enterContext(patch('time.time',return_value=SLOT-900))
        self.config = dict(twitch_live=dict(ja_generation='luna_only',allow_luna_public_articles=True,
                                            ja_program='news_tier'))
        self.policy_file = self.root/'luna.json'
        self.options = dict(tier=True,viewer=True,total_microusd=500_000,hour_microusd=250_000,
                            day_microusd=1_500_000,key_file=str(self.root/'never-open'))
        self.policy_file.write_text(json.dumps(self.options))
        self.settings = ProviderSettings(mode='cloud',api_enabled=True,language='ja-JP',
            voice='ja-JP-Wavenet-B',comment_source='twitch',twitch_recall_mode='session',
            twitch_ja_tts='irodori',twitch_en_tts='kokoro',character_enabled=True,
            character_initiative_enabled=True,monthly_reply_llm_usd=32,max_chunks=8,jev_key='unused')
        self.key = self.enterContext(patch.object(luna_program,'load_key',return_value=None))
        self.stream = self.enterContext(patch('socket.socket.connect',side_effect=AssertionError('UNEXPECTED_NETWORK')))
        self.tls = self.enterContext(patch.object(GeminiStreamConnection,'_new',side_effect=AssertionError('TLS')))
        self.http = self.enterContext(patch.object(Transport,'open',side_effect=AssertionError('HTTP')))
        self.stack = self.enterContext(ExitStack())

    def tearDown(self):
        self.stack.close()
        for mock in (self.stream,self.tls,self.http):
            mock.assert_not_called()

    def selected(self):
        return luna_program.selected(self.config,self.window,self.root)

    def newsroom(self,socket):
        with patch.object(luna_program,'WebSocket',return_value=socket):
            return prep.newsroom(self.stack,self.root,self.config,self.state,self.ledger,
                                  self.settings,SLOT,19)

    def inspect(self):
        return ready.prepared_bank(self.state,self.root,self.config,SLOT,19)

    def test_opt_in_only_for_correct_slot_and_exact_permissions(self):
        self.assertIsNone(luna_program.selected({},self.window,self.root))
        self.assertIsNone(luna_program.selected(self.config,Slot(SLOT,'en-11'),self.root))
        self.assertIsNone(luna_program.selected(self.config,None,self.root))
        self.assertTrue(self.selected().viewer)
        for field,value in [('allow_luna_public_articles',1),('allow_luna_public_articles',False),
                            ('ja_program','hybrid'),('ja_generation','invalid')]:
            with patch.dict(self.config['twitch_live'],{field:value}), self.assertRaises(SettingsError):
                self.selected()
        with self.assertRaises(SettingsError):
            luna_program.selected(self.config,Slot(SLOT+60,'ja-19'),self.root)
        self.key.assert_not_called()

    def test_no_silent_fallback_if_luna_missing_or_invalid(self):
        for bad in ({'tier': False},{'viewer':False},{'day_microusd':1_500_001},
                    {'hour_microusd':0},{'total_microusd':0}):
            self.policy_file.write_text(json.dumps(dict(self.options,**bad)))
            with self.assertRaises(SettingsError):
                self.selected()
        self.policy_file.unlink()
        with self.assertRaisesRegex(SettingsError,'LUNA_CONFIG_UNAVAILABLE'):
            self.newsroom(Local())
        self.assertFalse((self.state/'ja-news-bank.sqlite3').exists())

    def test_key_is_required_only_for_selected_provider(self):
        self.assertIn('GEMINI_API_KEY',luna_program.readiness(self.settings,None,google_tts=False))
        policy = self.selected()
        self.assertEqual(luna_program.readiness(self.settings,policy,google_tts=False),[])
        with self.assertRaisesRegex(SettingsError,'JEV_API_KEY'):
            luna_program.live_settings(replace(self.settings,jev_key=''),policy,google_tts=False)
        with self.assertRaisesRegex(SettingsError,'GOOGLE_TTS_API_KEY'):
            luna_program.live_settings(self.settings,policy,google_tts=True)
        self.key.side_effect = ValueError
        with self.assertRaisesRegex(SettingsError,'OPENAI_API_KEY'):
            luna_program.live_settings(replace(self.settings,gemini_key='unused'),policy,google_tts=False)

    def test_scheduled_check_reports_the_selected_api_before_start(self):
        # main() は配信用に権限を絞る。他のサービスの試験には引き継がない。
        self.addCleanup(os.umask, os.umask(0o077))
        cfg = self.root/'config.toml'
        cfg.write_text('[twitch_live]\nja_program="news_tier"\nja_generation="luna_only"\n'
                       'allow_luna_public_articles=true\nconversation_series=true\n')
        args = ['--env',str(self.root/'local.env'),'--check','--mode','cloud','--publish-twitch',
                '--host-language','ja','--prefetch','--seconds','7200','--port','0']
        (self.root/'local.env').touch(mode=0o600)
        self.clock.return_value = SLOT+1
        settings = replace(self.settings,character_max_initiatives=-1)
        with (patch.object(live,'ROOT',self.root),patch.object(live,'load_settings',return_value=settings),
              patch.dict(os.environ,{'TWITCH_CHAT_ENABLED':'true'},clear=True),
              patch('ravora.live_media.ProgramWriter') as writer):
            for denied in (False,True):
                self.key.side_effect = FileNotFoundError if denied else None
                with redirect_stdout(StringIO()) as output:
                    live.main(args,scheduled=self.window)
                report = json.loads(output.getvalue())
                self.assertEqual(report['ja_generation'],'luna_only')
                self.assertEqual(report['luna']['schema']['pending'],[])
                self.assertEqual(report['luna']['budget']['total']['remaining_usd'],.5)
                self.assertEqual(report['missing_conversation_keys'],['OPENAI_API_KEY'] if denied else [])
                self.assertEqual(report['ja_program'],'news_tier')
            writer.assert_not_called()
        self.assertFalse(any(self.state.glob('*luna-news*')))

    def test_same_account_and_no_creation_in_preflight(self):
        with self.assertRaises(FileNotFoundError):
            self.inspect()
        self.assertEqual(list(self.state.glob('*luna-news*')),[])
        other = self.root/'other.sqlite3'
        MemoryStore(other)
        other_state = self.root/'unrelated'
        MemoryStore(other_state/'conversation.sqlite3')
        with self.assertRaisesRegex(SettingsError,'LUNA_LEDGER_MISMATCH'):
            ready.prepared_bank(other_state,self.root,self.config,SLOT,19)
        with self.assertRaisesRegex(SettingsError,'LUNA_LEDGER_MISMATCH'):
            prep.newsroom(self.stack,self.root,self.config,self.state,other,self.settings,SLOT,19)
        self.key.assert_not_called()
        with self.assertRaisesRegex(ValueError,'LUNA_LEDGER_MISMATCH'):
            prep.newsroom(self.stack,self.root,self.config,self.root,other,self.settings,SLOT,19)

    def test_news_preflight_and_air_use_exact_reviewed_pair(self):
        socket = Local()
        socket.answer = answer
        settings,store,model,bank = self.newsroom(socket)
        self.assertTrue(store.luna_only and store.scheduled_budget)
        self.assertIsInstance(bank,LunaBank)
        self.assertTrue(self.ledger.samefile(store.path))
        self.assertFalse(settings.gemini_key or settings.memory_api_enabled)
        page = article()
        writer = prep.news_writer(store,settings,model,SLOT)(page)
        lines = list(paragraphs(page,writer,bank))
        self.assertTrue(lines)
        bank.record(SLOT,'one',SLOT-1000,'ready',page)
        self.assertEqual(len(socket.bodies),2)
        review = socket.bodies[-1]
        data = json.loads(review['input'][1]['content'][0]['text'])
        self.assertEqual(len(data['lines']),2)
        self.assertEqual([line['kind'] for line in data['lines']],['report','view'])
        self.assertTrue(all('index' not in line for line in data['lines']))
        self.assertIn('reason_index',review['text']['format']['schema']['properties'])
        inspection = self.inspect()
        self.assertEqual(bank.path,inspection.path)
        self.assertEqual(lines,list(paragraphs(page,self.fail,inspection)))
        with self.assertRaises(sqlite3.OperationalError):
            inspection.record(SLOT,'x',0,'held',page)
        self.clock.return_value = SLOT+5
        store,pipeline,_ = self.launch()
        self.assertEqual(lines,list(paragraphs(page,self.fail,store.news_bank(self.window))))
        self.assertIs(pipeline.luna_news.store,store)
        with store.connect() as db:
            self.assertEqual(luna_budget.usage(db,SLOT+5)['hour'],72)
            self.assertEqual(db.execute('select provider,state,attempted,count(*) from provider_calls group by 1,2,3').fetchall(),
                             [('openai','accepted',1,2)])
            self.assertFalse(db.execute('PRAGMA foreign_key_check').fetchall())
        self.assertFalse((self.state/'ja-news-bank.sqlite3').exists())
        self.stack.close()
        self.assertTrue(socket.closed and pipeline.luna_news.closed)

    def test_luna_preflight_counts_repeated_trend_intro_once(self):
        from ravora.article_reading import Line
        from ravora.japanese_news_desk import Desk
        from types import SimpleNamespace
        first = article()
        second = replace(first,edition=replace(first.edition,subject='別の題材',
                         url='https://news.yahoo.co.jp/articles/'+'b'*40))
        trend = Line('discussion',1,'Googleトレンドに入りました。',check='ja-news/report/trend')
        report = replace(trend,text='試験運行が始まります。',check='ja-news/report/0')
        known = {prep.duration_key(SLOT,trend.text):12, prep.duration_key(SLOT,report.text):18}
        with (patch.object(Desk,'__init__',return_value=None),
              patch.object(Desk,'edition',return_value=(first,second)),
              patch('ravora.japanese_news_desk.paragraphs',return_value=[(trend,report)])):
            for selected,expected in ((False,1.0),(True,0.8)):
                bank = SimpleNamespace(luna_only=selected)
                minutes,stories,held = ready.spoken_minutes(bank,SLOT,mixed=True,measured=known)
                self.assertEqual((minutes,stories['news'],held),(expected,2,0))

    def launch(self):
        policy = self.selected()
        settings = luna_program.live_settings(self.settings,policy,google_tts=False)
        profiles = live.slot_profiles(settings,self.config,twitch=True,policy=policy)
        with patch.object(luna_program,'WebSocket',Replies):
            store, pipeline = live.slot_pipeline(self.stack,self.ledger,self.window,settings,self.root,
                                                profiles,policy,budgeted=True)
        self.stack.callback(pipeline.close)
        return store,pipeline,profiles

    def test_direct_launch_has_no_enabled_legacy_connections(self):
        store,pipeline,profiles = self.launch()
        controller = pipeline.bridge.controller
        self.assertTrue(store.luna_only)
        self.assertIs(controller.luna_live.store,store)
        self.assertEqual(controller.luna_live.session,pipeline.luna_news.session)
        self.assertFalse(controller.memory_worker.remote)
        for s,text,_ in profiles.values():
            self.assertFalse(s.gemini_key or text.http.enabled)
            text.http.warm()
        with self.assertRaisesRegex(ProviderError,'LUNA_NO_EXTERNAL_FALLBACK'):
            store.dispatch_budgeted_reply(None,0,0,1,32)

    def test_preroll_and_abandonment_close_both_connections(self):
        policy = self.selected()
        settings = luna_program.live_settings(self.settings,policy,google_tts=False)
        with patch.object(luna_program,'WebSocket',Replies), patch('ravora.slot_gpu.configure'), \
                patch('ravora.ray_emotion.attach'),patch('ravora.world_topics.start_scheduled',return_value=None):
            preroll = live.SlotPreparation(self.stack,self.window,self.config,None,settings,
                                           self.state,self.root,Event(),policy=policy)
        controller = preroll.pipeline.bridge.controller
        service = controller.luna_live
        self.assertTrue(preroll.store.luna_only)
        self.assertIs(preroll.luna_policy,policy)
        self.assertFalse(preroll.pipeline.luna_news.closed)
        preroll.resources.close()
        self.assertTrue(preroll.pipeline.luna_news.closed)
        self.assertTrue(service.closed.is_set())
        self.assertFalse(service.worker.is_alive())

    def test_shared_hourly_hold_stops_news_before_transport(self):
        self.db.start('other','series-preparation:ja','')
        key = self.db.prepare_call('other','openai','stream_generate',
                dict(purpose='desk_tier',openai_reserved_microusd=249999),model='gpt-6-luna',mode='cloud')
        self.db.call_state(key,'outcome_unknown',attempted=True)
        socket = Local()
        socket.answer = answer
        s,store,model,bank = self.newsroom(socket)
        with self.assertRaisesRegex(ProviderError,'LOCAL_LUNA_HOUR_LIMIT'):
            list(paragraphs(article(),prep.news_writer(store,s,model,SLOT)(article()),bank))
        self.assertEqual(socket.bodies,[])
        with self.db.connect() as db:
            self.assertEqual(luna_budget.usage(db,SLOT)['total'],249999)
            self.assertEqual(db.execute("SELECT count(*) FROM provider_calls WHERE attempted=1").fetchone(),(1,))
        report = {}
        snapshot = ready.prepared_bank(self.state,self.root,self.config,SLOT,19,report=report)
        self.assertTrue(snapshot.readonly)
        self.assertEqual(report['generation'],'luna')
        self.assertEqual(report['luna_budget']['hour']['remaining_usd'],0.000001)
        self.clock.return_value += 3601
        ready.prepared_bank(self.state,self.root,self.config,SLOT,19,report=report)
        self.assertEqual(report['luna_budget']['hour']['remaining_usd'],0.25)
        self.assertEqual(report['luna_budget']['total']['used_usd'],0.249999)
        self.assertEqual(socket.bodies,[])

    def extra(self,socket):
        settings,store,model,_ = self.newsroom(socket)
        ask = prep.news_writer(store,settings,model,SLOT)(article())
        return ask('ja_radio_edit','短く。',{'topic':'案内'},shape(text=S),128,.1)

    def test_unattempted_extra_can_be_prepared_in_next_window(self):
        self.clock.return_value = SLOT-7200
        self.db.start('tier-earlier','test','')
        key = self.db.prepare_call('tier-earlier','openai','stream_generate',
            dict(purpose='desk_tier',openai_reserved_microusd=249999),model='gpt-6-luna',mode='cloud')
        self.db.call_state(key,'outcome_unknown',attempted=True)
        socket = Local()
        for delay in (7100,5900):
            self.clock.return_value = SLOT-delay
            with self.assertRaisesRegex(ProviderError,'LOCAL_LUNA_HOUR_LIMIT'):
                self.extra(socket)
            self.assertFalse(socket.bodies)
        self.clock.return_value = SLOT-3500
        self.assertEqual(self.extra(socket),{'text':'試験です。'})
        with self.assertRaises(LookupError):
            self.extra(socket)
        self.assertEqual(len(socket.bodies),1)
        with self.db.connect() as db:
            self.assertEqual(db.execute("SELECT state,attempted FROM provider_calls ORDER BY rowid").fetchall(),
                  [('outcome_unknown',1),('cancelled_before_send',0),('cancelled_before_send',0),('accepted',1)])
            self.assertEqual(luna_budget.usage(db,SLOT-3500)['total'],249999+36)

    def test_a_timeout_in_an_extra_never_issues_a_second_call(self):
        socket = Local()
        socket.answer = lambda _: (_ for _ in ()).throw(TimeoutError())
        with self.assertRaises(ProviderError):
            self.extra(socket)
        with self.assertRaises(LookupError):
            self.extra(socket)
        self.assertEqual(len(socket.bodies),1)

    def test_unfinished_article_does_not_block_later_articles_on_next_pass(self):
        from ravora.openai_voice import ResponseError
        socket = Local()
        def broken(_):
            raise ResponseError('OPENAI_INCOMPLETE')
        socket.answer = broken
        settings,store,model,bank = self.newsroom(socket)
        page = article()
        def read(src):
            ask = bank.ask(page,prep.news_writer(store,settings,model,SLOT)(page))
            return ask('ja_news_write','見出し。',dict(source=src),shape(text=S),128,.3)
        with self.assertRaisesRegex(ProviderError,'LUNA_NEWS_HELD'):
            read('記事一')
        with self.db.connect() as db:
            original = luna_budget.usage(db,SLOT)['total']
            self.assertGreater(original,0)
        socket.answer = lambda _:dict(text='別の記事です。')
        with self.assertRaises(EditionHeld):
            read('記事一')
        self.assertEqual(read('記事二'),dict(text='別の記事です。'))
        self.assertEqual(len(socket.bodies),2)
        with self.db.connect() as db:
            self.assertEqual(db.execute('SELECT state,attempted FROM provider_calls ORDER BY rowid').fetchall(),
                             [('outcome_unknown',1),('cancelled_before_send',0),('accepted',1)])
            self.assertEqual(luna_budget.usage(db,SLOT)['total'],original+36)

    def test_announced_times_in_earlier_reports_are_plans_not_new_facts(self):
        from ravora.article_reading import Line
        from ravora.luna_news import announced, delivery
        page = replace(article(),retrieval=(('brief_slot',str(SLOT)),))
        text = '申し込みは2026年12月9日16時に締め切るの。'
        base = Line('discussion',1,text,'source',check='ja-news/report/1',
                    evidence_sha256='evidence',desk_note='16時に締め切る')
        opinion = replace(base,check='ja-news/view/2')
        actual = list(delivery(page,[(base,opinion)]))
        changed = replace(base,text='申し込みは2026年12月9日16時に締め切る予定でした。',desk_note='')
        self.assertEqual(actual,[(changed,opinion)])
        self.assertEqual(list(delivery(page,actual)),actual)
        self.assertEqual(list(delivery(article(),[(base,)])),[(base,)])
        for time in ('17時','１７時３０分','午後6時半','19時'):
            self.assertEqual(announced(f'抽選会はきょう12月9日、{time}から行われるの。',SLOT),
                             f'抽選会はきょう12月9日、{time}から行われる予定でした。')

    def test_future_quoted_ambiguous_and_completed_reports_are_unchanged(self):
        from ravora.luna_news import announced
        for prefix in ('来年12月9日15時','2027年12月9日15時','1月9日15時','12月10日15時',
                       '12月9日午後7時1分','12月9日20時','12月9日18時63分','9日17時',
                       '現地時間12月9日18時','「公演」は12月9日17時'):
            sentence = prefix+'から行われるの。'
            self.assertEqual(announced(sentence,SLOT),sentence)
        for phrase in ('行われました。','行われています。','行われると発表しました。',
                       '行われたそうです。','行われる？','行われるはずだったの。'):
            sentence = '12月9日17時から'+phrase
            self.assertEqual(announced(sentence,SLOT),sentence)

    def test_oversized_source_holds_one_article_and_never_sends_a_fragment(self):
        socket = Local()
        settings,store,model,bank = self.newsroom(socket)
        story = article()
        send = bank.ask(story,prep.news_writer(store,settings,model,SLOT)(story))
        with self.assertRaises(EditionHeld):
            send('ja_deep_review','原文を照合。',{'source':'資料'*12000},shape(text=S),128,.1)
        self.assertFalse(socket.bodies)
        self.assertEqual(send('ja_deep_review','原文を照合。',{'source':'別の資料'},shape(text=S),128,.1),
                         {'text':'試験です。'})
        with self.db.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM provider_calls').fetchone(),(1,))

    def test_preparation_and_slot_check_report_one_account_without_resending(self):
        from functools import partial
        from test_japanese_news_bank import PICKUP
        (self.root/'config.toml').write_text(
            '[twitch_live]\nja_program="news_tier"\nja_generation="luna_only"\n'
            'allow_luna_public_articles=true\nconversation_series=true\n'
            '[world_topics]\nenabled=true\narticle_reading=true\n')
        self.clock.return_value = SLOT-200
        socket = Local()
        socket.answer = answer
        args = ['prepare_japanese_news.py','--config',str(self.root/'config.toml'),'--date','2026-12-09','--state',str(self.state),
                '--account-db',str(self.ledger),'--env-file',str(self.root/'test.env'),
                '--trends',str(self.root)]
        with (patch('sys.argv',args), patch.object(prep,'__file__',str(self.root/'scripts'/args[0])),
              patch('ravora.settings.load_settings',return_value=replace(self.settings,jev_key='')),
              patch('ravora.desk_sources.prepare',return_value={}),
              patch.object(prep,'prepare',partial(prep.prepare,clock=self.clock)),
              patch.object(prep,'todays_pickups',return_value=[(PICKUP,'週末の試験運行')]),
              patch.object(prep,'read_pickup',return_value=article()), patch.object(prep,'deepen',return_value={}),
              patch.object(luna_program,'WebSocket',return_value=socket), redirect_stdout(StringIO()) as output):
            prep.main()
        result = json.loads(output.getvalue().split('JA_NEWS_PREP_RESULT ')[-1])
        self.assertEqual(result['ready'],1)
        self.assertEqual(result['generation'],'luna')
        self.assertEqual(len(socket.bodies),2)
        self.assertTrue(socket.closed)
        self.assertGreater(result['luna_budget']['total']['used_usd'],0)

        class Day(ready.datetime):
            @classmethod
            def now(cls,tz=None):
                return cls.fromtimestamp(SLOT-200,tz)

        args = ['check_ja_slot_ready.py','--config',str(self.root/'config.toml'),'--state',str(self.state)]
        with (patch('sys.argv',args), patch.object(ready,'datetime',Day),
              redirect_stdout(StringIO()) as output):
            self.assertEqual(ready.main(),1)
        report = json.loads(output.getvalue().split('JA_SLOT_READY ')[-1])
        self.assertEqual(report['problems'],['short_of_material'])
        self.assertEqual(report['news_target'],50)
        self.assertEqual(report['stories']['news'],1)
        self.assertEqual(report['luna_budget'],result['luna_budget'])
        self.assertEqual(len(socket.bodies),2)
