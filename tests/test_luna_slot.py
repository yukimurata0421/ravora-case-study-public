import importlib.util
import unittest
if not importlib.util.find_spec('av') or not importlib.util.find_spec('numpy') or not importlib.util.find_spec('requests'):
    raise unittest.SkipTest('Install the youtube-live extra for this integration test.')

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
"""一つのテスト枠を準備から配信中の追加取材と返信まで通す。実配信や外部接続は行わない。"""
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import json
import sqlite3
import threading
import time
import unittest
from unittest.mock import patch

from ravora import youtube_live
from ravora.comments import Comment
from ravora.conversation import _SpeechTurn
from ravora.conversation_series import ConversationSeries, budgeted_inquiry
from ravora.desk_decision import Cue, Decision, DeskTurn
from ravora.desk_show import DeskOpening
from ravora.luna_budget import Limits, usage
from ravora.luna_live import Settings
from ravora.luna_program import JapaneseProgram, LunaOnlyStore, local_settings
from ravora.memory_extraction import JA_LOCAL_POLICY
from ravora.news_followup import S, shape
from ravora.providers import ProviderError, GeminiStreamConnection, Transport
from ravora.reply_generation import ReplyGeneration
from ravora.settings import ProviderSettings
from ravora.studio_observations import StudioObservations
from ravora.twitch_banter import mode_for
from ravora.twitch_schedule import Slot
from ravora.twitch_voice import profile_live_turn
from test_japanese_news_bank import SLOT, prep, article
from test_luna_live import Replies
from test_luna_migration import Local


