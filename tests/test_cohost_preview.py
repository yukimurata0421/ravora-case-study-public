"""手動操作は入力を止める唯一の合図。途中で閉じてよいのは認識区間だけ。"""
import asyncio
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

from ravora.comments import Comment, CommentInbox
from ravora.conversation import MemoryStore
from ravora.fast_voice import FastVoiceSession
from ravora.host_pipeline import PrivateSpeech
from ravora.host_reply import _capability_limit
from ravora.settings import ProviderSettings, SettingsError
from test_host_pipeline import SplitEdge, sound


class ManualLocal(SplitEdge):
    text = ('手元の箱は三つとも木でできてるから運ぶときに気をつけたいな。'*4
            + '一番上に貼る注意書きをひとつ考えてくれる？')
    voice = 'test-local'

    def __init__(self, rest=None):
        super().__init__(rest)
        self.preview = asyncio.Event()

    def local_speech(self, language):
        return self if language == 'ja-JP' else None

    async def stream(self, texts, fallback):
        async for item in texts:
            self.spoken.append(item)
            self.preview.set()
            yield (b'12' if item == '順番に話すよ。' else b'34')*2400


class DelayedFinal(ManualLocal):
    """手動停止で送信が終わった後、主認識からの確定だけを遅らせる。"""

    text = '楽器を運ぶときに、雨が降りそうでケースをもうひとつ用意したんだけど。'*3 + '青いのと赤いの、どっちがいい？'

    async def transcribe_frames(self, frames, emit, *, billing_usage, **kwargs):
        self.notify = emit
        self.received.append(b'')
        async for data in frames:
            self.received[0] += data
        self.ended.set()
        await emit(dict(kind='input_complete', input_seconds=len(self.received[0]) / 32000))
        await self.confirm.wait()
        billing_usage['provider_billed_seconds'] = 10
        return self.text + (self.rest or ''), {}


