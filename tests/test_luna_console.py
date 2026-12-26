"""開発者コンソールの認識、Luna、合成をすべて端末内で代替して試す。"""
import importlib.util
import unittest
if not importlib.util.find_spec('av') or not importlib.util.find_spec('numpy') or not importlib.util.find_spec('requests'):
    raise unittest.SkipTest('Install the youtube-live extra for this integration test.')

import asyncio
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

from ravora import luna_budget
from ravora.conversation import MemoryStore
from ravora.database import MIGRATIONS
from ravora.developer_profile import console_store
from ravora.edge_grpc import EdgeClients
from ravora.fast_draft import FastDraft
from ravora.fast_voice import FastVoiceSession
from ravora.host_reply import HostReply
from ravora.llm.openai import voice
from ravora.providers import ProviderError
from ravora.settings import ProviderSettings, SettingsError
from ravora.voice_preset import apply_preset
from test_cohost_preview import ManualLocal
from test_host_pipeline import sound
from test_luna_full import Connection, answer
import test_voice_resume as resume


class Client(ManualLocal):
    generate = EdgeClients.generate


class ResumingClient(Client):
    transcribe_frames = resume.ScriptedClient.transcribe_frames

    def __init__(self, luna, first, rest):
        super().__init__()
        self.luna = luna
        self.samples = []
        self.final = asyncio.Event()
        self.transcripts = [first,rest]


