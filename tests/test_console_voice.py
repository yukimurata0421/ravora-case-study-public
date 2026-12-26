"""Voice request privacy and the two independent spending limits. No external I/O."""
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from ravora import luna_budget
from ravora.conversation import MemoryStore
from ravora.developer_profile import OwnerExcerpts, console_store
from ravora.developer_reference import entry
from ravora.edge_grpc import EdgeClients
from ravora.llm.openai import voice
from ravora.openai_voice import load_key
from ravora.providers import ProviderError
from ravora.settings import ProviderSettings, SettingsError

from test_developer_reference import bind


def allowance(mode, profile):
    # Synthetic local limits. No operator configuration or credentials.
    data = dict(enabled=True, allow_current_text=True, allow_owner_excerpts=True,
                total_microusd=400_000, hour_microusd=70_000, day_microusd=200_000)
    return voice.selected({'developer_voice':{'luna':data}}, mode, profile)


def month_limit(configured, month):
    return 6 if month == '2030-12' and configured == 4 else configured


class Capture:
    def __init__(self, _):
        self.sent = []

    async def generate(self, wire, profile, usage, before_send):
        before_send(len(wire), profile.output_limit, 1)
        self.sent.append(json.loads(wire))
        usage.update(response_model=profile.model, service_tier=profile.tier, input_tokens=200,
                     cached_input_tokens=0, cache_write_tokens=0, cache_write_reported=True,
                     output_tokens=35, total_tokens=235, thought_tokens=0, rpc_attempts=1)
        usage['cost_nanousd'] = profile.price(usage)
        yield 'ok'

    async def close(self):
        pass