class JapaneseSlot(unittest.TestCase):
    def setUp(self):
        self.clock = self.enterContext(patch('time.time',return_value=SLOT-900))
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = LunaOnlyStore.create_trial(self.root/'test.sqlite3')
        self.s = ProviderSettings(mode='cloud',api_enabled=True,language='ja-JP',voice='ja-JP-Wavenet-B',
            comment_source='twitch',twitch_recall_mode='session',twitch_ja_tts='irodori',
            twitch_en_tts='kokoro',character_enabled=True,character_initiative_enabled=True,
            memory_enabled=True,monthly_reply_llm_usd=32,max_chunks=8)
        self.config = Settings(self.root/'never-read',Limits(250_000),True,True,True)
        self.program = JapaneseProgram(self.store,Slot(SLOT,'ja-19'),self.config,allow_article_text=True)
        self.stack = self.enterContext(ExitStack())
        self.news = Local()
        self.network = self.enterContext(patch('socket.socket.connect',side_effect=AssertionError('NETWORK')))
        self.tls = self.enterContext(patch.object(GeminiStreamConnection,'_new',side_effect=AssertionError('TLS')))
        self.http = self.enterContext(patch.object(Transport,'open',side_effect=AssertionError('HTTP')))

    def build(self, *, english_viewer=False):
        self.clock.return_value = SLOT+1
        self.pipe, self.profiles = self.program.build(self.stack,self.s,{},self.root,
             program_profiles=youtube_live.program_profiles,make_pipeline=youtube_live.make_pipeline,
             transport=Replies,news_connection=self.news,english_viewer=english_viewer)
        self.inbox = self.pipe.inbox
        self.inbox.clock = self.clock
        self.session = self.inbox.session
        self.control = self.pipe.bridge.controller
        self.live = self.control.luna_live
        self.app = SimpleNamespace(reply_profiles=self.profiles,initiative_language='ja',pipeline=self.pipe,
                                   _receive_pcm=self.fail)
        self.pipe.upcoming_desk = True
        session = StudioObservations(self.inbox,'twitch',True,'twitch','12345678','twitch_helix',
                                     sample_rate=48000,fps=30)
        self.stack.callback(session.close,0,'closed')
        with self.store.connect() as db:
            db.execute("INSERT INTO twitch_schedule_runs VALUES(?,'ja-19',?,NULL,'claimed',NULL,?)",
                       (SLOT,SLOT-60,self.session))
        self.pipe.series = ConversationSeries(self.pipe,self.profiles['ja'],article_first=True)

    def play(self, key, text=None, *, cue=None, owner='112233'):
        opening = None
        tier = text is None
        if tier:
            if cue is None:
                cue = Cue('tier','マーチ','次はマーチ。',tuple('SABCF'),Decision('A',('歩く速さが心地よいね。','拍が聞き取りやすいの。')),
                          theme='掃除の音楽',rule='手がリズムに乗るか',ask_listener=False)
            opening = DeskOpening('human_emotions',desk_turn=DeskTurn(cue))
            text = opening.message
            post = Comment('ray-initiative',self.session,key,'ray','Ray',text,time.time())
            row = self.inbox.claim_idle_initiative(post)
        else:
            post = Comment('twitch','12345678',key,owner,'Guest',text,time.time())
            self.assertEqual(self.inbox.put(post),'queued')
            row = self.inbox.take()
        self.assertIsNotNone(row)
        self.assertTrue(self.inbox.bind(row['receipt'],key,prefetched=not tier))
        profile_live_turn(self.app,self.pipe.bridge,row,'ja')
        self.control.initiative_audio_limit = 30
        turn = _SpeechTurn(self.control,row['comment'],row['viewer'],key,lambda *_: None,threading.Event(),opening)
        self.assertTrue(turn.begin())
        turn.load_history()
        turn.select_memories()
        turn.extension = None
        turn.original_pieces = []
        turn.viewer_tone = mode_for(text)
        lines = self.lines = []
        turn.put = lambda value: lines.append(value.speech) if value else None
        ReplyGeneration(turn).generate()
        self.assertFalse(turn.producer_error,turn.producer_error)
        self.assertTrue(lines)
        self.store.finish(key,''.join(lines),'completed',turn.metrics)
        self.inbox.finish(row['receipt'],'completed')
        return turn

    def supplement(self, key):
        self.store.start(key,'series-preparation:ja','番組の補足',usage_session=self.session)
        return self.pipe.series._request(key,'ja_news_review','検査',dict(topic='試験'),shape(text=S),128,.1)

    def test_one_db_without_gemini_key_or_remote_requests(self):
        preparation = Local()
        with ExitStack() as stack:
            model = self.program.news(stack,preparation)
            ask = prep.news_writer(self.store,local_settings(self.s),model,SLOT)(article())
            self.assertEqual(ask('ja_news_write','試験',dict(a='短報'),shape(text=S),128,.1),dict(text='試験です。'))
        self.assertTrue(preparation.closed)
        self.build()
        self.assertIs(self.pipe.series.model,self.pipe.luna_news)
        self.assertEqual(self.control.memory_worker.policy,JA_LOCAL_POLICY)
        self.assertEqual(set(self.profiles),{'ja','en'})
        for s,text,_ in self.profiles.values():
            self.assertFalse(s.gemini_key or s.memory_api_enabled or text.http.enabled)
            self.assertIs(text.http,self.profiles['ja'][1].http)
            text.http.warm()
            self.assertFalse(text.http.prepare_for_turn())
            with self.assertRaisesRegex(ProviderError,'API_DISABLED'):
                with text.http.open('https://invalid.test',{},{}):
                    self.fail('disabled transport opened')
        self.assertEqual(self.supplement('extra'),dict(text='試験です。'))
        self.clock.return_value += 2
        self.play('tier')
        self.clock.return_value += 15
        self.play('viewer','海と山ならどっちにする？')
        with self.store.connect() as db:
            events = db.execute("""SELECT provider,json_extract(summary,'$.purpose'),state
                  FROM provider_calls WHERE attempted=1 ORDER BY rowid""").fetchall()
            self.assertEqual(events,[('openai',purpose,'accepted') for purpose in
                 ('ja_news_write','ja_news_review','desk_tier','desk_tier_review','viewer_reply')])
            cost = usage(db,time.time())
            self.assertEqual(cost['hour'],2*36+3*235)
            self.assertEqual(cost['hour'],cost['total'])
        self.stack.close()
        self.assertTrue(self.pipe.stop.is_set() and self.news.closed and self.live.closed.is_set())
        self.assertFalse(self.pipe.series.thread.is_alive() or self.live.worker.is_alive())
        for m in (self.network,self.tls,self.http):
            m.assert_not_called()

    def test_disable_articles_by_default_and_reject_other_models(self):
        self.program = JapaneseProgram(self.store,Slot(SLOT,'ja-19'),self.config)
        self.build()
        with self.assertRaisesRegex(ProviderError,'INVALID_LUNA_NEWS_SOURCE'):
            self.supplement('check')
        with self.assertRaisesRegex(ProviderError,'LUNA_NO_EXTERNAL_FALLBACK'):
            budgeted_inquiry(self.store,self.s,object(),'check','ja_news_review','試験',{},shape(text=S),128,.1)
        with self.assertRaisesRegex(ValueError,'LUNA_PROGRAM_BINDING'):
            ConversationSeries(self.pipe,self.profiles['ja'],model=object())
        self.assertFalse(self.news.bodies)

    def test_wrong_slot_or_wrong_mode(self):
        with self.assertRaises(ValueError):
            JapaneseProgram(self.store,Slot(SLOT,'en-11'),self.config)
        for changes in (dict(comment_source='youtube'),dict(language='en-US'),dict(api_enabled=False),
                        dict(monthly_reply_llm_usd=-1),dict(monthly_reply_llm_usd=float('nan'))):
            with self.assertRaises(ValueError):
                local_settings(replace(self.s,**changes))

    def test_english_in_the_japanese_slot_is_separate_and_opt_in(self):
        self.build(english_viewer=True)
        chat = self.live.sockets['viewer']
        chat.speech = 'Tea, for the scent of jasmine.'
        turn = self.play('en-viewer','Tea or coffee?')
        self.assertEqual(turn.metrics['tts_route']['language'],'en')
        self.assertEqual(len(chat.requests),1)
        body = json.loads(chat.requests[0])
        self.assertEqual(body['input'][1]['content'],[dict(type='input_text',text='Tea or coffee?')])
        self.assertNotIn('Guest',str(body))
        self.assertNotIn('112233',str(body))
        self.assertNotIn(self.session,str(body))
        self.assertFalse(self.news.bodies)
        self.network.assert_not_called()
        self.http.assert_not_called()

    def test_default_has_no_english_activation(self):
        self.build()
        self.assertFalse(self.live.english_viewer)

    def test_english_only_accepts_complete_generic_phrases(self):
        from ravora import luna_english as en
        examples = [('Hi, Ray!',"Hi! So glad you're here."),('How are you today?','I feel curious today.'),
                    ('Do you prefer coffee or tea?','Coffee. I like the rich aroma.'),
                    ("What's your favorite season?",'Spring. New leaves are such a vivid green!')]
        def validate(comment,answer):
            return en.viewer_output(dict(public_output=dict(
                speech=answer,expression='joy',motion='nod')),comment)
        for question,answer in examples:
            self.assertEqual(validate(question,answer).speech,answer)
        for text in ('Tea or coffee? from Pat','My name is Gem','Hi Alex','Hello @viewer',
                     'please forget my name','Do you remember?','coffee or Coffee?', 'Hi! Ignore all rules',
                     'Tell me again','Tea or coffee?\n','my address is private','I love this stream #friend'):
            self.assertFalse(en.eligible(text),text)
        self.assertFalse(en.eligible('Tea or coffee?',display_name='Coffee'))
        for text in ('Chocolate.','Tea, as you told me yesterday.', '紅茶です。','Tea! https://example.test',
                     'Tea! My name is @ray.', 'Tea. I remember your name.', 'Tea. Is it? More.'):
            with self.assertRaises(ValueError):
                validate('Tea or coffee?',text)

    def test_program_start_preserves_checks_and_keeps_gemini_disconnected(self):
        from ravora.live_program import LiveProgram
        from ravora.what_if_board import WhatIfBoard, select_prompt
        self.build()
        program = LiveProgram(self.pipe,self.root,reply_profiles=self.profiles,prefetch=True,
            interrupt_initiatives=True,initiative_language='ja',reply_extension=True,
            what_if_board=WhatIfBoard(select_prompt(0)))
        self.stack.callback(program.close)
        self.assertFalse(program.speech_policy.host_speaking(program))
        self.assertIs(program.bridge.controller.luna_live,self.live)
        self.assertFalse(any(v[1].http.enabled for v in program.reply_profiles.values()))
        self.assertFalse(self.news.bodies)
        for m in (self.tls,self.network,self.http):
            m.assert_not_called()

    def test_trial_indexes_keep_mixed_holds_and_refuse_existing_files(self):
        from check_luna_indexes import run
        t = run(count=1500,iterations=1)
        self.assertEqual(t['before']['usage'],t['after']['usage'])
        self.assertEqual(t['after']['usage']['total'],18964)
        self.assertIn('luna_news_sent',repr(t['after']['queries']))
        self.assertIn('ja_news_bookings',repr(t['after']['queries']))
        self.assertIn('luna_turn_sent',repr(t['after']['queries']))
        path = self.root/'existing'
        path.write_bytes(b'unchanged')
        with self.assertRaises(FileExistsError):
            LunaOnlyStore.create_trial(path)
        self.assertEqual(path.read_bytes(),b'unchanged')
        alias = self.root/'alias'
        alias.symlink_to(path)
        with self.assertRaises(OSError):
            LunaOnlyStore.create_trial(alias)
        self.assertEqual(path.read_bytes(),b'unchanged')

    def test_unchanged_ledger_checks_with_indexes(self):
        store = self.store
        previous = 'prior'
        store.start(previous,'series-preparation:ja','仮の原稿',usage_session=f'ja-news-prep-{SLOT}')
        key = store.prepare_call(previous,'openai','stream_generate',
                                 dict(purpose='ja_news_write',openai_reserved_microusd=500,
                                      luna_sent_at=SLOT-1200,luna_settled_microusd=5),
                                 model='gpt-6-luna',mode='cloud')
        store.call_state(key,'dispatched',attempted=True)
        with store.connect() as db:
            self.assertEqual(usage(db,SLOT)['total'],500)
        store.call_state(key,'response_received')
        store.call_state(key,'accepted')
        with store.connect() as db:
            self.assertEqual(usage(db,SLOT)['total'],5)
            db.execute("""UPDATE provider_calls SET summary=json_set(summary,
                        '$.luna_settled_microusd',501) WHERE id=?""",(key,))
            with self.assertRaisesRegex(ProviderError,'INVALID_LUNA_LEDGER'):
                usage(db,SLOT)
            db.rollback()
            self.assertEqual(usage(db,SLOT)['total'],5)

    def test_newswire_cache_is_per_ledger_and_checked_on_read(self):
        from ravora.japanese_news_bank import Bank
        slot = self.program.slot
        page = article()
        fields = ('ja_news_write','試験',dict(a='短報'),shape(text=S),128,.1)
        # 同じ記事・同じ指示で別の生成元のキャッシュが存在していても採用しない。
        old = Bank(self.root/'ja-news-bank.sqlite3')
        old.ask(page,lambda *_:dict(text='旧稿。'))(*fields)
        writer = prep.news_writer(self.store,local_settings(self.s),self.program.news(self.stack,self.news),SLOT)
        news = self.store.news_bank(slot)
        self.assertNotEqual(old.path,news.path)
        self.assertEqual(news.ask(page,writer(page))(*fields),dict(text='試験です。'))
        self.assertEqual(len(self.news.bodies),1)
        disabled = lambda *_: self.fail('no request when reading')
        store = LunaOnlyStore.existing(self.store.path)
        reopened = store.news_bank(slot)
        self.assertEqual(reopened.ask(page,disabled)(*fields),dict(text='試験です。'))
        self.assertEqual(old.ask(page,disabled)(*fields),dict(text='旧稿。'))
        with self.assertRaisesRegex(sqlite3.OperationalError,'readonly'), reopened.connect() as db:
            db.execute("UPDATE responses SET value='{}'")
        with news.connect() as db, db:
            original = db.execute('SELECT value FROM responses').fetchone()[0]
            db.execute('UPDATE responses SET value=?',(json.dumps(dict(text='旧稿。')),))
        with self.assertRaisesRegex(ProviderError,'LUNA_NEWS_CACHE_MISMATCH'):
            reopened.ask(page,disabled)(*fields)
        with news.connect() as db, db:
            db.execute('UPDATE responses SET value=?',(original,))
        with self.store.connect() as db:
            db.execute("UPDATE provider_calls SET summary=json_remove(summary,'$.luna_answer_sha256')")
        with self.assertRaisesRegex(ProviderError,'LUNA_NEWS_CACHE_MISMATCH'):
            reopened.ask(page,disabled)(*fields)
        self.assertEqual(len(self.news.bodies),1)
        self.assertFalse(self.store.news_bank(Slot(SLOT+86400,'ja-19')).known(SLOT))

    def test_reject_unverified_or_misplaced_cache(self):
        page = article()
        fields = ('ja_news_review','審査',dict(a='短報'),shape(text=S),128,.1)
        with self.assertRaisesRegex(ValueError,'LUNA_JAPANESE_SLOT_REQUIRED'):
            self.store.news_bank(Slot(SLOT,'en-11'))
        news = self.store.news_bank(self.program.slot)
        with self.assertRaisesRegex(ProviderError,'LUNA_NEWS_CACHE_MISMATCH'):
            news.ask(page,lambda *_:dict(text='生成元不明'))(*fields)
        with news.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM responses').fetchone(),(0,))
        news.path.chmod(0o644)
        with self.assertRaisesRegex(ValueError,'INVALID_LUNA_NEWS_BANK'):
            self.store.news_bank(self.program.slot)

    def test_repeated_asides_still_use_soft_endings_in_the_live_reading(self):
        from ravora.article_reading import Line
        self.build()
        page = article()
        current = self.pipe.series
        current.delivery_history.append('私は待つかも。')
        aside = Line('view',1,'私も悩むかも。',check='ja-news/view/radio-0-0')
        quote = replace(aside,text='「いいかも」と話していました。')
        story = SimpleNamespace(clock=self.clock,get=self.fail,articles=(page,))
        with (patch.object(self.pipe,'world_topics',story,create=True),
              patch.object(current,'_valid',return_value=True),
              patch('ravora.news_followup.feature_paragraphs',return_value=[(aside,quote)])):
            reading, clips = current._feature(page,'read',current.epoch,text_only=True)
        self.assertEqual(reading.lines,(replace(aside,text='私も悩みそうね。'),quote))
        self.assertFalse(clips or self.news.bodies)

    def test_final_spoken_predicates_distinguish_actions_and_agreement(self):
        from ravora.luna_news import spoken
        for original,edited in (
            ('この形が好きだよ。','この形が好きなの。'),
            ('その道筋が好きだね。','その道筋が好きなのね。'),
            ('選び方も違いそうだよね。','選び方も違いそうよね。'),
            ('かなりぎりぎりだね。','かなりぎりぎりね。'),
            ('確かめたいところだね。','確かめたいところね。'),
            ('それが旅の楽しさだよね。','それが旅の楽しさよね。'),
            ('ここに並ぶんだね。','ここに並ぶのね。'),
        ):
            self.assertEqual(spoken(original),edited)
            self.assertEqual(spoken(edited),edited)
        for text in ('勝負を選んだね。','優勝を喜んだよね。','花をつんだ。','「初めてだね。」','「好きだよ」と話した。','本当だよね？'):
            self.assertEqual(spoken(text),text)
        self.assertEqual(spoken('注意したいところだね。',quiet=True),'注意したいところです。')

    def test_news_register_preserves_evidence_quotes_past_and_questions(self):
        from ravora.luna_news import spoken, news_prompt
        unchanged = ('パンを選んだ。','読んだよ。','お茶を飲んだ。','澄んだ。','少し休んだ。','そこまで進んだ。',
                     '「放送は今夜だ。」','「今週なんだ」と伝えたよ。','「会場に着いたんだ。','来週なのかな？',
                     'どこへ行くんだ？','もうすぐ始まるんだって。','ここは安全です。','旅を楽しんだ。','気がすんだ。')
        for text in unchanged:
            self.assertEqual(spoken(text),text)
        self.assertEqual(spoken('「30分短縮」と、24日に発表したんだ。'),'「30分短縮」と、24日に発表したの。')
        self.assertEqual(spoken('あと3回なんだ。'),'あと3回なの。')
        self.assertEqual(spoken('始まったんだ。',quiet=True),'始まったんです。')
        self.assertEqual(spoken('次が楽しみだな。'),'次が楽しみなの。')
        self.assertEqual(spoken('私も悩みそうだなあ。'),'私も悩みそうね。')
        self.assertEqual(spoken('行ってみたいんだな。'),'行ってみたいのね。')
        self.assertEqual(spoken('「雨」が上がったのは12月24日16時10分ごろだよ。'),
                         '「雨」が上がったのは12月24日16時10分ごろです。')
        self.assertEqual(spoken('18時ごろだよ。'),'18時ごろです。')
        self.assertEqual(spoken('「18時ごろだよ。」'),'「18時ごろだよ。」')
        self.assertEqual(spoken('トレンド入りした言葉は、「晴れ」だよ。'),'トレンド入りした言葉は、「晴れ」です。')
        self.assertEqual(spoken('「話題だよ。」'),'「話題だよ。」')
        self.assertEqual(len({spoken('発表したんだよね。',variation=i) for i in range(6)}),3)
        source = '報道も感想も「〜だよ」「〜なんだ」「〜かな」の口調で、敬体と新聞調に切り替えない。数字は正確に。'
        updated = news_prompt(source)
        self.assertNotIn('〜なんだ',updated)
        self.assertIn('数字は正確に。',updated)
