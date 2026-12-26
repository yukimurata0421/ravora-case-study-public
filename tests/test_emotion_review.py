import importlib.util
import unittest
if not importlib.util.find_spec('numpy'):
    raise unittest.SkipTest('Install the youtube-live extra for this integration test.')

import asyncio
import base64
from concurrent.futures import Future
from dataclasses import replace
import http.client
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

import numpy as np

from ravora.cohost import Cohost
from ravora.conversation import MemoryStore
from ravora.developer_http import DeveloperHTTP
from ravora.edge_grpc import pcm_wave
from ravora.emotion_review import DAY, EmotionReview, eligible
from ravora.fast_voice import FastVoiceSession
from ravora.fast_voice_server import FastVoiceServer, MockVoiceClients
from ravora.host_acoustics import Analysis, Analyzer, Features
from ravora.host_ser import Head
from ravora.live_http import LiveHandler
from ravora.settings import ProviderSettings
from ravora.voice_evaluation import EvaluationConfig, VoiceEvaluation


TEXT = 'うーん、もう一度やってみる？'
PCM = (np.sin(np.arange(16000) * (2*np.pi*160/16000))*5000).astype('<i2').tobytes()
AUDIO = pcm_wave(PCM, 16000)
F = Features(.1, -22, 106, 4.2, 'level', 1.1, 120, False, False, False)
P = np.array([.43, 0, 0, .57, 0, 0, 0])


def vector(n=0):
    x = np.zeros(1536, dtype='f')
    x[n] = 1
    return x


def job_for(review, n=0, *, f=F):
    job = Analysis()
    job.set_result((f, 4))
    job.ser = Future()
    candidate = review.match(job.ser, vector(n), P)
    job.ser.set_result((candidate, 'ready' if candidate else 'uncertain', 10))
    return job


def snapshot(review):
    return review.request('list', '', '')


