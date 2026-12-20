"""日本語音声の先行合成と追加認識。外部サービスは使わない。"""
import asyncio
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace as NS
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock

from ravora.conversation import MemoryStore
from ravora.input_records import InputRecords
from ravora.edge_grpc import EdgeClients, EdgeError
from ravora.fast_draft import FastDraft
from ravora.ray_character import PUBLIC_PROTOCOL
from ravora.settings import ProviderSettings, SettingsError
from ravora.voice_tail import TailCheck


class VoiceRaceTests(unittest.IsolatedAsyncioTestCase):
    def test_current_topic_does_not_pull_a_stored_goal_into_the_confirmed_prompt(self):
        from ravora.ray_character import CharacterRuntime
        goal = dict(kind='goal',topic='music',owner_hash='speaker')
        for text in ('今の話の続きを覚えてくれる？', '昨日の続きはやめておこう。',
                     '続きを話すか迷ったけど、いまの間って長かった？',
                     '「この前の続きから話そう」って書いてあるよ。', '雨が続きそうだね。'):
            with self.subTest(text=text):
                ray = CharacterRuntime()
                epoch = ray.begin('event',text)
                draft = ray.draft_copy().plan(text,epoch=epoch,host_speaking=True)
                actual = ray.plan(text,[goal],epoch=epoch,host_speaking=True)
                self.assertNotEqual(actual.intent,'resume_topic')
                self.assertEqual(draft.instruction(),actual.instruction())
        for text in ('前回の続きから話そう。','この前の続きを聞かせて！','続きお願い','続きからお願いします。','Can we continue?'):
            ray = CharacterRuntime()
            epoch = ray.begin('event',text)
            self.assertEqual(ray.plan(text,[goal],epoch=epoch,host_speaking=True).intent,'resume_topic')

    def test_timing_feedback_and_listening_do_not_claim_access(self):
        from ravora.host_reply import _capability_limit
        self.assertIn('出遅れ',_capability_limit('今の表情は少し遅いよ。','全部お見通しだよ。'))
        q = 'ギターの音を聴かせて。'
        self.assertIn('試聴できない',_capability_limit(q,'二人でそこを聴いてみよう。'))
        self.assertEqual(_capability_limit(q,'右側を聴いてみて。'),'右側を聴いてみて。')

    def test_disabled_unless_configured(self):
        cfg = ProviderSettings()
        self.assertFalse(cfg.voice_local_overlap or cfg.voice_tail_check)
        self.assertEqual(cfg.voice_hedge_ms, 1300)
        for change in [dict(voice_hedge_ms=599), dict(voice_hedge_ms=1301), dict(voice_hedge_ms=True),
                       dict(voice_tail_check=True)]:
            with self.assertRaises(SettingsError):
                replace(cfg, **change).validate()

    async def test_local_permit_is_not_authority_to_speak(self):
        text = '今のところだけ教えて。'
        lead = NS(binding=(text, None), metrics={}, closed=False)
        session = NS(audio_end=False, s=ProviderSettings(), store=None, local_speech=lambda _: object(),
                     input_current=lambda _: True)
        draft = FastDraft(session, 'turn', lead)
        draft.prime_local(text, 'primary_final')
        self.assertFalse(draft.audio_allowed.is_set())
        session.audio_end = True
        draft.prime_local('まだ言わないで。', 'primary_final')
        self.assertFalse(draft.audio_allowed.is_set())
        draft.prime_local(text, 'primary_final')
        self.assertTrue(draft.audio_allowed.is_set())
        self.assertFalse(draft.confirmed.is_set())
        with self.assertRaises(ValueError):
            await anext(draft.audio(None))
        draft.discard()
        self.assertFalse(draft.current())

    async def test_tail_is_bounded_separately_billed_and_one_shot(self):
        with tempfile.TemporaryDirectory() as root:
            store = MemoryStore(Path(root)/'test.db')
            records = InputRecords(store, 'test', 'cloud')
            seen = []
            async def recognize(data, model, usage):
                seen.append(data)
                usage['provider_billed_seconds'] = 2.
                return 'どちらが安いと思いますか？'
            cfg = ProviderSettings()
            client = NS(recognize_tail=recognize)
            session = NS(records=records, key='key', input_current=lambda _: True, clients=client, s=cfg)
            lead = NS(metrics={}, binding=None, draft_pause=None)
            tail = TailCheck(session, 'key', 'source', lead)
            tail.add(b'a'*32000*9)
            tail.add(b'b'*32000*4)
            self.assertEqual(len(tail.data), 32000*2)
            tail.observe(9000)
            endpoint = NS(last_loud_ms=12800, heard_until=12800, pause=NS(active=True, count=4))
            latest = dict(text='この二つはどちらが安いと思いますか？')
            lead.latest = latest
            tail.consider(13000, endpoint, latest, lambda: None)
            self.assertIsNone(tail.task)
            lead.binding = (latest['text'], None)
            lead.draft_pause = 3
            tail.consider(13000, endpoint, latest, lambda: None)
            self.assertIsNone(tail.task)
            lead.draft_pause = 4
            tail.consider(13000, endpoint, dict(text='別の件はどう思う？'), lambda: None)
            self.assertIsNone(tail.task)
            tail.consider(12999, endpoint, latest, lambda: None)
            self.assertIsNone(tail.task)
            for _ in range(2):
                tail.consider(13000, endpoint, latest, lambda: None)
            await tail.task
            self.assertEqual(seen, [b'b'*32000*2])
            self.assertFalse(tail.matches('どちらが高いと思いますか？',12800))
            self.assertTrue(tail.matches(latest['text'],12800))
            self.assertFalse(tail.matches(latest['text'],12850))
            self.assertFalse(tail.matches(latest['text'],12800))
            await tail.close()
            with store.connect() as db:
                row = db.execute("SELECT request_attempted, duration_seconds, input_state, "
                                 "json_extract(stt_diagnostics,'$.provider_billed_seconds') FROM developer_inputs").fetchall()
            self.assertEqual(row, [(1, 2, 'completed', 2.)])

    async def test_tail_skips_if_no_budget_or_speech_resumes(self):
        recognize = AsyncMock()
        records = NS(can_dispatch=lambda *args, **kw: False)
        session = NS(records=records, key='key', input_current=lambda _: True,
                     clients=NS(recognize_tail=recognize), s=ProviderSettings())
        lead = NS(metrics={}, binding=('もう一度聞かせて。', None), draft_pause=4, latest={'text':'もう一度聞かせて。'})
        tail = TailCheck(session, 'key', 'source', lead)
        tail.add(b'a'*32000*2)
        endpoint = NS(last_loud_ms=1800, heard_until=1800, pause=NS(active=True, count=4))
        for msg in [dict(text='もう一度聞かせて。', segment_final=True), dict(text='えーっと')]:
            tail.consider(2000, endpoint, msg, lambda: None)
            self.assertIsNone(tail.task)
        tail.consider(2000, endpoint, dict(text='もう一度聞かせて。'), lambda: None)
        await tail.task
        self.assertEqual(lead.metrics['tail_result'], 'no_budget')
        recognize.assert_not_awaited()

    async def test_tail_rechecks_binding_before_dispatch(self):
        msg = dict(text='どっちにすればよいと思いますか？')
        lead = NS(metrics={}, latest=msg, draft_pause=3, binding=(msg['text'], None))
        session = NS(input_current=lambda key: True, clients=NS(recognize_tail=AsyncMock()))
        endpoint = NS(last_loud_ms=1800, heard_until=1800, pause=None)
        tail = TailCheck(session, 'key', 'source', lead)
        tail.add(bytes(32000))
        tail.consider(2000, endpoint, msg, self.fail)
        self.assertIsNone(tail.task)
        endpoint.pause = NS(active=True, count=3)
        tail.consider(2000, endpoint, msg, self.fail)
        lead.binding = None
        await tail.task
        self.assertEqual(lead.metrics, {})
        session.clients.recognize_tail.assert_not_awaited()

    async def test_tail_never_sends_invalid_audio(self):
        client = EdgeClients({})
        for data in (b'', b'x', bytes(2*32000+2)):
            with self.assertRaisesRegex(EdgeError, 'INVALID_TAIL_PCM'):
                await client.recognize_tail(data, 'long', {})

    async def test_hedge_reuses_request_and_reservation_and_cancels_loser(self):
        client = EdgeClients({'gemini_key':'test-only'})
        client.gen_types = NS(Content=NS, Part=NS, GenerateContentRequest=NS, GenerationConfig=NS)
        requests = []
        first = asyncio.Event()
        class Stream:
            def __init__(self, slow):
                self.slow = slow
            def cancel(self):
                if self.slow:
                    first.set()
            async def __aiter__(self):
                if self.slow:
                    await asyncio.sleep(10)
                yield NS(usage_metadata=None, candidates=[NS(index=0, finish_reason=NS(name='STOP'),
                         content=NS(parts=[NS(text='selected', thought=False)]))])
        async def open_stream(**kwargs):
            requests.append(kwargs['request'])
            return Stream(len(requests)==1)
        client.llm = NS(stream_generate_content=open_stream)
        usage = {}
        reserve = MagicMock()
        reply = [p async for p in client.generate('どちらがいい？', prompt=PUBLIC_PROTOCOL, usage=usage,
                    developer_speaker=True, language='ja-JP', host_reply=True, focus_host_tail=True,
                    before_send=reserve, voice_hedge_ms=600)]
        self.assertEqual(reply,['selected'])
        self.assertTrue(first.is_set())
        self.assertIs(requests[0],requests[1])
        self.assertEqual((usage['rpc_winner'], usage['rpc_attempts']), (1,2))
        reserve.assert_called_once()
        self.assertEqual(reserve.call_args.args[2], 3)

    async def test_delayed_rpc_allows_local_work_but_final_correction_wins(self):
        import uuid
        from unittest.mock import patch
        from ravora.fast_voice import FastVoiceSession
        from test_host_pipeline import SplitEdge, sound

        class LocalEdge(SplitEdge):
            voice = 'local-test'

            def local_speech(self, language):
                return self

            async def stream(self, texts, fallback):
                async for line in texts:
                    self.spoken.append(line)
                    self.started.set()
                    yield bytes([len(self.spoken), 0])*2400

            async def recognize_tail(self, audio, model, usage):
                usage['provider_billed_seconds'] = 2
                return self.text

            async def transcribe_frames(self, frames, emit, *, billing_usage, **kw):
                self.notify = emit
                async for _ in frames:
                    pass
                await emit(dict(kind='input_complete', input_seconds=6))
                if not check_tail:
                    await emit(dict(kind='stt_partial',text=self.text,segment_final=True))
                await self.confirm.wait()
                billing_usage['provider_billed_seconds'] = 6
                return self.text + correction, {}

        async def classify(controller, text):
            return {'reaction':'neutral'}, {}

        for check_tail, correction in ((False, ''), (True, '訂正、ここで止めて。')):
            with self.subTest(tail=check_tail), tempfile.TemporaryDirectory() as root:
                client = LocalEdge()
                client.started = asyncio.Event()
                cfg = ProviderSettings(api_enabled=True, stt_api_enabled=True, memory_enabled=False,
                                       voice_speculative=True, monthly_reply_llm_usd=1, voice_local_overlap=True,
                                       voice_tail_check=check_tail, voice_hedge_ms=800)
                store = MemoryStore(Path(root)/'test.db')
                emit, sound_out = AsyncMock(), AsyncMock()
                session = FastVoiceSession(cfg, store, root, client, emit, sound_out)
                uid = uuid.uuid4().hex
                try:
                    with patch('ravora.early_reaction.EarlyReactions._classify', classify):
                        await session.start_audio(uid,'ja-JP',end_mode='auto')
                        for i in range(52):
                            await session.audio_chunk(uid, sound(100))
                            await asyncio.sleep(.005)
                        await client.notify(dict(kind='stt_partial',text=client.text,stability=.95))
                        for i in range(35):
                            if session.audio_end:
                                break
                            await session.audio_chunk(uid, bytes(3200))
                            await asyncio.sleep(.006)
                        await asyncio.wait_for(client.started.wait(), 2)
                        self.assertTrue(session.audio_end)
                        self.assertEqual(client.spoken, ['順番に話すよ。'])
                        sound_out.assert_not_awaited()
                        self.assertFalse(any(c.args[0]['kind'] in ('text','turn') for c in emit.await_args_list))
                        client.confirm.set()
                        await asyncio.wait_for(session.task, 4)
                        self.assertEqual(session.phase,'generated')
                        expected = 2 if correction else 1
                        self.assertEqual(len(client.spoken),expected)
                        self.assertEqual(b''.join(c.args[1] for c in sound_out.await_args_list),bytes([expected,0])*2400)
                finally:
                    client.confirm.set()
                    await session.close()