class ManualPreviewTests(unittest.IsolatedAsyncioTestCase):
    def test_setting_is_opt_in_and_requires_local_overlap(self):
        self.assertFalse(ProviderSettings().voice_cohost_preview)
        for a, b, c in [(False, False, True),(True, False, True),(False, True, True),(True, True, '1')]:
            with self.assertRaisesRegex(SettingsError, 'INVALID_VOICE_COHOST_PREVIEW'):
                ProviderSettings(voice_speculative=a, voice_local_overlap=b, voice_cohost_preview=c).validate()

    def test_evidence_and_audio_cannot_be_invented_or_reversed(self):
        q = '一度は動いたんだけど、確認できたのはどこまで？'
        self.assertNotIn('エラー', _capability_limit(q, '確認できたのはエラーの文字までだよ。'))
        self.assertEqual(_capability_limit(q, '動いた理由はわからないよ。'), '動いた理由はわからないよ。')
        q = 'この曲で私が見逃した音を聴かせて。'
        self.assertNotIn('聴かせて', _capability_limit(q, '右の音を聴かせてよ。'))
        self.assertEqual(_capability_limit('本音を聞かせて。', '先に君の本音を聞かせて。'), '先に君の本音を聞かせて。')
        q = '私が話し終わる前に笑ってるよ。反応がちょっと早いよ。'
        for claim in ('声の響きでわかるかもね。', '抑揚や声の強さで気づいたよ。'):
            self.assertNotIn('声', _capability_limit(q, claim))
        for line in ('声の響きだけではわからないよ。', '「声の響きでわかる」と言ったの？'):
            self.assertEqual(_capability_limit(q, line), line)
        self.assertIn('測ってない', _capability_limit('もうこんなに時間が経ってるの？', '時計が壊れたのかも！'))

    def test_history_before_and_after_recognition_respects_owner_session_and_ack(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        store = MemoryStore(Path(root)/'talk.db')
        def add(label, session='studio', owner='speaker', *, played=True, joke=False):
            c = Comment('developer', session, uuid.uuid4().hex, owner, 'name', label, time.time())
            inbox = CommentInbox(store)
            self.assertEqual(inbox.put(c), 'queued')
            inbox.take()
            inbox.claimed(c.receipt)
            turn = uuid.uuid4().hex
            self.assertTrue(inbox.bind(c.receipt, turn))
            key = 'offline:'+c.viewer
            store.start(turn, key, c.text, developer_id=owner)
            store.finish(turn, '了解。', 'completed', {'cohost_bit':joke})
            if played:
                self.assertTrue(store.played(turn, scope='offline', memory_enabled=False))
            return c, turn, key

        add('前の配信で話したこと。', session='yesterday')
        add('ほかの人の話。', owner='guest')
        c, _, viewer = add('今はピアノの話だよ。')
        add('まだ読んでいない。', played=False)
        add('これは冗談だよ。', joke=True)
        _, current, _ = add('ここまで聞いた？', played=False)
        expected = [('user', c.text), ('model', '了解。')]
        self.assertEqual(store.history(viewer, developer_session='studio'), expected)
        self.assertEqual(store.history(viewer, turn_id=current), expected)
        add('その後に始めた話。')
        self.assertEqual(store.history(viewer, turn_id=current), expected)
        with store.connect() as db:
            db.execute('UPDATE source_events SET expires_at=? WHERE id=?', (time.time()-1, c.receipt))
        self.assertEqual(store.history(viewer, turn_id=current), [])
        self.assertNotIn(('user', c.text), store.history(viewer, developer_session='studio'))

    def test_named_evidence_is_not_proof_of_personal_inspection(self):
        q = '今の資料について。' * 12 + '下書きの話をしたけど、実際に見たのはどこまで？'
        for phrase in ('見たのは下書きの一部だよ。', '実際に確認したのは図面だけ。', '読んだのは最初の章だよ。'):
            draft = PrivateSpeech(None, 65, kanon=True, source=q)
            obj = dict(speech=phrase, expression='neutral', motion='none')
            line = draft.feed(json.dumps(dict(delivery='plain', acting='serious', public_output=obj),
                                         ensure_ascii=False))
            self.assertNotEqual(line, phrase)
            self.assertEqual(line, draft.finish().speech)
            self.assertTrue(draft.reply.corrected)
        for allowed in ('君が見たのは下書きだけだね。', '「見たのは冒頭」って言ったよね。',
                        '私が見たわけじゃないよ。', '確認したのは表の数字？', '君が話してくれた範囲だけ。'):
            self.assertEqual(_capability_limit(q, allowed), allowed)

    def test_listening_and_music_are_distinct(self):
        self.assertNotIn('？', _capability_limit('話を聞いてくれる？', 'もちろん。何の話かな？'))
        self.assertIn('聴き比べ', _capability_limit('もう一度、音を聞かせて。', '私も聴いてみるね。'))
        self.assertNotIn('僕', _capability_limit('無理に考えようとしなくていい。', 'わかった。僕もそう思うよ。'))
        for q in ('話を聞いてくれる？という台詞を書いて。', '曲の話を聞いてくれる？', '話を聞いてくれる人は誰？'):
            self.assertEqual(_capability_limit(q, 'どういうこと？'), 'どういうこと？')

    async def test_preview_after_stop_waits_for_the_actual_final_transcript(self):
        for correction in (None, 'いや、いったん中止にしよう。'):
            with self.subTest(correction=correction), tempfile.TemporaryDirectory() as root:
                cfg = ProviderSettings(api_enabled=True, stt_api_enabled=True, memory_enabled=False,
                                       monthly_reply_llm_usd=1, voice_speculative=True,
                                       voice_local_overlap=True, voice_cohost_preview=True)
                edge = DelayedFinal(correction)
                store = MemoryStore(Path(root)/'talk.db')
                sent, audio = [], []
                async def send(m): sent.append(m['kind'])
                async def pcm(token, data): audio.append(data)
                async def reaction(controller, text): return {'reaction':'neutral'}, {}
                uid = uuid.uuid4().hex
                with patch('ravora.early_reaction.EarlyReactions._classify', reaction), \
                     patch('ravora.voice_activity.speech_model', return_value=None):
                    s = FastVoiceSession(cfg, store, root, edge, send, pcm)
                    try:
                        await s.start_audio(uid, 'ja-JP', end_mode='manual')
                        for _ in range(88):
                            await s.audio_chunk(uid, sound(100))
                            await asyncio.sleep(.002)
                        await edge.notify(dict(kind='stt_partial', text=edge.text, stability=.9))
                        for _ in range(3):
                            await s.audio_chunk(uid, bytes(3200))
                            await asyncio.sleep(.002)
                        self.assertFalse(edge.preview.is_set())
                        await s.end_audio(uid)
                        await asyncio.wait_for(edge.ended.wait(), 2)
                        await asyncio.wait_for(edge.preview.wait(), 2)
                        self.assertFalse(audio)
                        self.assertNotIn('turn', sent)
                        self.assertNotIn('text', sent)
                        self.assertNotIn('character_action', sent)
                        edge.confirm.set()
                        await asyncio.wait_for(s.task, 4)
                        self.assertEqual(s.phase, 'generated')
                        self.assertEqual(b''.join(audio), (b'34' if correction else b'12')*2400)
                        with store.connect() as db:
                            count = db.execute("SELECT COUNT(*) FROM provider_calls WHERE provider='gemini' AND attempted=1").fetchone()[0]
                            self.assertEqual(count, 2 if correction else 1)
                    finally:
                        edge.confirm.set()
                        await s.close()

    async def exercise(self, *, rest=None, stop=False, enabled=True, budget=5, short=False):
        root = self.enterContext(tempfile.TemporaryDirectory())
        cfg = ProviderSettings(api_enabled=True, stt_api_enabled=True, memory_enabled=False,
                               monthly_reply_llm_usd=1, voice_speculative=True, stt_session_requests=budget,
                               voice_local_overlap=True, voice_cohost_preview=enabled)
        store = MemoryStore(Path(root)/'talk.db')
        edge = ManualLocal(rest)
        sent, audio, fed = [], [], bytearray()
        connections = []
        async def send(m):sent.append(m)
        async def pcm(token, data):audio.append(data)
        async def reaction(controller, text):
            with controller.store.connect() as db:
                connections.append((db, db.in_transaction))
            return {'reaction':'neutral'}, {}
        self.enterContext(patch('ravora.early_reaction.EarlyReactions._classify', reaction))
        self.enterContext(patch('ravora.voice_activity.speech_model', return_value=None))
        s = FastVoiceSession(cfg, store, root, edge, send, pcm)
        self.addAsyncCleanup(s.close)
        uid = uuid.uuid4().hex
        await s.start_audio(uid, 'ja-JP', end_mode='manual')
        async def feed(data, n):
            for _ in range(n):
                await s.audio_chunk(uid, data)
                fed.extend(data)
                await asyncio.sleep(.002)
        await feed(sound(100), 55 if short else 88)
        await edge.notify(dict(kind='stt_partial', text=edge.text, stability=.9))
        await feed(bytes(3200), 12)
        self.assertFalse(s.audio_end)
        self.assertIsNone(s.endpoint)
        expected = enabled and not short and budget > 1
        if expected:
            await asyncio.wait_for(edge.preview.wait(), 2)
            self.assertEqual(edge.spoken, ['順番に話すよ。'])
        self.assertEqual(edge.ended.is_set(), expected)
        self.assertEqual(edge.preview.is_set(), expected)
        self.assertFalse(audio)
        self.assertFalse(any(m['kind'] in ('input_complete','turn','text','character_action') for m in sent))
        if stop:
            await s.cancel()
            self.assertFalse(audio)
            self.assertFalse(any('keep_listening' in repr(t) for t in asyncio.all_tasks()))
            return
        if rest is not None:
            # 訂正が1フレームだけでも、停止通知より前に取り込む。
            data = sound(100)
            fed.extend(data)
            await s.audio_chunk(uid, data)
        await s.end_audio(uid)
        await asyncio.wait_for(s.task, 4)
        self.assertEqual(s.phase, 'generated', sent[-3:])
        self.assertEqual(sum(m['kind']=='input_complete' for m in sent), 1)
        if enabled:
            self.assertEqual(len(connections), 2)
            self.assertIs(connections[0][0], connections[1][0])
            self.assertFalse(any(active for _, active in connections))
        metrics = next(m['metrics'] for m in sent if m['kind']=='complete')
        lead = metrics['voice_lead']
        turn = next(m for m in sent if m['kind']=='turn')
        with store.connect() as db:
            rows = db.execute('SELECT input_state,request_attempted,stt_diagnostics FROM developer_inputs ORDER BY rowid').fetchall()
            self.assertEqual(db.execute('SELECT count(*) FROM conversation_turns WHERE played=1').fetchone()[0], 0)
        if rest:
            self.assertEqual(b''.join(edge.received), bytes(fed))
            self.assertEqual(turn['text'], edge.text+' '+rest)
            self.assertEqual(b''.join(audio), b'34'*2400)
            self.assertTrue(lead['stt_resumed'])
            self.assertEqual(len(rows), 2)
            self.assertEqual(json.loads(rows[1][2])['provider_billed_seconds'], 2)
        else:
            self.assertEqual(b''.join(audio), b'12'*2400)
            self.assertEqual(len(rows), 1)
            self.assertEqual(edge.spoken, ['順番に話すよ。'])
            if expected:
                self.assertEqual(lead['local_overlap'], 'closed_segment')
                self.assertTrue(lead['adopted'])
            else:
                self.assertEqual(edge.received, [bytes(fed)])
        self.assertTrue(s.played(turn['token'], len(b''.join(audio))//2))

    async def test_early_segment_is_private_until_manual_stop(self):
        await self.exercise()

    async def test_changed_request_discards_private_audio_even_in_last_packet(self):
        await self.exercise(rest='やっぱり、書くのはやめて。')

    async def test_cancel_keeps_preview_private(self):
        await self.exercise(stop=True)

    async def test_default_short_input_and_single_request_budget_keep_full_stream(self):
        for kwargs in [dict(enabled=False), dict(short=True), dict(budget=1)]:
            with self.subTest(kwargs=kwargs):
                await self.exercise(**kwargs)