def request_http(port, secret, action='list', key='', label=''):
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=3)
    try:
        conn.request('POST', '/v1/host/emotion-review', json.dumps(dict(action=action, key=key, label=label)),
                     {'Authorization': 'Bearer '+secret, 'Content-Type': 'application/json'})
        reply = conn.getresponse()
        return reply.status, reply.read()
    finally:
        conn.close()


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.now = 14*3600 + 3500
        self.r = EmotionReview(self.root, 'owner', 'console', clock=lambda: self.now)

    def offer(self, n=0, text=TEXT, f=F):
        self.r.played(job_for(self.r, n, f=f), text, AUDIO).join(2)
        self.assertFalse(self.r.error)

    def test_no_automatic_labels_replay_then_relabel_or_remove(self):
        self.offer()
        pending = snapshot(self.r)['pending']
        self.assertEqual(len(pending), 1)
        self.assertEqual(self.r.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.r.path.parent.stat().st_mode & 0o777, 0o700)
        key = pending[0]['id']
        self.assertEqual(pending[0]['pair'], ['happy', 'anger'])
        counts = self.r.request('counts', '', '')
        self.assertEqual(counts, dict(learned_count=0, pending_count=1, error=False))
        self.assertEqual(base64.b64decode(self.r.request('audio', key, '')['audio']), AUDIO)
        self.assertFalse(Analyzer.collect(job_for(self.r))[0].expression)
        for invalid in ['bad', 'read', True, {}, None, '喜び']:
            with self.assertRaises(ValueError):
                self.r.request('set', key, invalid)
        data = self.r.request('set', key, 'annoyed')
        self.assertFalse(data['pending'])
        self.assertNotIn(TEXT.encode(), self.r.path.read_bytes())
        self.assertNotIn(b'RIFF', self.r.path.read_bytes())
        with self.assertRaises(ValueError):
            self.r.request('set', key, 'happy')
        with self.assertRaises(ValueError):
            self.r.request('audio', key, '')
        new = EmotionReview(self.root, 'owner', 'console', clock=lambda: self.now)
        features, metrics = Analyzer.collect(job_for(new))
        self.assertEqual(features.expression, 'annoyed')
        self.assertNotIn('annoyed', str(metrics))
        self.assertFalse(Analyzer.collect(job_for(new, 1))[0].expression)
        self.assertIn('軽い不満', Cohost('F').plan(TEXT, 1, features).prompt())
        self.assertFalse(Cohost('F').plan('いじるのはやめて', 1, features).delivery_candidate)
        changed = new.request('set', data['learned'][0]['id'], 'plain')
        self.assertEqual(Analyzer.collect(job_for(self.r))[0].expression, 'plain')
        new.request('forget', changed['learned'][0]['id'], '')
        self.assertFalse(Analyzer.collect(job_for(new))[0].expression)

    def test_daily_cap_skipped_slots_expiry_and_separation(self):
        self.offer()
        self.offer(1)  # 同じ文
        self.offer(0, '同じ音声です')
        data = snapshot(self.r)
        self.assertEqual(len(data['pending']), 1)
        for developer, channel in [('owner', 'studio/host'), ('other', 'console')]:
            r = EmotionReview(self.root, developer, channel)
            self.assertFalse(snapshot(r)['pending'])
            with self.assertRaises(ValueError):
                r.request('set', data['pending'][0]['id'], 'happy')
        self.r.request('forget', data['pending'][0]['id'], '')
        for i in range(1, 6):
            self.offer(i, '次の話題その'+str(i))
        self.assertEqual(len(snapshot(self.r)['pending']), 2)
        self.now += 120  # JST日付の切り替わり
        for i in range(6, 10):
            self.offer(i, '次はどれかな'+str(i))
        self.now += DAY
        self.offer(10, 'まだ大丈夫かな')
        self.assertEqual(len(snapshot(self.r)['pending']), 5)
        self.now += 7*DAY
        self.assertFalse(snapshot(self.r)['pending'])
        self.assertNotIn(b'RIFF', self.r.path.read_bytes())

    def test_repeat_review_does_not_close_a_raw_database_descriptor(self):
        self.offer()
        with patch('os.open',side_effect=AssertionError('raw fd')):
            self.assertEqual(len(snapshot(self.r)['pending']), 1)

    def test_supervised_dynamic_user_reuses_only_private_state_group(self):
        self.root.chmod(0o2770)
        self.offer()
        self.assertEqual(self.r.path.stat().st_mode & 0o777, 0o660)
        self.assertEqual(self.r.path.parent.stat().st_mode & 0o2777, 0o2770)
        with patch('ravora.emotion_review.os.geteuid', return_value=98765):
            self.assertEqual(len(snapshot(self.r)['pending']), 1)
        self.r.path.parent.chmod(0o2775)
        with self.assertRaises(OSError):
            snapshot(self.r)

    def test_weak_sensitive_or_undecided_turn_cannot_train(self):
        for text in ('秘密鍵は内緒です', 'オフレコで、記録しないで', 'やめてよ', '相談したい', '電話番号です', 'ok'):
            self.assertFalse(eligible(text), text)
            self.offer(text=text)
        self.offer(f=replace(F, voiced_fraction=.4))
        orphan = EmotionReview(self.root, 'other', 'console')
        self.r.played(job_for(orphan), TEXT, AUDIO).join(2)
        self.assertFalse(snapshot(self.r)['pending'])
        self.assertFalse(snapshot(self.r)['learned'])
        head = Head(np.zeros((1536,7)), np.array([1.,0,0,0,0,0,0]), vector()[None,:], 10)
        def forbid(*unused):
            self.fail('確信時・対象外で訂正候補を作成')
        self.assertEqual(head.predict(vector(), review=forbid), 'anger')
        self.assertFalse(head.predict(vector(3), review=forbid))
        self.assertFalse(replace(head, bias=head.bias[::-1]).predict(vector(), review=forbid))
        future = Future()
        self.assertFalse(self.r.match(future, vector(), np.ones(7)/7))
        self.assertFalse(hasattr(future, 'uncertain'))

    def test_late_job_uses_original_turn_and_nearby_conflicts_abstain(self):
        job = Analysis()
        job.ser = Future()
        self.r.match(job.ser, vector(), P)
        self.assertEqual(Analyzer.collect(job)[1]['status'], 'late')
        thread = self.r.played(job, TEXT, AUDIO)
        job.set_result((F, 10))
        job.ser.set_result(('', 'uncertain', 60))
        thread.join(2)
        key = snapshot(self.r)['pending'][0]['id']
        self.r.request('set', key, 'happy')
        another = vector() * .999 + vector(2) * np.sqrt(1-.999**2)
        self.r._offer('別の日の発話', None, another.astype('<f4').tobytes(), ('happy', 'anger'))
        self.r.request('set', snapshot(self.r)['pending'][0]['id'], 'anger')
        self.assertFalse(self.r.match(Future(), vector(), P))

    def test_unclassified_short_reply_and_absent_model(self):
        future = Future()
        self.assertFalse(self.r.short_reply(future, replace(F, span_st=1)))
        self.assertFalse(self.r.short_reply(future, replace(F, speech_seconds=6)))
        self.assertFalse(hasattr(future, 'uncertain'))
        self.r.short_reply(future, F)
        _, raw, pair = future.uncertain
        self.r._offer(TEXT, AUDIO, raw, pair)
        row = snapshot(self.r)['pending'][0]
        self.assertEqual(row['pair'], [])
        self.r.request('set', row['id'], 'irony')
        self.assertEqual(self.r.short_reply(Future(), replace(F, pitch=106.2)), 'irony')
        self.assertFalse(self.r.short_reply(Future(), replace(F, pitch=155)))
        self.assertFalse(self.r.short_reply(Future(), None))
        self.assertTrue(self.r.for_console(SimpleNamespace(status='failed'), 'counts', '', '')['unavailable'])

    def test_live_api_requires_operator_and_does_not_return_audio_in_list(self):
        self.offer()
        program = SimpleNamespace(mic=None, cohost=SimpleNamespace(analyzer=Analyzer(review=self.r)))
        server = DeveloperHTTP(program, 'owner', 0, handler=LiveHandler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.assertEqual(request_http(server.server_port, 'viewer')[0], 401)
        status, body = request_http(server.server_port, 'owner')
        self.assertEqual(status, 200)
        self.assertLess(len(body), 2048)
        key = json.loads(body)['pending'][0]['id']
        self.assertEqual(request_http(server.server_port, 'viewer', 'audio', key)[0], 401)
        self.assertEqual(request_http(server.server_port, 'owner', 'set', key, 'irony')[0], 200)
        self.assertEqual(request_http(server.server_port, 'owner', 'audio', key)[0], 400)

    def test_reconfiguration_changes_scope_even_if_variant_is_unchanged(self):
        from ravora.studio_operator import configure
        program = SimpleNamespace(reply_profiles={}, pipeline=SimpleNamespace(
            s=SimpleNamespace(mode='cloud', developer_id='dev'),
            inbox=SimpleNamespace(store=SimpleNamespace(path=self.root/'db'))))
        voice = dict(operator_name='speaker', cohost_variant='F', evaluation=dict(enabled=True, emotion_review=True))
        configure(program, voice)
        first = program.cohost.analyzer.review
        configure(program, dict(voice, operator_name='guest'))
        self.assertNotEqual(program.cohost.analyzer.review.path, first.path)
        configure(program, dict(voice, evaluation=dict(enabled=False, emotion_review=True)))
        self.assertIsNone(program.cohost.analyzer.review)
        program.pipeline.s.mode = 'offline'
        configure(program, voice)
        self.assertIsNone(program.cohost.analyzer.review)


class VoiceIntegration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch('ravora.early_reaction.EarlyReactions._classify',
                                return_value=({'reaction':'neutral'}, {})))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = MemoryStore(self.root/'conversation.sqlite3')
        self.recorder = VoiceEvaluation(self.root/'evaluation', EvaluationConfig(emotion_review=True), mode='cloud')
        self.addCleanup(self.recorder.close)
        self.s = ProviderSettings(memory_enabled=False, api_enabled=True, stt_api_enabled=True,
                                  early_reaction_enabled=False, character_initiative_enabled=False)
        self.client = MockVoiceClients()
        self.server = FastVoiceServer(self.s, self.store, self.root, clients=self.client,
                                      evaluation=self.recorder, mode='cloud')
        self.review = self.server.analyzer.review

    async def test_private_audio_gate_and_playback_to_next_generation(self):
        events, prompts = [], []
        async def send(value):
            events.append(value)
        async def pcm(token, data):
            pass
        async def generate(text, **kwargs):
            prompts.append(kwargs['prompt'])
            yield 'わかった。'
        self.client.generate = generate
        session = FastVoiceSession(self.s, self.store, self.root, self.client, send, pcm, evaluation=self.recorder)
        self.addAsyncCleanup(session.close)
        session.analyzer = self.server.analyzer
        def complete(data):
            self.assertEqual(data, AUDIO)
            return job_for(self.review)
        session.analyzer.start = complete
        async def speak():
            key = uuid.uuid4().hex
            await session.start_audio(key, 'ja-JP')
            for i in range(0, len(PCM), 3200):
                await session.audio_chunk(key, PCM[i:i+3200])
                await asyncio.sleep(0)
            await session.end_audio(key)
            await asyncio.wait_for(session.task, 4)
            self.assertEqual(session.phase, 'generated', events[-2:])
        await speak()
        self.assertFalse(session.played(session.token, session.expected_frames-1))
        await session.cancel()
        self.assertFalse(snapshot(self.review)['pending'])
        await speak()
        self.assertFalse(snapshot(self.review)['pending'])
        self.assertTrue(session.played(session.token, session.expected_frames))
        for _ in range(50):
            if snapshot(self.review)['pending']:
                break
            await asyncio.sleep(.02)
        key = snapshot(self.review)['pending'][0]['id']
        self.review.request('set', key, 'annoyed')
        await speak()
        self.assertIn('声の表出候補は「軽い不満」', prompts[-1])
        self.assertNotIn('声の表出候補は', prompts[-2])
        await session.cancel()
        await session.start_text(uuid.uuid4().hex, '別件だけど、明日は？', language='ja-JP')
        await session.task
        self.assertNotIn('声の表出候補は', prompts[-1])

    async def test_fast_http_authentication_and_no_mock_learning(self):
        self.assertIsNone(FastVoiceServer(self.s, self.store, self.root, mode='mock',
                                          evaluation=self.recorder).analyzer)
        with patch.object(Analyzer, 'warmup'):
            await self.server.start()
        self.addAsyncCleanup(self.server.close)
        port = self.server.port
        self.assertEqual((await asyncio.to_thread(request_http, port, 'other'))[0], 401)
        self.assertEqual((await asyncio.to_thread(request_http, port, self.server.secret))[0], 200)
        self.assertEqual((await asyncio.to_thread(request_http, port, self.server.secret, 'set', 'bad', 'read'))[0], 400)
