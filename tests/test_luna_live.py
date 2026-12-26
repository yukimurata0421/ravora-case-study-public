"""定時配信と同じ選定・予算・原稿生成入口。ネットワーク、音声、送出は使わない。"""
from contextlib import ExitStack
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from ravora import luna_budget, luna_live
from ravora.comments import Comment
from ravora.conversation import ConversationBridge, MemoryStore, _SpeechTurn
from ravora.desk_decision import Cue, Decision, DeskTurn
from ravora.desk_show import DeskOpening
from ravora.input_pipeline import InputPipeline
from ravora.luna_viewer import viewer_request
from ravora.providers import GeminiText
from ravora.reply_generation import ReplyGeneration
from ravora.safety import TurnFence
from ravora.settings import ProviderSettings
from ravora.studio_observations import StudioObservations
from ravora.studio_report import usage
from ravora.twitch_banter import mode_for
from ravora.twitch_schedule import Slot
from ravora.twitch_voice import profile_live_turn


class NoNetwork:
    def open(self, *args, **kw):
        raise AssertionError('NO_NETWORK')


class Replies:
    def __init__(self, unused):
        self.opened = False
        self.requests = []
        self.fail = False
        self.speech = '私は山が好きなの。木もれ日がきれいでしょう。'
        self.before = self.after = None

    async def connect(self):
        self.opened = True

    async def close(self):
        self.opened = False

    async def generate(self, wire, profile, usage, reserve):
        if self.before:
            self.before()
        reserve(len(wire)+20,profile.output_limit,1)
        self.requests.append(wire)
        if self.fail:
            raise TimeoutError
        obj = json.loads(wire)
        if profile.output_limit==400:
            answer = dict(public_output=dict(speech=self.speech,expression='joy',motion='nod'))
        else:
            value = json.loads(obj['input'][1]['content'][0]['text'])
            if 'draft' in value:
                answer = dict(verdict='ok',issue='',before='',after='',extra='',question='')
            else:
                answer = dict(rank='A',peer='',before='床に合わせて、手がさっと動くの。はっきりした拍がいいわね。',
                              after='速い曲なら勢いよく進めて、ゆっくりなら隅まで拭けそう。',question='')
        if self.after:
            self.after()
        usage.update(response_model=profile.model, service_tier=profile.tier,input_tokens=800,
                     cached_input_tokens=0,cache_write_tokens=0,cache_write_reported=True,output_tokens=75,
                     total_tokens=875,thought_tokens=0,rpc_attempts=1)
        usage['cost_nanousd'] = profile.price(usage)
        yield json.dumps(answer,ensure_ascii=False)


