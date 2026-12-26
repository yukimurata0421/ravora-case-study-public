import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
"""実際のSQLiteと送信直前の予約を使う。外部通信・本番DB・鍵は使わない。"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ravora import luna_budget as budget
from ravora.conversation import MemoryStore
from ravora.conversation_series import budgeted_inquiry
from ravora.japanese_news_desk import paragraphs
from ravora.luna_news import NewsModel, PURPOSES, NewsRequest, encode
from ravora.news_followup import shape, S
from ravora.providers import ProviderError
from ravora.settings import ProviderSettings
from test_japanese_news_bank import prep, article, DRAFT, REVIEW, SLOT


class Local:
    def __init__(self):
        self.bodies = []
        self.answer = lambda wire: {'text':'試験です。'}
        self.before = self.after = None
        self.closed = False

    async def generate(self, data, profile, info, reserve):
        if self.before:
            self.before()
        reserve(len(data)+24, profile.output_limit, 1)
        wire = json.loads(data)
        self.bodies.append(wire)
        result = self.answer(wire)
        if self.after:
            self.after()
        info.update(response_model=profile.model, service_tier='fast', input_tokens=100,
                    cached_input_tokens=0, cache_write_tokens=0, cache_write_reported=True,
                    output_tokens=16, total_tokens=116, thought_tokens=0, rpc_attempts=1)
        info['cost_nanousd'] = profile.price(info)
        yield result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)

    async def close(self):
        self.closed = True


class News(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.clock = self.enterContext(patch('time.time', return_value=SLOT-900))
        self.store = MemoryStore(self.root/'test.sqlite3')
        self.store.scheduled_budget = True
        self.settings = ProviderSettings(mode='cloud', api_enabled=True, language='ja-JP',
                                         monthly_reply_llm_usd=32, comment_source='twitch')
        self.socket = Local()
        self.limits = budget.Limits(800_000)
        self.model = self.enterContext(NewsModel(self.store, SLOT, self.limits, self.socket,
                                                 allow_article_text=True))
        self.ask = prep.news_writer(self.store, self.settings, self.model, SLOT)(article())

    def send(self, purpose='ja_news_write', query='試験'):
        return self.ask(purpose, '日本語で短く。', dict(topic=query), shape(text=S), 128, .3)

    def rows(self):
        with self.store.connect() as db:
            return db.execute("""SELECT p.provider,p.state,p.attempted,p.summary,a.status,
                 a.model,a.cost_estimate,t.status FROM provider_calls p JOIN api_usage a USING(id)
                 JOIN conversation_turns t ON p.turn_id=t.turn_id ORDER BY p.rowid""").fetchall()

    def test_existing_preparation_and_review_chain(self):
        def answer(body):
            schema = body['text']['format']['schema']
            if 'lines' in schema['properties']:
                anchor = schema['properties']['lines']['items']['properties']['anchor']['enum'][0]
                return dict(lines=[dict(r, anchor=anchor, note='') for r in DRAFT['lines']])
            return dict(REVIEW, notes=[])
        self.socket.answer = answer
        chapters = list(paragraphs(article(), self.ask))
        self.assertTrue(chapters)
        self.assertEqual([r['max_output_tokens'] for r in self.socket.bodies], [3300,1200])
        for body in self.socket.bodies:
            self.assertEqual(body['text']['format']['name'],'ray_news')
            self.assertEqual(body['type'], 'response.create')
            self.assertIs(body['store'], False)
            self.assertNotIn('conversation', body)
            self.assertNotIn('previous_response_id', body)
            self.assertEqual(body['service_tier'], 'fast')
        for row in self.rows():
            self.assertEqual(row[:3], ('openai','accepted',1))
            self.assertEqual(row[4:6], ('accepted','gpt-6-luna'))
            self.assertEqual(row[7],'prepared')
            saved = json.loads(row[3])
            self.assertEqual(saved['ja_news_prep_slot'], SLOT)
            self.assertEqual(saved['reply_reserved_microusd'],36)
            self.assertEqual(saved['luna_settled_microusd'],36)
            self.assertGreater(saved['openai_reserved_microusd'],36)
            self.assertNotIn('試験運行',row[3])
        with self.store.connect() as db:
            self.assertEqual(budget.usage(db,SLOT)['total'],72)

    def test_all_25_news_stages_use_the_same_admission(self):
        from dataclasses import replace
        self.ask = prep.news_writer(self.store, self.settings, self.model, SLOT)(
            replace(article(), planned_minutes=10))
        for i, name in enumerate(sorted(PURPOSES)):
            self.assertEqual(self.send(name,str(i)),{'text':'試験です。'})
        self.assertEqual(len(self.socket.bodies),25)
        self.assertEqual(len(self.rows()),25)
        self.assertEqual({json.loads(row[3])['purpose'] for row in self.rows()}, set(PURPOSES))

    def test_short_commentary_preserves_stage_under_the_brief_budget(self):
        self.send('ja_radio_edit','試験')
        summary = json.loads(self.rows()[0][3])
        self.assertEqual(summary['purpose'],'ja_news_review')
        self.assertEqual(summary['luna_news_stage'],'ja_radio_edit')
        self.assertIn('女性語',self.socket.bodies[0]['input'][0]['content'])
        self.assertEqual(summary['reply_reserved_microusd'],36)
        with self.assertRaisesRegex(ProviderError,'INVALID_LUNA_NEWS_SOURCE'):
            self.model.inquire(self.store,self.settings,'skip','ja_deep_plan','試験',{},shape(text=S),80,
                               news_prep_slot=SLOT,news_stage='ja_news_write')
        self.assertEqual(len(self.socket.bodies),1)

    def test_live_supplement_without_preparation_tag(self):
        self.clock.return_value = SLOT+70
        with self.store.connect() as db:
            db.execute("""INSERT INTO studio_sessions(session,platform,mode,sample_rate,fps,prefetch,
                  chat_source,started,stream_id,binding_source) VALUES('s','twitch','cloud',
                  48000,30,1,'twitch',?,'local','twitch_helix')""",(SLOT,))
            db.execute("INSERT INTO twitch_schedule_runs VALUES(?,'ja-19',?,NULL,'claimed',NULL,'s')",
                       (SLOT,SLOT-60))
        model = self.enterContext(NewsModel(self.store, SLOT, self.limits, self.socket, session='s',
                                            allow_article_text=True))
        def run(turn,session):
            self.store.start(turn,'series-preparation:ja','仮原稿',usage_session=session)
            return budgeted_inquiry(self.store,self.settings,model,turn,'ja_news_review',
                                     '答えて',{'sample':turn},shape(text=S),128,.1)
        self.assertEqual(run('A','s'), {'text':'試験です。'})
        self.assertNotIn('ja_news_prep_slot',json.loads(self.rows()[0][3]))
        with self.assertRaises(ProviderError):
            run('B','wrong')
        with self.store.connect() as db:
            db.execute("UPDATE studio_sessions SET identity_conflict=1")
        with self.assertRaises(ProviderError):
            run('C','s')
        self.assertEqual(len(self.socket.bodies),1)

    def test_default_disabled_wrong_source_and_unsupported_purpose(self):
        inactive = self.enterContext(NewsModel(self.store,SLOT,self.limits,self.socket))
        with self.assertRaises(ProviderError):
            prep.news_writer(self.store,self.settings,inactive,SLOT)(article())(
                'ja_news_write','試験',{},shape(text=S),128,.1)
        self.store.start('v','cloud:test','発言',usage_session=f'ja-news-prep-{SLOT}')
        for args in ({},dict(jpeg_images=[b'no']),dict(prewrite_slot=SLOT)):
            with self.assertRaises(ProviderError):
                budgeted_inquiry(self.store,self.settings,self.model,'v','ja_news_write',
                                 '試験',{},shape(text=S),128,.1,news_prep_slot=SLOT,**args)
        for name in ('extract_memory','viewer_reply','ja_news_other','desk_tier'):
            with self.assertRaises(ProviderError):
                self.send(name)
        self.assertFalse(self.socket.bodies)
        self.assertFalse(self.rows())

    def test_timeout_persists_across_turns_and_a_reopen(self):
        def fail(body):
            raise TimeoutError('secret payload')
        self.socket.answer = fail
        with self.assertRaisesRegex(ProviderError, 'LUNA_NEWS_HELD'):
            self.send()
        self.model.close()
        self.assertTrue(self.socket.closed)
        store = MemoryStore(self.root/'test.sqlite3')
        store.scheduled_budget = True
        wire = Local()
        fresh = self.enterContext(NewsModel(store,SLOT,self.limits,wire,allow_article_text=True))
        ask = prep.news_writer(store,self.settings,fresh,SLOT)(article())
        with self.assertRaisesRegex(ProviderError, 'DUPLICATE_LUNA_DISPATCH'):
            ask('ja_news_write','日本語で短く。',dict(topic='試験'),shape(text=S),128,.3)
        self.assertFalse(wire.bodies)
        rows = self.rows()
        self.assertEqual([r[1:3] for r in rows],[('outcome_unknown',1),('cancelled_before_send',0)])
        self.assertNotIn('secret payload',str(rows))
        with store.connect() as db:
            held = json.loads(rows[0][3])['openai_reserved_microusd']
            self.assertEqual(budget.usage(db,SLOT)['total'],held)

    def test_expiration_before_and_after_send(self):
        self.socket.before = lambda:setattr(self.clock,'return_value',SLOT-90)
        with self.assertRaises(ProviderError):
            self.send()
        self.assertFalse(self.socket.bodies)
        self.clock.return_value = SLOT-600
        self.socket.before, self.socket.after = None, self.socket.before
        with self.assertRaises(ProviderError):
            self.send()
        self.assertEqual(len(self.socket.bodies),1)
        self.assertEqual([row[1] for row in self.rows()],['cancelled_before_send','failed'])

    def test_schema_and_invalid_output(self):
        schema = shape(rows=dict(type='array',minItems=1,maxItems=1,items=shape(
            yes={'type':'boolean'}, number={'type':'integer'}, name={'type':'string','enum':['a','b']})))
        raw = encode('ja_deep_plan', 'test', {}, schema, 600)
        spec = NewsRequest(SLOT,None,'abc','ja_deep_plan',600,raw)
        good = '{"rows":[{"yes":true,"number":1,"name":"b"}]}'
        self.assertEqual(spec.parse(good), json.loads(good))
        for bad in (good.replace('true','1'),good.replace(':1',':true'),good.replace('"b"','"c"'),
                    good.replace(':1',':1,"number":2'), '{"rows":[]}', '{"other":0}', 'true'):
            with self.assertRaises(ValueError):
                spec.parse(bad)
        self.socket.answer=lambda _:dict(other='不能')
        with self.assertRaises(ProviderError):
            self.send()
        self.assertEqual(self.rows()[0][1:3], ('failed',1))


    def test_typed_optional_fields_only(self):
        raw = encode('ja_deep_plan', '試験', {}, shape(a=dict(anyOf=[dict(type='null'),shape(n=S)])), 100)
        spec = NewsRequest(SLOT,None,'abc','ja_deep_plan',100,raw)
        for value in (None, dict(n='用語')):
            self.assertEqual(spec.parse(json.dumps(dict(a=value))),dict(a=value))
        for invalid in (True, 1, 'null', [], {}, dict(n=2), dict(n='語', leaked=1)):
            with self.assertRaises(ValueError):
                spec.parse(json.dumps(dict(a=invalid)))

    def test_hour_day_and_total_stop_at_dispatch_including_unsettled_voice(self):
        from dataclasses import replace
        self.store.start('earlier','cloud:guest','仮の発話')
        profile = budget.PROFILES['viewer_reply']
        ticket = self.store.prepare_call('earlier','openai','stream_generate',
            dict(purpose='viewer_reply', service_tier=profile.tier, effort=profile.effort, route='ws'),
            mode='cloud', model=profile.model)
        reserved = budget.reserve(self.store,ticket,1024,profile.output_limit,1,self.limits)
        self.store.call_state(ticket,'outcome_unknown')
        for name in ('hour','day','total'):
            self.model.limits = replace(self.limits,**{name: reserved+1})
            with self.assertRaisesRegex(ProviderError,'LOCAL_LUNA_'+name.upper()+'_LIMIT'):
                self.send(query=name)
        self.assertFalse(self.socket.bodies)
        self.assertEqual([r[1] for r in self.rows()],[ 'outcome_unknown']+['cancelled_before_send']*3)
        self.model.limits = self.limits
        self.send(query='usable')
        with self.store.connect() as db:
            self.assertEqual(budget.usage(db,SLOT)['total'],reserved+36)

    def test_shared_news_budget_with_other_provider(self):
        from ravora.conversation import JA_NEWS_PREP_MICROUSD, JA_NEWS_PREP_SHORT_MICROUSD
        def previous(turn,purpose,amount):
            self.store.start(turn,'series-preparation:ja','仮原稿',usage_session=f'ja-news-prep-{SLOT}')
            key = self.store.prepare_call(turn,'gemini','generate',
                dict(ja_news_prep_slot=SLOT,purpose=purpose,reply_reserved_microusd=amount),
                model='gemini-3.5-flash-lite', mode='cloud')
            self.store.call_state(key,'dispatched',attempted=True)
            self.store.call_state(key,'outcome_unknown')
        previous('old','ja_news_write',JA_NEWS_PREP_SHORT_MICROUSD)
        with self.assertRaisesRegex(ProviderError,'JA_NEWS_PREP_SHORT_LIMIT'):
            self.send()
        self.assertEqual(self.send('ja_deep_plan',query='深掘り'),{'text':'試験です。'})
        previous('pending','ja_deep_plan',JA_NEWS_PREP_MICROUSD-JA_NEWS_PREP_SHORT_MICROUSD-36)
        with self.assertRaisesRegex(ProviderError,'JA_NEWS_PREP_SLOT_LIMIT'):
            self.send('ja_deep_plan',query='追加')
        self.assertEqual(len(self.socket.bodies),1)
        self.assertEqual([row[2] for row in self.rows()],[1,0,1,1,0])

    def test_concurrent_preparations_share_one_booking_and_cannot_retry_an_unknown(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        ready = Barrier(2, timeout=5)
        def attempt(index):
            client = Local()
            client.before = ready.wait
            def fail(body):
                raise TimeoutError
            client.answer = fail
            store = MemoryStore(self.root/'test.sqlite3')
            store.scheduled_budget = True
            with NewsModel(store,SLOT,self.limits,client,allow_article_text=True) as model:
                ask = prep.news_writer(store,self.settings,model,SLOT)(article())
                try:
                    ask('ja_news_write','試験',dict(query='同一内容'),shape(text=S),128,.3)
                except ProviderError as error:
                    return str(error),len(client.bodies)
        with ThreadPoolExecutor(max_workers=2) as pool:
            result = list(pool.map(attempt, (0,1)))
        self.assertCountEqual(result,[('DUPLICATE_LUNA_DISPATCH',0),('LUNA_NEWS_HELD',1)])
        self.assertCountEqual([r[1] for r in self.rows()], ['outcome_unknown','cancelled_before_send'])

    def test_news_transport_long_frame_and_incomplete(self):
        from ravora.luna_transport import WebSocket, PROFILE
        sends = []
        def frames():
            msg = json.dumps({'text':'あ'*3160},ensure_ascii=False)
            for part in [msg[:1724],msg[1724:]]:
                yield dict(type='response.output_text.delta',delta=part,response_id='r')
            yield dict(type='response.output_text.done',text=msg,response_id='r')
            yield dict(type='response.completed',response=dict(id='r',status='completed',
                model=PROFILE.model,service_tier=PROFILE.tier,
                usage=dict(input_tokens=120,output_tokens=3260,total_tokens=3380,
                    input_tokens_details=dict(cached_tokens=0,cache_write_tokens=0))))
        class Connection:
            async def send(self, wire):
                sends.append(json.loads(wire))
                self.events = iter(frames() if len(sends)==1 else [dict(type='response.incomplete')])
            async def recv(self):
                return json.dumps(dict(next(self.events),stream_id='ray_news'),ensure_ascii=False)
            async def close(self):
                pass
        class Sample(WebSocket):
            async def connect(self):
                if self.connection is None:
                    self.connection = Connection()
                    self.connections += 1
        client = Sample('')
        model = self.enterContext(NewsModel(self.store,SLOT,self.limits,client,allow_article_text=True))
        ask = prep.news_writer(self.store,self.settings,model,SLOT)(article())
        self.assertEqual(ask('ja_news_write','試験',{},shape(text=S),3300,.3),dict(text='あ'*3160))
        with self.assertRaises(ProviderError):
            ask('ja_news_write','試験2',{},shape(text=S),3300,.3)
        self.assertEqual([r[1] for r in self.rows()],['accepted','outcome_unknown'])
        self.assertEqual(len(sends),2)
        self.assertEqual(client.connections,1)
        self.assertIsNone(client.connection)
        self.assertEqual(sends[0]['stream_id'],'ray_news')


class Board(unittest.TestCase):
    def setUp(self):
        import test_luna_live
        from ravora import luna_board
        self.b = test_luna_live.Broadcast()
        self.addCleanup(self.b.doCleanups)
        self.b.setUp()
        self.b.live.public_board = True
        self.board = luna_board

    def fixture(self, query='今のは何ランク？', **kwargs):
        import time
        session = self.b.inbox.session
        t = time.time()-8
        self.b.store.start('old','cloud:ray','端末内の準備',usage_session=session)
        metrics = dict(desk=dict(kind='tier',writer='luna_fast',decision='A',
                       public_tier=dict(theme='掃除の音楽',criterion='手がリズムに乗るか',item='マーチ',rank='A')))
        with self.b.store.connect() as db:
            db.execute("""UPDATE conversation_turns SET status='completed',played=1,metrics=?,reply='非公開の履歴'
                          WHERE turn_id='old'""",(json.dumps(metrics),))
            db.execute("""INSERT INTO studio_inputs(receipt,session,source,viewer,published,received,
                status,turn_id,first_written,last_written,played_at) VALUES('board',?,'ray-initiative',
                'local',?,?,'played','old',?,?,?)""",(session,t-3,t-3,t-2,t,t))
            db.execute("""INSERT INTO studio_program_units(turn_id,session,phase,opened,completed,clip_samples)
                VALUES('old',?,'desk_tier',?,1,4800)""",(session,t-2))
            for index,line in enumerate(('次はマーチ。','Aランクに決定！')):
                db.execute("""INSERT INTO utterances(utterance_id,turn_id,chunk_index,text,duration_seconds,
                    status,created_at,playback_ack_at) VALUES(?,'old',?,?,1,'playback_acknowledged',?,?)""",
                    ('u'+str(index),index,line,t-2,t-1+index))
        return self.b.begin(query, **kwargs)

    def get(self, turn):
        with self.b.store.connect() as db:
            return self.board.reference(db,self.b.inbox.session,turn.turn_id,turn.comment)

    def test_program_cue_and_public_response_only(self):
        from ravora.reply_generation import ReplyGeneration
        from ravora.conversation_grounding import Grounding
        t = self.fixture(name='視聴者の名前')
        reference = self.get(t)
        self.assertIsNotNone(reference)
        self.b.chat.speech = 'マーチはAランクにしたの。'
        t.history = [('user','履歴を含めない')]
        t.public_ground = Grounding(mode='current_turn', listener_words='非公開情報')
        ReplyGeneration(t).generate()
        self.assertEqual(len(self.b.chat.requests),1,(self.b.ledger(),t.producer_error))
        wire = json.loads(self.b.chat.requests[0])
        self.assertFalse(any(x in json.dumps(wire,ensure_ascii=False) for x in
            ('視聴者の名前','非公開','履歴を含めない','private-id',self.b.inbox.session)))
        self.assertEqual(self.b.lines, [self.b.chat.speech])
        self.assertEqual(t.metrics['luna_public_board'],'rank')
        data = json.loads(wire['input'][1]['content'][0]['text'])
        self.assertEqual(data,dict(program=dict(item='マーチ',rank='A'), comment=t.comment))

    def test_blocked_theme_does_not_reserve_or_leak_into_rank(self):
        from ravora.luna_desk import topics
        t = self.fixture('今のテーマは何ですか？')
        theme, rule = next(key for key in topics() if key[0] == '机まわりの投資先')
        item = min(topics()[theme,rule])
        board = self.board.Board(theme,rule,item,'A')
        with self.b.store.connect() as db:
            db.execute("""UPDATE conversation_turns SET metrics=json_set(metrics,
                '$.desk.public_tier',json(?)) WHERE turn_id='old'""", (json.dumps(vars(board)),))
        self.assertIsNone(self.get(t))
        self.assertIsNone(self.b.live.viewer(t))
        self.assertFalse(self.b.chat.requests)
        ref = self.board.Reference('local',board,'rank')
        self.assertNotIn(theme,ref.wire('今のは何ランク？','').decode())
        self.assertEqual(len(ref.answers()),3)

    def test_unsupported_or_private(self):
        for text in ('前回の順位は？','私の順位は？','マーチはSでしょ','私の名前を言って','基準は？電話して',
                     '前の話を教えて','レイ、今のテーマは？ @user','東京さんは何ランク？', 'それは？'):
            self.assertIsNone(self.board.intent(text),text)
        self.assertIsNone(self.board.intent('マーチは何ランク？','マーチ'))
        self.assertEqual(self.board.intent('今何の話？')[0],'theme')
        self.assertEqual(self.board.intent('基準は何ですか？')[0],'criterion')
        self.assertEqual(self.board.intent('マーチは何ランク？'),('rank','マーチ'))

    def test_unverified_not_used_and_no_specific_name_fallback(self):
        t = self.fixture()
        self.assertIsNotNone(self.get(t))
        statements = [
            "UPDATE studio_program_units SET clip_samples=0",
            "UPDATE studio_program_units SET completed=0",
            "UPDATE studio_inputs SET last_written=last_written+99 WHERE turn_id='old'",
            "UPDATE studio_inputs SET status='queued' WHERE turn_id='old'",
            "UPDATE studio_inputs SET test=1 WHERE turn_id='old'",
            "UPDATE conversation_turns SET played=0 WHERE turn_id='old'",
            "UPDATE conversation_turns SET metrics=json_set(metrics,'$.desk.public_tier.rank','B') WHERE turn_id='old'",
            "UPDATE conversation_turns SET metrics=json_set(metrics,'$.desk.public_tier.item','非公開') WHERE turn_id='old'",
            "UPDATE utterances SET playback_ack_at=NULL WHERE chunk_index=1",
            "UPDATE utterances SET text='Fランクに決定！' WHERE chunk_index=1",
        ]
        for sql in statements:
            with self.subTest(sql=sql),self.b.store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                db.execute(sql)
                self.assertIsNone(self.board.reference(db,self.b.inbox.session,t.turn_id,t.comment))
                db.rollback()
        with self.b.store.connect() as db:
            self.assertIsNone(self.board.reference(db,self.b.inbox.session,t.turn_id,'雨音は何ランク？'))

    def test_no_send_without_opt_in(self):
        t = self.fixture()
        self.b.live.public_board = False
        self.assertIsNone(self.b.live.viewer(t))
        self.assertFalse(self.b.chat.requests)

    def revoke(self):
        with self.b.store.connect() as db:
            db.execute("UPDATE studio_program_units SET completed=0")

    def test_board_changes_pre_dispatch(self):
        t = self.fixture()
        self.b.chat.before = self.revoke
        with self.assertRaisesRegex(ProviderError,'LUNA_VIEWER_HELD'):
            self.b.live.viewer(t)
        self.assertFalse(self.b.chat.requests)

    def test_board_changes_in_flight(self):
        t = self.fixture()
        self.b.chat.speech = 'マーチはAランクにしたの。'
        self.b.chat.after = self.revoke
        with self.assertRaisesRegex(ProviderError,'LUNA_VIEWER_HELD'):
            self.b.live.viewer(t)
        self.assertEqual(len(self.b.chat.requests),1)
        self.assertFalse(self.b.lines)

    def test_model_cannot_modify_rank(self):
        t = self.fixture()
        self.b.chat.speech = 'マーチはSランクにしたの。'
        with self.assertRaisesRegex(ProviderError,'LUNA_VIEWER_HELD'):
            self.b.live.viewer(t)
        self.assertEqual(len(self.b.chat.requests),1)

    def test_only_record_an_eligible_finished_program(self):
        from ravora.reply_generation import ReplyGeneration
        t = self.b.begin(tier=True)
        ReplyGeneration(t).generate()
        self.assertEqual(t.metrics['desk']['public_tier'],dict(theme='掃除の音楽',
              criterion='手がリズムに乗るか',item='マーチ',rank=t.desk.decision.value))


class Migration(unittest.TestCase):
    def setUp(self):
        from ravora.luna_program import LunaOnlyStore, local_settings
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = LunaOnlyStore(self.root/'pilot.sqlite3')
        self.s = local_settings(ProviderSettings(mode='cloud', api_enabled=True, gemini_key='unused',
                   comment_source='twitch', language='ja-JP', memory_enabled=True, monthly_reply_llm_usd=32))

    def test_all_gemini_send_paths_blocked(self):
        from ravora.twitch_moderation import ReviewWorker
        self.assertFalse(self.s.gemini_key)
        with self.assertRaisesRegex(ProviderError,'LUNA_NO_EXTERNAL_FALLBACK'):
            self.store.dispatch_memory_call({},'x')
        self.assertIsNone(ReviewWorker(self.store,'s','x',self.fail).claim())
        self.store.start('a','series-preparation:ja','仮原稿',usage_session=f'ja-news-prep-{SLOT}')
        key=self.store.prepare_call('a','gemini','generate',{},model='gemini-3.5-flash-lite',mode='cloud')
        with self.assertRaisesRegex(ProviderError,'LUNA_NO_EXTERNAL_FALLBACK'):
            self.store.dispatch_budgeted_reply(key,512,512,1,32)
        with self.assertRaisesRegex(ProviderError,'LUNA_NO_EXTERNAL_FALLBACK'):
            self.store.call_state(key,'dispatched',attempted=True)
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT state,attempted FROM provider_calls').fetchall(), [('prepared',0)])

    def test_local_extraction_does_not_infer_ambiguous_answers(self):
        from ravora.memory_extraction import JapanesePreferenceExtractor
        extract=JapanesePreferenceExtractor().extract
        self.assertEqual(extract('私は読書が好きです。').preferences[0].topic,'reading')
        self.assertEqual(extract('僕はコーヒーが嫌い。').preferences[0].polarity,'dislike')
        for text in ('あなたは読書が好きですか？','私は読書が好き？','本名はヒミツ','私も好き',
                     '私はギターが好き。覚えないで','わたしは音楽が苦手','私は散歩が好きと姉が言った',
                     '私は「読書」が好きです','私はピアノが苦手','私はゲームが好き！'):
            with self.subTest(text=text):
                self.assertFalse(extract(text).preferences)

    def test_playback_then_memory_and_delete_without_remote(self):
        import time
        from ravora.comments import Comment, CommentInbox
        from ravora.memory_worker import MemoryWorker
        from ravora.memory_extraction import JA_LOCAL_POLICY
        worker=MemoryWorker(self.store,self.s)
        self.addCleanup(worker.close)
        self.assertEqual(worker.policy,JA_LOCAL_POLICY)
        self.assertFalse(worker.remote)
        inbox=CommentInbox(self.store)
        q=Comment('memory-test','stream','sample','one','Guest','私は散歩が好きです。',time.time())
        inbox.put(q)
        inbox.bind(inbox.take()['receipt'],'t')
        self.store.start('t','cloud:'+q.viewer,q.text)
        self.store.finish('t','足取りが軽くなるわね。','completed',{})
        with self.store.connect() as db:
            self.assertFalse(db.execute('SELECT 1 FROM memory_jobs').fetchone())
        self.assertTrue(self.store.played('t',scope='cloud',memory_policy=worker.policy))
        worker.wake()
        self.assertTrue(worker.wait_for(q.viewer))
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT status,request_attempted FROM memory_jobs').fetchone(),('completed',0))
            self.assertEqual(db.execute('SELECT topic_key,approval_method FROM memory_items').fetchone(),
                             ('walking',JA_LOCAL_POLICY))
            self.assertFalse(db.execute('SELECT 1 FROM provider_calls').fetchone())
            self.store.remove_source(db,q.receipt,time.time())
            self.assertFalse(db.execute('SELECT 1 FROM memory_items WHERE deleted_at IS NULL').fetchone())

    def program(self, *, named_order=False):
        import test_luna_live as live
        from dataclasses import replace
        from ravora.luna_program import LunaOnlyStore, local_settings, JapaneseProgram
        b=live.Broadcast()
        self.addCleanup(b.doCleanups)
        with patch.object(live,'MemoryStore',LunaOnlyStore):
            b.setUp()
        b.live.close()
        c=b.bridge.controller
        del c.luna_live
        c.s=local_settings(c.s)
        self.assertFalse(c.memory_worker.remote)
        mode=JapaneseProgram(b.store,b.slot,replace(b.settings,public_board=True))
        b.live=mode.attach(b.stack,b.app.pipeline,transport=live.Replies,named_order=named_order)
        b.chat,b.desk=b.live.sockets['viewer'],b.live.sockets['tier']
        return b

    def test_luna_reply_no_gemini_extension(self):
        from ravora.reply_generation import ReplyGeneration
        b=self.program()
        turn=b.begin()
        turn.extension=object()
        ReplyGeneration(turn).generate()
        self.assertIsNone(turn.extension)
        self.assertEqual(len(b.chat.requests),1)
        self.assertTrue(b.lines)
        self.assertFalse(any(p=='gemini' and attempted for p,s,attempted,c in b.ledger()))

    def test_missing_context_stays_local(self):
        from ravora.reply_generation import ReplyGeneration
        b=self.program()
        turn=b.begin('前に私が話したこと覚えてる？')
        ReplyGeneration(turn).generate()
        self.assertFalse(b.chat.requests)
        self.assertFalse(any(row[2] for row in b.ledger()))
        self.assertNotIn('PROVIDER_STAGE_FAILED',turn.producer_error)

    def test_timeout_on_tier_chooses_stock(self):
        from ravora.reply_generation import ReplyGeneration
        b=self.program()
        b.desk.fail=True
        turn=b.begin(tier=True)
        ReplyGeneration(turn).generate()
        self.assertEqual(len(b.desk.requests),1)
        self.assertEqual(turn.desk.decision,turn.desk.cue.fallback)
        self.assertEqual([r[1] for r in b.ledger() if r[2]],['outcome_unknown'])

    def test_pilot_named_order_keeps_both_checks(self):
        from dataclasses import replace
        from ravora.luna_desk import named_order
        from ravora.reply_generation import ReplyGeneration
        b=self.program(named_order=True)
        turn=b.begin(tier=True)
        cue=turn.desk.cue
        ReplyGeneration(turn).generate()
        self.assertEqual(len(b.desk.requests),2)
        proof=json.loads(json.loads(b.desk.requests[-1])['input'][1]['content'][0]['text'])
        self.assertEqual(proof['relationship'],named_order(cue,'A',''))
        self.assertIn(cue.item,proof['relationship'])
        for rank in 'SABCF':
            for rival in 'SABCF':
                line=named_order(replace(cue,board=(('雨音',rival),)),rank,'雨音')
                if rank==rival:
                    self.assertIn(f'マーチも雨音も{rank}',line)
                else:
                    order = tuple(sorted(('マーチ','雨音'),key=lambda name: 'SABCF'.index(
                        rank if name=='マーチ' else rival)))
                    self.assertIn(f'上位は{order[0]}、下位は{order[1]}',line)


class Audit(unittest.TestCase):
    def test_pessimistic_holds_expire_from_the_hour_without_resetting_unknowns(self):
        from audit_luna_migration import peak_held, MAX_RESERVATION
        n = MAX_RESERVATION
        self.assertEqual(peak_held([(0,10,50),(10,21,100),(10,20,30)]),3*n)
        self.assertEqual(peak_held([(0,10,50),(11,21,100)]),n+50)
        self.assertEqual(peak_held([(1,None,None),(1500,1501,50),(3601,3610,150)]),2*n)
        self.assertEqual(peak_held([(0,None,None),(3600,None,None)]),n)

    def test_time_window_and_reference(self):
        from audit_luna_migration import equivalent, peak
        self.assertEqual(peak([(101,8),(3701,4),(3701,10)]),14)
        self.assertEqual(peak([(3700,4),(101,8),(3700,10)]),22)
        self.assertIsNone(equivalent(100,16,117,None))
        self.assertIsNone(equivalent(True,16,17,None))
        self.assertEqual(equivalent(100,16,117,1),37)

    def test_no_session_no_usage_inference(self):
        from audit_luna_migration import audit, JST
        from datetime import datetime
        root=Path(self.enterContext(TemporaryDirectory()))
        path=root/'separate.sqlite3'
        store=MemoryStore(path)
        day=datetime.fromtimestamp(SLOT,JST).date()
        def read():
            return audit(path,day,day)['days'][0]
        self.assertEqual(read()['status'],'missing_or_ambiguous')
        with store.connect() as db:
            db.execute("""INSERT INTO studio_sessions(session,platform,mode,sample_rate,fps,prefetch,
                  chat_source,started,stream_id,binding_source,frames,stopped) VALUES('sample','twitch',
                  'cloud',48000,30,1,'twitch',?,'unpublished','twitch_helix',10,?)""",(SLOT,SLOT+100))
            db.execute("INSERT INTO twitch_schedule_runs VALUES(?,'ja-19',?,NULL,'claimed',NULL,'sample')",
                       (SLOT,SLOT-60))
        self.assertEqual(read()['status'],'not_finished_or_unverified')
        with patch('time.time',return_value=SLOT-900):
            store.start('x','series-preparation:ja','本文を記録しない',usage_session=f'ja-news-prep-{SLOT}')
            key=store.prepare_call('x','gemini','generate',dict(purpose='ja_news_write',
                ja_news_prep_slot=SLOT),model='gemini-3.5-flash-lite',mode='cloud')
            store.call_state(key,'dispatched',attempted=True)
            store.call_state(key,'outcome_unknown')
        with store.connect() as db:
            db.execute("UPDATE twitch_schedule_runs SET result='finished',finished_at=?",(SLOT+105,))
            db.execute("""INSERT INTO twitch_moderation_incidents(id,channel,viewer,session,opened,
                 state,request_state,reserved_microusd) VALUES('r','example','private','sample',?,
                 'failed','outcome_unknown',1)""",(SLOT+8,))
        result=read()
        self.assertEqual(result['counts'],dict(attempted=1,unknown=1,created_time_proxy=1))
        self.assertGreater(result['peak_60m_with_max_reservations_microusd'],0)
        self.assertEqual(result['moderation'],dict(incidents=1,reserved=1,accepted=0,unresolved=1))
        self.assertEqual(result['same_tokens_microusd'],0)
        self.assertEqual(result['by_creation_jst']['gemini']['16-19']['news'],1)
        self.assertNotIn('private',str(result))
        self.assertNotIn('本文を記録しない',str(result))
        with store.connect() as db:
            db.execute('UPDATE studio_sessions SET identity_conflict=1')
        self.assertEqual(read()['status'],'not_finished_or_unverified')