class Voice(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.network = self.enterContext(patch('socket.socket.connect',side_effect=AssertionError('NETWORK')))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = MemoryStore(self.root/'dev.sqlite3')
        self.limits = luna_budget.Limits(100_000)
        self.luna = voice.Voice(None,self.limits,transport=Connection)
        self.ws = self.luna.ws
        self.addAsyncCleanup(self.luna.close)
        self.cfg = ProviderSettings(mode='cloud',voice_profile='fast_streaming',api_enabled=True,
            stt_api_enabled=True, memory_enabled=False, monthly_reply_llm_usd=1,
            voice_speculative=True, voice_local_overlap=True, voice_cohost_preview=True,
            voice_input_language='ja-JP',character_enabled=True)
        self.db = console_store(self.db.path,voice.settings_for_voice(self.cfg),'cloud',luna_limits=self.limits)

    def tearDown(self):
        self.network.assert_not_called()
        with self.db.connect() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM provider_calls WHERE provider='gemini'").fetchone())

    def calls(self):
        with self.db.connect() as db:
            return db.execute("""SELECT json_extract(summary,'$.purpose'),state,attempted
                FROM provider_calls WHERE provider='openai' ORDER BY rowid""").fetchall()

    def test_cloud_voice_never_opens_a_fresh_budget_or_migrates_an_older_ledger(self):
        settings = voice.settings_for_voice(self.cfg)
        with patch.dict('sys.modules',{'websockets.asyncio.client':None}):
            with self.assertRaisesRegex(SettingsError,'LUNA_WEBSOCKETS_UNAVAILABLE'):
                voice.settings_for_voice(self.cfg)
        path = self.root/'old.sqlite3'
        def opening(readonly):
            return console_store(path,settings,'cloud',luna_limits=self.limits,readonly=readonly)
        for readonly in (True,False):
            with self.assertRaises(FileNotFoundError):
                opening(readonly)
            self.assertFalse(path.exists())
        old = self.root/'old'
        old.mkdir()
        for f in MIGRATIONS.glob('[0-9][0-9][0-9]_*.sql'):
            if int(f.name[:3])<=40:
                (old/f.name).write_bytes(f.read_bytes())
        store = MemoryStore(path,migrations=old)
        before = path.read_bytes()
        for readonly in (True,False):
            with self.assertRaisesRegex(SettingsError,'LUNA_LEDGER_UPGRADE_REQUIRED'):
                opening(readonly)
            with store.connect() as db:
                self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0],40)
            self.assertEqual(path.read_bytes(),before)
        store.migrate(MIGRATIONS)
        self.assertTrue(opening(True).readonly)
        self.assertFalse(opening(False).scheduled_budget)
        with self.assertRaisesRegex(ValueError,'LUNA_VOICE_SETTINGS_MISMATCH'):
            console_store(path,replace(settings,gemini_key='fixture'),'cloud',luna_limits=self.limits)

    def test_console_rejects_both_legacy_dispatch_and_a_direct_state_change(self):
        path = self.root/'guard.sqlite3'
        source = MemoryStore(path)
        store = console_store(path,voice.settings_for_voice(self.cfg),'cloud',luna_limits=self.limits)
        self.assertTrue(store.luna_only)
        store.start('g','cloud:developer','test')
        with self.assertRaisesRegex(ProviderError,'INVALID_LUNA_VOICE_BINDING'):
            self.luna.prepare(source,'g','voice_reply')
        readonly = console_store(path,voice.settings_for_voice(self.cfg),'cloud',luna_limits=self.limits,readonly=True)
        with self.assertRaisesRegex(ProviderError,'INVALID_LUNA_VOICE_BINDING'):
            self.luna.prepare(readonly,'g','voice_reply')
        pending = self.luna.prepare(store,'g','voice_reply')
        with self.assertRaisesRegex(ProviderError,'LUNA_SOURCE_UNAVAILABLE'):
            self.luna.dispatch(source,pending,1000,voice.PROFILE.output_limit,1,1,lambda:True)
        key = store.prepare_call('g','gemini','generate',{},mode='cloud')
        with self.assertRaisesRegex(ProviderError,'LUNA_NO_EXTERNAL_FALLBACK'):
            store.dispatch_budgeted_reply(key,100,10,1,1)
        with self.assertRaisesRegex(ProviderError,'LUNA_NO_EXTERNAL_FALLBACK'):
            store.dispatch_memory_call(None,key)
        with self.assertRaisesRegex(ProviderError,'LUNA_NO_EXTERNAL_FALLBACK'):
            store.call_state(key,'dispatched',attempted=True)
        with store.connect() as db:
            self.assertEqual(db.execute('SELECT state,attempted FROM provider_calls WHERE id=?',(key,)).fetchone(),
                             ('prepared',0))

    def test_config_needs_explicit_permission_and_fixed_limits(self):
        config = dict(enabled=True,allow_current_text=True,hour_microusd=250000,
                      day_microusd=1500000,total_microusd=100000)
        def select(**overrides):
            return voice.selected(dict(developer_voice=dict(luna=config|overrides)),'cloud','fast_streaming')
        self.assertEqual(select(),self.limits)
        self.assertIsNone(voice.selected({},'cloud','fast_streaming'))
        for bad in (dict(hour_microusd=250001),dict(allow_current_text=1),dict(total_microusd=0)):
            with self.assertRaises((SettingsError,ValueError)):
                select(**bad)
        with self.assertRaises(SettingsError):
            voice.settings_for_voice(replace(self.cfg,monthly_reply_llm_usd=0))

    def test_prompt_and_form_match_all_delivery_and_acting_options(self):
        import json
        for acting in (True,False):
            for classify in (True,False):
                body = json.loads(voice.build('好きな色は何？','ja-JP',host=True,acting=acting,
                                              classify=classify,focus=True))
                fields = body['text']['format']['schema']['properties']
                prompt = body['input'][0]['content']
                self.assertEqual('acting' in fields,acting)
                self.assertEqual('actingは' in prompt,acting)
                self.assertEqual('delivery' in fields,classify)
                self.assertEqual('最後のdelivery' in prompt,classify)
                self.assertIn('Luna Fast',prompt)

    def test_private_data_omitted_and_one_socket_for_generation(self):
        edge = EdgeClients({},language='ja-JP',luna=self.luna)
        self.assertEqual(set(edge.endpoints),{'stt','tts'})
        with self.assertRaises(ProviderError):
            voice.build('住所は秘密です。','ja-JP',host=True,acting=True,classify=True,focus=True)

    def test_confirmed_resume_boundary_is_required(self):
        prefix, tail = '最初は青がよかったの。', 'そこだけ元に戻して。'
        opts = dict(host=True,acting=False,classify=True,focus=True,continuation=tail)
        with self.assertRaisesRegex(ValueError,'BAD_CONTINUATION'):
            voice.build(prefix,'ja-JP',**opts)
        body = json.loads(voice.build(prefix+' '+tail,'ja-JP',**opts))
        self.assertIn('よさそうね',body['input'][0]['content'])
        self.assertNotIn('よさそうだね',body['input'][0]['content'])
        self.assertEqual(json.loads(body['input'][1]['content'][0]['text']),
                         {'経緯':prefix,'続けて話した内容':tail})

    def test_draft_still_requires_the_same_history_grounding_and_output_form(self):
        from types import SimpleNamespace
        stub = SimpleNamespace(store=self.db,s=self.cfg,luna_continuation=lambda _: '')
        draft = FastDraft(stub,'test',None)
        text = '何色がいい？'
        reply = HostReply(None,120,kanon=True,focus=True,source=text)
        draft.options = dict(prompt='one',history=[],grounding='current')
        draft.luna_identity = voice.draft_identity(text,reply,'')
        other = dict(draft.options,prompt='two')
        self.assertTrue(draft.matches(text,reply,other))
        self.assertFalse(draft.matches(text,reply,dict(other,history=['previous'])))
        self.assertFalse(draft.matches(text,reply,dict(other,grounding='previous')))
        self.assertFalse(draft.matches(text,HostReply(None,120,kanon=False,focus=True,source=text),other))
        self.assertFalse(draft.matches(text+'待って。',reply,other))
        draft.discard()
        self.assertFalse(draft.matches(text,reply,other))

    async def test_send_and_settle_once(self):
        edge = EdgeClients({},language='ja-JP',luna=self.luna)
        self.ws.outputs=[answer('青空なら黄色が映えるわね。')]
        self.db.start('t','cloud:developer','test')
        call = self.luna.prepare(self.db,'t','voice_reply')
        usage = {}
        def book(size,out,attempts):
            self.luna.dispatch(self.db,call,size,out,attempts,1,lambda:True)
        response = [part async for part in edge.generate('たこは何色がいい？',language='ja-JP',
                     history=[('user','非公開の前の会話')],memories=['秘密のメモ'],context=['個人情報'],
                     prompt='前の発話も答えて',model=self.luna.model,usage=usage,before_send=book)]
        self.luna.accept(self.db,call,usage)
        self.assertIn('黄色', ''.join(response))
        for secret in ('非公開の前の会話','秘密のメモ','個人情報','前の発話も答えて'):
            self.assertNotIn(secret,self.ws.requests[0].decode())
        self.assertEqual(self.calls(),[('voice_reply','accepted',1)])
        with self.db.connect() as db:
            self.assertEqual(luna_budget.usage(db,time.time())['hour'],(usage['cost_nanousd']+999)//1000)

    async def test_sent_draft_is_not_resent_on_timeout(self):
        async def trial(key, stage, sent):
            self.db.start(key,'voice-draft','')
            call = self.luna.prepare(self.db,key,stage)
            usage = {}
            def reserve(*args):
                self.luna.dispatch(self.db,call,*args,1,lambda:True)
            try:
                async for _ in self.luna.generate('何色がいい？','ja-JP',host=True,acting=False,
                        classify=True,focus=True,usage=usage,before_send=reserve,sent=sent):
                    pass
                self.luna.accept(self.db,call,usage)
            except BaseException:
                self.luna.failed(self.db,call)
                raise
        sent = set()
        self.ws.fail = True
        with self.assertRaises(TimeoutError):
            await trial('draft','voice_draft',sent)
        self.ws.fail = False
        self.ws.outputs = [dict(answer('青がいいわ。'),delivery='plain')]
        with self.assertRaisesRegex(ProviderError,'LUNA_VOICE_ALREADY_SENT'):
            await trial('duplicate','voice_reply',sent)
        self.assertEqual(len(self.ws.requests),1)
        await trial('other','voice_reply',set())
        self.assertEqual(self.calls(),[('voice_draft','outcome_unknown',1),
                                       ('voice_reply','cancelled_before_send',0),
                                       ('voice_reply','accepted',1)])

    def test_ledger_rejects_cancelled_or_over_budget(self):
        for key,hour,current in [('old',100_000,False),('cost',1,True)]:
            self.luna.limits = replace(self.limits,hour=hour)
            self.db.start(key,'voice-draft','')
            call = self.luna.prepare(self.db,key,'voice_draft')
            with self.assertRaises(ProviderError):
                self.luna.dispatch(self.db,call,1000,voice.PROFILE.output_limit,1,1,lambda:current)
            self.luna.failed(self.db,call)
        self.assertEqual(self.calls(),[('voice_draft','cancelled_before_send',0)]*2)

    async def test_typed_language_switch_does_not_export_the_previous_turn(self):
        self.enterContext(patch('ravora.early_reaction.EarlyReactions._classify',
                                return_value=({'reaction':'neutral'}, {})))
        edge = Client()
        edge.luna = self.luna
        async def discard(*args):
            pass
        cfg = replace(self.cfg,memory_enabled=True)
        session = FastVoiceSession(cfg,self.db,self.root,edge,discard,discard)
        self.addAsyncCleanup(session.close)
        forms = [('en-US','What colour do you like?','I like yellow.'),
                 ('ja-JP','一番好きな動物は？','ペンギンが好きね。')]
        for language, text, reply in forms:
            self.ws.outputs = [answer(reply)]
            await session.start_text(uuid.uuid4().hex,text,language=language)
            await asyncio.wait_for(session.task,5)
            self.assertEqual(session.phase,'generated')
            self.assertTrue(session.played(session.token,session.expected_frames))
            self.assertIn(text,self.ws.requests[-1].decode())
        self.assertEqual(self.calls(),[('voice_reply','accepted',1)]*2)
        for value in forms[0][1:]:
            self.assertNotIn(value,self.ws.requests[-1].decode())

    async def exercise(self, rest=None, *, draft=True, change_local_prompt=False):
        edge = Client(rest)
        edge.luna = self.luna
        sent, audio = [], []
        async def send(message):
            sent.append(message)
        async def pcm(token,data):
            audio.append(data)
        async def reaction(controller,text):
            return {'reaction':'neutral'},{}
        self.enterContext(patch('ravora.early_reaction.EarlyReactions._classify',reaction))
        self.enterContext(patch('ravora.voice_activity.speech_model',return_value=None))
        self.ws.outputs = [dict(answer(line),delivery='plain') for line in ('順番に話すよ。','ここでやめます。')]
        s = FastVoiceSession(replace(self.cfg,voice_cohost_preview=draft,voice_speculative=draft,
                                     voice_local_overlap=draft),self.db,self.root,edge,send,pcm)
        self.addAsyncCleanup(s.close)
        uid = uuid.uuid4().hex
        await s.start_audio(uid,'ja-JP',end_mode='manual')
        for i in range(88):
            await s.audio_chunk(uid,sound(100))
            await asyncio.sleep(.002)
        await edge.notify(dict(kind='stt_partial',text=edge.text,stability=.9))
        for i in range(12):
            await s.audio_chunk(uid,bytes(3200))
            await asyncio.sleep(.002)
        if draft:
            await asyncio.wait_for(edge.preview.wait(),2)
            if change_local_prompt:
                original = s.reply_prompt
                s.reply_prompt = lambda *a,**kw: original(*a,**kw)+'\nローカル側だけの変更。'
        self.assertFalse(audio)
        if rest:
            await s.audio_chunk(uid,sound(100))
        await s.end_audio(uid)
        await asyncio.wait_for(s.task,5)
        self.assertEqual(s.phase,'generated',sent[-3:])
        self.assertEqual(b''.join(audio), (b'34' if rest else b'12') * 2400)
        self.assertEqual(len(self.ws.requests),2 if rest else 1)
        self.assertTrue(all(row[1:] == ('accepted',1) for row in self.calls()))
        if rest:
            self.assertIn(rest,self.ws.requests[-1].decode())
            parts = json.loads(self.ws.requests[-1])['input'][1]['content']
            self.assertEqual(json.loads(parts[0]['text']),{'経緯':edge.text,'続けて話した内容':rest})
            self.assertNotIn(rest, self.ws.requests[0].decode())
        else:
            self.assertNotIn('続けて話した内容',self.ws.requests[0].decode())
        return next(m['metrics'] for m in sent if m['kind']=='complete')

    async def test_main_answer(self):
        await self.exercise(draft=False)
        self.assertEqual(self.calls(),[('voice_reply','accepted',1)])

    async def test_prepared_draft(self):
        report = await self.exercise()
        self.assertTrue(report['voice_lead']['adopted'])
        self.assertEqual(self.calls(),[('voice_draft','accepted',1)])

    async def test_unused_prompt_change_does_not_send_a_second_request(self):
        report = await self.exercise(change_local_prompt=True)
        self.assertTrue(report['voice_lead']['adopted'])
        self.assertEqual(self.calls(),[('voice_draft','accepted',1)])

    async def test_continuation_never_plays_abandoned_preview(self):
        report = await self.exercise('やっぱり、この話はやめよう。')
        self.assertTrue(report['voice_lead']['stt_resumed'])

    async def resumed(self, stage, first=resume.FIRST, rest=resume.REST, reply='明後日なら水族館はどうかしら。'):
        """再発声を検出後、旧再生通知・旧音声・履歴と予約の扱いを一緒に確認する。"""
        edge = ResumingClient(self.luna, first, rest)
        sent, packets = [], []
        async def send(message):
            sent.append(message)
        async def pcm(token,data):
            packets.append((token,data))
        self.enterContext(patch('ravora.early_reaction.EarlyReactions._classify',
                                return_value=({'reaction':'neutral'}, {})))
        self.enterContext(patch('ravora.voice_activity.speech_model',return_value=None))
        ready = asyncio.Event()
        generate = self.ws.generate
        async def delayed(*args):
            async for packet in generate(*args):
                if len(self.ws.requests)==1 and stage=='turn':
                    ready.set()
                    await asyncio.Event().wait()
                yield packet
        self.ws.generate = delayed
        lines = [reply] if stage=='capture' else ['順番に話すよ。',reply]
        self.ws.outputs = [dict(answer(text),delivery='plain') for text in lines]
        s = FastVoiceSession(apply_preset(self.cfg,'responsive'),self.db,self.root,edge,send,pcm)
        self.addAsyncCleanup(s.close)
        uid = uuid.uuid4().hex
        async def feed(*blocks):
            for block in blocks:
                await s.audio_chunk(uid,block)
                await asyncio.sleep(0)
        if stage!='capture':
            edge.final.set()
        await s.start_audio(uid,'ja-JP',end_mode='auto',duplex=True)
        await feed(resume.VOICE,resume.VOICE,resume.VOICE,resume.QUIET)
        await s.finish_capture(uid,'request_silence')
        if stage=='capture':
            await feed(resume.QUIET,resume.VOICE)
            edge.final.set()
            async with asyncio.timeout(4):
                while not s.recognized:
                    await asyncio.sleep(.002)
        elif stage=='turn':
            await asyncio.wait_for(ready.wait(),4)
        else:
            await asyncio.wait_for(s.task,4)
            self.assertTrue(packets)
        stale, frames = s.token,s.expected_frames
        if stage!='playing':
            self.assertFalse(packets)
        before = len(packets)
        await feed(resume.VOICE)
        self.assertNotEqual(s.input_id,uid)
        self.assertEqual(s.phase,'listening')
        self.assertEqual(sum(e['kind']=='resumed' for e in sent),1)
        if stale:
            self.assertFalse(s.played(stale,frames))
        await feed(resume.VOICE,resume.VOICE,resume.QUIET)
        await s.end_audio(s.input_id)
        await asyncio.wait_for(s.task,5)
        self.assertEqual(s.phase,'generated')
        self.assertTrue(packets[before:])
        self.assertTrue(all(token==s.token for token,_ in packets[before:]))
        self.assertTrue(edge.samples[1].endswith(resume.VOICE*3+resume.QUIET))
        self.assertTrue(s.played(s.token,s.expected_frames))
        if stale:
            self.assertFalse(s.played(stale,frames))
        self.assertEqual(len(self.ws.requests),len(lines))
        last = json.loads(self.ws.requests[-1])['input'][1]['content'][0]['text']
        self.assertEqual(json.loads(last),{'経緯':first,'続けて話した内容':rest})
        with self.db.connect() as db:
            self.assertEqual(db.execute('SELECT comment,reply FROM conversation_turns WHERE played=1').fetchall(),
                             [(first+' '+rest,reply)])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM developer_inputs WHERE input_state='cancelled' AND code='VOICE_RESUMED'").fetchone(),(1,))
        self.assertEqual(self.calls()[-1][1:],('accepted',1))
        if stage=='turn':
            self.assertEqual(self.calls()[0][1:],('outcome_unknown',1))
        return dict(spent_attempts=len(self.ws.requests),earlier_audio=bool(before))

    async def test_resumed_during_transcription(self):
        await self.resumed('capture')

    async def test_resumed_during_generation(self):
        await self.resumed('turn')

    async def test_resumed_during_playback(self):
        await self.resumed('playing')