import importlib.util
@unittest.skipUnless(importlib.util.find_spec('av') and importlib.util.find_spec('numpy'), 'Media integration')
class Broadcast(unittest.TestCase):
    def setUp(self):
        if not (importlib.util.find_spec('av') and importlib.util.find_spec('numpy')):
            self.skipTest('Media integration')
        self.path = Path(self.enterContext(TemporaryDirectory()))
        self.stack = self.enterContext(ExitStack())
        self.s = s = ProviderSettings(mode='cloud',api_enabled=True,gemini_model='gemini-3.5-flash-lite',
            language='ja-JP',comment_source='twitch',twitch_recall_mode='session',character_enabled=True,
            character_initiative_enabled=True,memory_enabled=True,memory_api_enabled=False,
            monthly_reply_llm_usd=32,max_chunks=8)
        self.store = MemoryStore(self.path/'test.sqlite3')
        self.store.scheduled_budget = True
        self.text = GeminiText(s,NoNetwork())
        speech = SimpleNamespace(local=True, voice='ja-test')
        self.bridge = ConversationBridge(s,self.store,self.path,TurnFence(),threading.RLock(),
                                         providers=(self.text,None,speech))
        self.app = SimpleNamespace(reply_profiles={'ja':(s,self.text,speech),'en':(s,self.text,speech)},
                                   initiative_language='ja',pipeline=InputPipeline(s,self.store,self.bridge,[]))
        # 一時DBの片付けより先に、返信時に起動する記憶ワーカーを終了する。
        self.addCleanup(self.app.pipeline.close)
        self.app.pipeline.upcoming_desk = True
        self.inbox = self.app.pipeline.inbox
        self.session = StudioObservations(self.inbox,'twitch',True,'twitch','12345678','twitch_helix',
                                          sample_rate=48000,fps=30)
        self.addCleanup(self.session.close,0,'closed')
        self.slot = Slot(int(time.time())-100,'ja-19')
        self.config = self.path/'luna.json'
        self.options = dict(key_file=str(self.path/'secret'),tier=True,viewer=True,total_microusd=5_000_000,
                            day_microusd=1_500_000,hour_microusd=250_000)
        self.config.write_text(json.dumps(self.options))
        self.settings = luna_live.Settings.read(self.config)
        self.live = luna_live.LiveLuna(self.store,self.inbox.session,self.slot,self.settings,None,transport=Replies)
        self.addCleanup(self.live.close)
        self.bridge.controller.luna_live = self.live
        self.chat = self.live.sockets['viewer']
        self.desk = self.live.sockets['tier']
        self.events = []

    def begin(self,text='海と山ならどっちにする？',*,tier=False,owner='1234',name='Guest',parent=None):
        opening = None
        if tier:
            cue = Cue('tier','マーチ','次はマーチ。',tuple('SABCF'),Decision('A',('歩く速さが心地よいね。','拍が聞き取りやすいの。')),
                      theme='掃除の音楽',rule='手がリズムに乗るか',ask_listener=False)
            opening = DeskOpening('human_emotions',desk_turn=DeskTurn(cue))
            text = opening.message
            post = Comment('ray-initiative',self.inbox.session,'auto','ray','Ray',text,time.time())
            row = self.inbox.claim_idle_initiative(post)
        else:
            post = Comment('twitch','12345678','private-id',owner,name,text,time.time(),reply_parent=parent)
            self.assertEqual('queued',self.inbox.put(post))
            row = self.inbox.take()
        self.assertIsNotNone(row)
        self.assertTrue(self.inbox.bind(post.receipt,'turn',prefetched=not tier))
        profile_live_turn(self.app,self.bridge,row,'ja')
        c = self.bridge.controller
        c.initiative_audio_limit = 30
        turn = _SpeechTurn(c,row['comment'],row['viewer'],'turn',self.events.append,threading.Event(),opening)
        self.assertTrue(turn.begin())
        turn.load_history()
        turn.select_memories()
        turn.extension = None
        turn.original_pieces = []
        turn.viewer_tone = mode_for(text)
        self.lines = []
        turn.put = lambda value: self.lines.append(value.speech) if value else None
        self.post = post
        return turn

    def ledger(self):
        with self.store.connect() as db:
            return db.execute("""SELECT provider,state,attempted,code FROM provider_calls
                                  WHERE provider IN ('openai','gemini') ORDER BY prepared""").fetchall()

    def usage(self):
        with self.store.connect() as db:
            db.row_factory = sqlite3.Row
            return usage(db,json.dumps([self.inbox.session]))

    def test_public_viewer_passes_only_the_text_and_defers_history(self):
        turn = self.begin()
        ReplyGeneration(turn).generate()
        self.assertEqual(self.ledger(),[('gemini','held',0,'LUNA_VIEWER_REPLY'),('openai','accepted',1,None)],
                         (turn.producer_error,turn.metrics))
        self.assertEqual(self.chat.requests,[viewer_request(turn.comment)])
        self.assertEqual(len(self.lines),1)
        self.assertIn(self.chat.speech,self.lines[0])
        self.assertEqual(turn.metrics['tts_route']['language'],'ja')
        with self.store.connect() as db:
            self.assertEqual(luna_budget.usage(db,time.time())['hour'],235)
            self.assertEqual(db.execute('SELECT played FROM conversation_turns').fetchone(),(0,))
        report = self.usage()
        self.assertEqual(report['estimated_usd'],.000235)
        self.assertEqual(report['by_operation'][0]['operation'],'viewer_reply')
        self.assertEqual(len(report['by_operation']),1)

    def test_autoplay_lead_then_draft_then_proof(self):
        turn = self.begin(tier=True)
        self.desk.before = lambda: self.assertEqual(self.lines,['次はマーチ。'])
        ReplyGeneration(turn).generate()
        self.assertEqual(len(self.desk.requests),2,(turn.producer_error,turn.metrics,self.ledger()))
        self.assertEqual(turn.metrics['desk']['source'],'model',turn.metrics['desk'])
        self.assertEqual(turn.metrics['provider_requests'],2)
        self.assertEqual(len(self.lines),turn.desk.chunks)
        self.assertEqual(self.ledger(),[('openai','accepted',1,None)]*2)
        report = self.usage()
        self.assertEqual(report['attempts'],2)
        self.assertEqual([r['retries'] for r in report['by_operation']],[0,0])
        self.assertEqual(report['estimated_usd'],.000470)

    def profile_store(self):
        # 開発版は同一DB。配信版は本番と同じ履歴DBを一時領域に作って照合する。
        from ravora.database import Database, MIGRATIONS, SCHEMA_VERSION
        from ravora.llm.ledger import japanese_history
        if SCHEMA_VERSION == 40:
            Database(self.path/'ja-features/speech.sqlite3',migrations=MIGRATIONS.with_name('feature_migrations'))
            self.store.news_history = japanese_history(Database.existing(self.store.path,readonly=False))
            return self.store.news_history
        return self.store

    def test_common_profile_reaches_public_viewer(self):
        from ravora.ray_speech import choose
        with self.profile_store().connect() as db:
            db.execute("UPDATE ray_speech_profile SET register='polite'")
            plan = choose(db)
        turn = self.begin()
        ReplyGeneration(turn).generate()
        self.assertEqual(self.chat.requests,[viewer_request(turn.comment,speech_choice=plan)])
        self.assertNotEqual(self.chat.requests,[viewer_request(turn.comment)])
        self.assertEqual(len(self.lines),1)

    def test_common_profile_reaches_tier_draft(self):
        with self.profile_store().connect() as db:
            db.execute("UPDATE ray_speech_profile SET register='polite'")
        turn = self.begin(tier=True)
        ReplyGeneration(turn).generate()
        self.assertEqual(len(self.desk.requests),2)
        body = json.loads(self.desk.requests[0])
        cue = json.loads(body['input'][1]['content'][0]['text'])
        self.assertIn('ですます調を中心',cue['tone'])
        self.assertEqual(turn.metrics['desk']['source'],'model')

    def test_hourly_cap_stops_the_real_dispatch(self):
        self.live.limits = replace(self.live.limits,hour=1)
        turn = self.begin(tier=True)
        ReplyGeneration(turn).generate()
        self.assertEqual(self.desk.requests,[])
        self.assertEqual(self.ledger(),[('openai','cancelled_before_send',0,'LOCAL_LUNA_HOUR_LIMIT')])
        self.assertEqual(turn.desk.decision,turn.desk.cue.fallback)
        self.assertEqual(self.usage()['by_operation'][0]['budget_blocked'],1)

    def test_viewer_cannot_switch_provider_to_exceed_the_hour(self):
        self.live.limits = replace(self.live.limits,hour=1)
        turn = self.begin()
        ReplyGeneration(turn).generate()
        self.assertFalse(self.chat.requests)
        self.assertEqual(self.lines,[])
        self.assertEqual(self.ledger(),[('gemini','held',0,'LUNA_VIEWER_HELD'),
                         ('openai','cancelled_before_send',0,'LOCAL_LUNA_HOUR_LIMIT')])

    def test_first_turn_comparison_does_not_override_recall(self):
        turn = self.begin('前に私が好きだと言ったのは海と山のどっち？')
        self.assertFalse(self.live.standalone_choice(turn))
        self.assertIsNone(self.live.viewer(turn))

    def test_ordinary_past_history_and_followups_stay_local_to_the_original_route(self):
        turn = self.begin('好きな音は？')
        turn.ram_rows = ('private',)
        self.assertIsNone(self.live.viewer(turn))
        turn.ram_rows = ()
        turn.generation_decision['recent'] = [('user','private')]
        self.assertIsNone(self.live.viewer(turn))
        self.assertEqual(self.ledger(),[])

    def test_outcome_unknown_is_never_replayed(self):
        self.chat.fail = True
        turn = self.begin()
        ReplyGeneration(turn).generate()
        self.assertEqual(self.lines,[])
        self.assertEqual(len(self.chat.requests),1)
        self.assertEqual(self.ledger(),[('gemini','held',0,'LUNA_VIEWER_HELD'),('openai','outcome_unknown',1,'TimeoutError')])
        self.assertEqual(turn.producer_error,['LUNA_VIEWER_HELD'])
        self.assertEqual(self.usage()['unpriced_calls'],1)
        self.assertEqual(self.usage()['by_operation'][0]['outcome_unknown'],1)

    def test_remove_on_dispatch(self):
        turn = self.begin()
        self.chat.before = lambda: self.inbox.remove('twitch',self.post.stream_id,self.post.message_id)
        with self.assertRaisesRegex(luna_live.ProviderError,'LUNA_VIEWER_HELD'):
            self.live.viewer(turn)
        self.assertFalse(self.chat.requests)
        self.assertEqual(self.ledger(),[('openai','cancelled_before_send',0,'INVALID_LUNA_RESERVATION')])

    def test_opt_out_between_selection_and_send(self):
        turn = self.begin()
        def opt_out():
            self.inbox.put(Comment('twitch',self.post.stream_id,'v2','1234','Guest','!ray-off',time.time()))
        self.chat.before = opt_out
        with self.assertRaisesRegex(luna_live.ProviderError,'LUNA_VIEWER_HELD'):
            self.live.viewer(turn)
        self.assertFalse(self.chat.requests)
        self.assertEqual(self.ledger()[0][2],0)

    def test_remove_during_generation(self):
        turn = self.begin()
        self.chat.after = lambda: self.inbox.remove('twitch',self.post.stream_id,self.post.message_id)
        ReplyGeneration(turn).generate()
        self.assertFalse(self.lines)
        self.assertEqual(len(self.chat.requests),1)
        self.assertEqual(turn.producer_error,['LUNA_VIEWER_HELD'])

    def test_no_send_on_unverified_source(self):
        turn = self.begin()
        for sql in ("UPDATE studio_inputs SET test=1", "UPDATE studio_inputs SET reply_kind='group'",
                    "UPDATE studio_sessions SET identity_conflict=1","UPDATE studio_sessions SET stopped=2",
                    "UPDATE source_events SET is_deleted=1","UPDATE comment_inbox SET expires=0",
                    "UPDATE studio_sessions SET binding_source=NULL","UPDATE comment_inbox SET display_name='海'",
                    "UPDATE chat_candidates SET reply_parent='thread'","UPDATE source_events SET text='別の本文'"):
            with self.subTest(sql=sql), self.store.connect() as db:
                # 一時DBの観測ワーカーと競合するときは更新権を取得してから条件を変える。
                db.execute('BEGIN IMMEDIATE')
                db.execute(sql)
                self.assertFalse(luna_live.public_source(db,self.store,self.inbox.session,turn,viewer=True))
                db.rollback()
        self.assertFalse(self.chat.requests)

    def test_bad_output_cannot_be_spoken(self):
        turn = self.begin()
        self.chat.speech = '私の答えは山だ。'
        ReplyGeneration(turn).generate()
        self.assertEqual(self.lines,[])
        self.assertEqual(turn.producer_error,['LUNA_VIEWER_HELD'])

    def test_not_enabled_for_unrelated_sessions(self):
        with patch.object(luna_live,'load_key',side_effect=AssertionError) as read:
            for slot in (None,replace(self.slot,arm='en-11')):
                luna_live.attach(self.stack,self.app.pipeline,slot,self.config)
            self.store.scheduled_budget = False
            luna_live.attach(self.stack,self.app.pipeline,self.slot,self.config)
            read.assert_not_called()

    def test_attach_cold_start_and_close_only_the_two_owned_connections(self):
        del self.bridge.controller.luna_live
        with ExitStack() as stack, patch.object(luna_live,'load_key',return_value=None), patch.object(luna_live,'WebSocket',Replies):
            luna_live.attach(stack,self.app.pipeline,self.slot,self.config)
            service = self.bridge.controller.luna_live
            for future in service.warm.values():
                future.result(timeout=2)
            self.assertEqual(set(service.sockets),{'viewer','tier'})
            self.assertTrue(all(ws.opened and not ws.requests for ws in service.sockets.values()))
        self.assertFalse(service.worker.is_alive())
        self.assertFalse(any(ws.opened for ws in service.sockets.values()))

    def test_malformed_config(self):
        for changes in ({'tier':1},{'viewer':'yes'},{'day_microusd':1.5},{'hour_microusd':250001},
                        {'key_file':'relative'},{'total_microusd':-1},{'total_microusd':10000001}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.config.write_text(json.dumps(self.options|changes))
                luna_live.Settings.read(self.config)