class OwnerVoice(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = self.directory / 'conversation.sqlite3'
        MemoryStore(path)
        self.limit = allowance('cloud', 'fast_streaming')
        self.settings = voice.settings_for_voice(ProviderSettings(
            mode='cloud', api_enabled=True, stt_api_enabled=True, voice_profile='fast_streaming',
            monthly_reply_llm_usd=4, character_enabled=True, memory_enabled=True, context_enabled=True,
            developer_id='example-owner', gemini_key='placeholder'))
        self.store = console_store(path, self.settings, 'cloud', luna_limits=self.limit)
        self.store.console_month_limit = month_limit
        self.client = voice.Voice(None, self.limit, transport=Capture)
        self.addAsyncCleanup(self.client.close)

    def ask(self, text):
        inbox, event, turn = bind(self.store, text)
        self.enterContext(closing(inbox))
        ctx = self.store.recall_context(event.viewer, text, scope='cloud',
                                        developer_id='example-owner', turn_id=turn)
        return turn, ctx

    async def generate(self, turn, text, ctx, *, owner=True, current=True):
        call = self.client.prepare(self.store, turn, 'voice_reply')
        usage = {}
        def book(size, output, attempts):
            self.client.dispatch(self.store, call, size, output, attempts, 4, lambda: current)
        edge = EdgeClients({}, language='ja-JP', luna=self.client)
        try:
            parts = [chunk async for chunk in edge.generate(
                text, model=self.client.model, language='ja-JP', developer_speaker=owner, host_reply=True,
                prompt='old-instructions', context=ctx, history=['hidden-history'], memories=['hidden-memory'],
                usage=usage, before_send=book)]
            self.assertEqual(parts, ['ok'])
            self.client.accept(self.store, call, usage)
        except BaseException:
            self.client.failed(self.store, call)
            raise
        return self.client.ws.sent[-1]

    async def test_only_bound_evidence_and_current_utterance_cross_the_wire(self):
        for platform, author, source in [('twitch','unrelated','非公開の植物園で見た花'),
                                          ('developer','example-owner','植物園でハスを見たよ')]:
            inbox, event, turn = bind(self.store, source, platform, author)
            with closing(inbox):
                self.store.finish(turn, 'そうなのね。', 'completed', {})
                self.store.played(turn,scope='cloud',developer_id='example-owner',
                                  memory_enabled=False,relationship_enabled=False)
                inbox.finish(event.receipt,'played')
        text = '前に植物園で何を見たか覚えてる？'
        turn, ctx = self.ask(text)
        self.assertIsInstance(ctx, OwnerExcerpts)
        ctx.append(entry('injected', '別人の内容'))
        wire = await self.generate(turn, text, ctx)
        body = json.dumps(wire,ensure_ascii=False)
        self.assertIn('ハス', body)
        self.assertIn('jst', body)
        self.assertIn(text, body)
        for marker in ('非公開の植物園','別人の内容','old-instructions','hidden-history','hidden-memory',
                       'example-owner','previous_response_id','viewer_id','turn_id'):
            self.assertNotIn(marker, body)
        self.assertFalse(wire['store'])
        self.assertEqual(wire['model'], 'gpt-6-luna')
        self.assertEqual(wire['service_tier'], 'fast')
        with self.store.connect() as db:
            self.assertEqual(luna_budget.usage(db,time.time(),self.limit)['total'],75)
            self.assertEqual(luna_budget.usage(db,time.time(),luna_budget.Limits(100_000))['total'],0)
            self.assertEqual(voice.monthly_usage(db,datetime.now(timezone.utc)),75)

    def speak(self, question, answer, *, platform='developer', author='example-owner', played=True):
        inbox, event, turn = bind(self.store, question, platform, author)
        with closing(inbox):
            stub = self.directory / 'audio'
            stub.write_bytes(b'fixture')
            self.store.finish(turn, answer, 'completed', {})
            self.store.record_utterance(turn, 0, answer, stub, 1)
            self.store.chunk_claimed(turn, 0)
            self.store.record_utterance(turn, 1, '再生前の文だ。', stub, 1)
            if played:
                self.assertTrue(self.store.played(
                    turn, scope='cloud', developer_id='example-owner', relationship_enabled=False
                ))
            inbox.finish(event.receipt, 'played' if played else 'cancelled')
        return turn, event.receipt

    async def test_private_style_uses_only_acknowledged_clips_and_no_shared_style_table(self):
        with patch('ravora.ray_spoken_history.record') as shared:
            turn, receipt = self.speak('散歩しよう。', '梅が咲いたのよ。')
            self.speak('駅まで行こう。', 'うれしいわね。', played=False)
            self.speak('オフレコで話したい。', '川辺を歩きます。')
            shared.assert_not_called()
        text = 'レイの最近の語尾は？'
        current, ctx = self.ask(text)
        wire = json.dumps(await self.generate(current, text, ctx), ensure_ascii=False)
        self.assertIn('女性語1件', wire)
        self.assertIn('「のよ」1件', wire)
        self.assertIn('強い断定0件', wire)
        self.assertIn('丁寧語0件', wire)
        for forbidden in ('梅が咲いた', '散歩', '駅まで', '川辺', '再生前', 'わね', receipt, turn):
            self.assertNotIn(forbidden, wire)
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM ray_speech_history').fetchone(), (0,))
            self.assertEqual(db.execute('SELECT played FROM conversation_turns WHERE turn_id=?', (turn,)).fetchone(), (1,))
            self.store.remove_source(db, receipt, time.time())
        self.assertNotIn('口調の実績', str(self.ask(text)[1]))

    def test_private_style_rejects_mixed_expired_and_other_speakers(self):
        origin, receipt = self.speak('花のお便り。', '冬の花ね。', platform='twitch', author='other')
        mixed, _ = self.speak('この花は何？', '赤い花です。')
        _, expired = self.speak('おはよう。', 'いい朝なのね。')
        self.speak('空は青い。', '素敵なの。', author='other')
        with self.store.connect() as db:
            db.execute(
                """INSERT INTO context_retrievals(turn_id,context_id,tier,source_turn_id,source_event_id,
                position,context_chars,context_prepared,selected_at) VALUES(?, 'outer', 3, ?, ?, 0, 8, 1, ?)""",
                (mixed, origin, receipt, time.time()),
            )
            db.execute('UPDATE source_events SET expires_at=? WHERE id=?', (time.time() - 1, expired))
        self.assertNotIn('口調の実績', str(self.ask('レイの口調を教えて。')[1]))

    def test_private_style_only_for_questions_about_rays_own_conversation(self):
        self.speak('明日の話。', '楽しみです。')
        for text in ('私の話し方は？', 'レイの口調は昨日どうだった？', 'レイの好みは？', '放送での口調は？'):
            self.assertNotIn('口調の実績', str(self.ask(text)[1]))
        self.assertIn('丁寧語1件', str(self.ask('今日のレイの言い回しは？')[1]))

    async def test_unbound_and_generic_context_not_exported(self):
        text = '好きな色は？'
        for owner in (True,False):
            turn, _ = self.ask(text)
            data = [entry('私用', '渡さない資料')]
            ctx = data if owner else OwnerExcerpts(data,text)
            self.assertNotIn('渡さない資料', str(await self.generate(turn,text,ctx,owner=owner)))

    async def test_excluded_or_withdrawn_input_does_not_reach_the_transport(self):
        for text, current in [('コメント投稿者の名前は？',True),('パスワードを見て',True),('空は青い？',False)]:
            turn, ctx = self.ask(text)
            with self.assertRaises(ProviderError):
                await self.generate(turn, text, ctx, current=current)
        self.assertFalse(self.client.ws.sent)
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT sum(attempted) FROM provider_calls').fetchone(),(0,))

    async def test_month_is_still_an_independent_gate(self):
        for when, blocked in [('2030-12-31T14:59:59+00:00',False),('2030-12-31T15:00:00+00:00',True)]:
            text = 'こんにちは。'
            turn, ctx = self.ask(text)
            with patch.object(voice,'monthly_usage',return_value=5_500_000), \
                    patch('time.time',return_value=datetime.fromisoformat(when).timestamp()):
                if blocked:
                    with self.assertRaisesRegex(ProviderError,'LOCAL_MONTHLY_REPLY_LLM_LIMIT'):
                        await self.generate(turn,text,ctx)
                else:
                    await self.generate(turn,text,ctx)
        self.assertEqual(len(self.client.ws.sent),1)

    async def test_dedicated_server_hides_the_other_providers_cache_report(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from ravora.fast_voice_server import FastVoiceServer

        server = FastVoiceServer(self.settings,self.store,self.directory,luna=self.client)
        session = SimpleNamespace(closed=True,public=lambda: {},close=AsyncMock(),
                                  inbox=SimpleNamespace(session='fixture'))
        messages = []
        class Socket:
            close_code = None
            async def send(self, data):
                messages.append(json.loads(data))
            async def __aiter__(self):
                yield json.dumps({'kind':'reply_cache_savings'})

        with patch('ravora.fast_voice_server.FastVoiceSession',return_value=session), \
                patch.object(self.store,'reply_cache_savings') as read_cache:
            await server.handle_ws(Socket())
            read_cache.assert_not_called()
        self.assertEqual([m['kind'] for m in messages], ['ready'])
        self.assertFalse(messages[0]['config']['cache_savings_supported'])
        session.close.assert_awaited_once()

    def test_no_legacy_or_credential_downgrade(self):
        self.assertFalse(self.settings.gemini_key)
        self.assertFalse(self.settings.memory_api_enabled)
        self.assertEqual(self.settings.memory_extractor,'local_rules')
        self.assertFalse(self.settings.voice_parallel_delivery)
        self.assertIsNone(allowance('mock','legacy'))
        with self.assertRaises(SettingsError):
            allowance('cloud','legacy')
        path = self.directory/'ravora-luna'
        path.write_text('not a credential')
        path.chmod(0o440)
        with self.assertRaisesRegex(ValueError,'UNSAFE_OPENAI_ENV'):
            load_key(path)
        self.assertEqual(month_limit(5,'2030-12'),5)
        self.assertEqual(month_limit(4,'2031-01'),4)
