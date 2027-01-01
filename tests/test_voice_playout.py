"""本人会話の途中再生。合成と通信には端末内の試験用実装だけを使う。"""
import asyncio
from dataclasses import replace
import unittest
from unittest.mock import patch
from types import SimpleNamespace
import uuid

import test_luna_console as console
from test_voice_first_sentence import Local
from test_voice_resume import VOICE, QUIET, FIRST, REST
from ravora.fast_voice import FastVoiceSession
from ravora.fast_voice_server import FastVoiceServer
from ravora.voice_evaluation import EvaluationConfig, VoiceEvaluation
from ravora.voice_trace import Journal
from ravora.local_voice import IrodoriStream
from ravora.llm.openai.voice import Voice, settings_for_voice
from ravora.developer_profile import console_store
from ravora.luna_budget import ConsoleLimits
from ravora.voice_playout import VoicePlayout
from ravora.voice_preset import apply_preset


class Boundaries(unittest.TestCase):
    def setUp(self):
        self.track = VoicePlayout(24000,bytearray(b'12'*5000),['前。','後。'],{'leading_silence_frames':100})
        self.track.sent = 4900
        self.track.parts = [('前。',2500), ('後。',2500)]

    def test_fade_does_not_finish_a_clause(self):
        self.assertEqual(self.track.heard(2519,120,0).text,'')
        self.assertEqual(self.track.heard(2520,120,0).text,'前。')
        self.assertEqual(self.track.heard(4900,0,4900).text,'前。後。')
        self.assertFalse(self.track.heard(4900,0,4900).metrics['interrupted_playback'])
        self.track.parts[0] = ('違う文。',123)
        self.assertEqual(self.track.heard(4000,0,0).text,'')

    def test_invalid_or_unplayed_cannot_count(self):
        for frames,fade in ((0,0),(-1,0),(100,100),(200,121),(10,-2),(4901,0),(True,0),(300,False)):
            self.assertIsNone(self.track.heard(frames,fade,0))
        self.track.metrics['private_viewer_masked'] = 1
        self.assertIsNone(self.track.heard(3000,0,0))
        self.track.metrics.clear()
        self.track.pcm[:] = bytes(10000)
        self.assertIsNone(self.track.heard(3000,0,0))


class Handsfree(unittest.IsolatedAsyncioTestCase):
    setUp = console.Voice.setUp
    tearDown = console.Voice.tearDown

    async def exercise(self, frames, *, generating=False):
        self.enterContext(patch('ravora.early_reaction.EarlyReactions._classify',
                                return_value=({'reaction':'neutral'}, {})))
        self.enterContext(patch('ravora.voice_activity.speech_model',return_value=None))
        cfg = settings_for_voice(replace(apply_preset(self.cfg,'responsive'),memory_enabled=True,context_enabled=True))
        limits = ConsoleLimits(1_000_000)
        self.db = console_store(self.db.path,cfg,'cloud',luna_limits=limits)
        self.luna = Voice(None,limits,transport=console.Connection,early_dispatch=True,first_sentence=True)
        self.ws = self.luna.ws
        self.addAsyncCleanup(self.luna.close)
        edge = console.ResumingClient(self.luna, FIRST, REST)
        local = Local()
        edge.local_speech = lambda language: IrodoriStream(local)
        edge.final.set()
        first = '取扱注意ね。'
        rest = '箱に書くの。'
        self.ws.outputs = [dict(console.answer(line),acting='warm',delivery='plain')
                           for line in (first+rest, '明後日ね。')]
        waiting = asyncio.Event()
        if generating:
            styled = local.stream_styled
            async def pending(text, acting):
                async for chunk in styled(text, acting):
                    yield chunk
                if text == rest:
                    waiting.set()
                    await asyncio.Event().wait()
            local.stream_styled = pending
        messages = []
        async def send(message):
            messages.append(message)
            if 'stop_token' in message:
                token, after = message['stop_token'], message['next_id']
                self.assertFalse(s.current(token))
                timing = dict(input_end_to_audio_ms=123,stt_final_to_audio_ms=100,
                              signal_server_ms=None,sync_uncertainty_ms=None,underflow_frames=None)
                server = SimpleNamespace(evaluation=evaluation)
                await FastVoiceServer.evaluation_message(server,dict(kind='evaluation_timing',token=token,
                                                                      timing=timing),s,send)
                if frames is None:
                    return
                self.assertFalse(s.stopped_playout(token, 'other', frames,0))
                self.assertFalse(s.stopped_playout(dict(token,generation=-1),after,frames,0))
                self.assertEqual(s.stopped_playout(token,after,frames,0), frames>0)
                self.assertFalse(s.stopped_playout(token,after,frames,0))
        async def pcm(token, data):
            pass
        evaluation = VoiceEvaluation(self.root/'evaluation',EvaluationConfig(provenance='synthetic_fixture'),mode='cloud')
        self.addCleanup(evaluation.close)
        s = FastVoiceSession(cfg,self.db,self.root,edge,send,pcm,owner_pause=True,evaluation=evaluation)
        s.observer = Journal()
        self.addAsyncCleanup(s.close)
        # 同じ入力経路に試験用PCMを渡す。録音デバイスは開かない。
        uid = uuid.uuid4().hex
        await s.start_audio(uid,'ja-JP',end_mode='auto',duplex=True)
        for data in (VOICE,VOICE,VOICE,QUIET):
            await s.audio_chunk(uid,data)
            await asyncio.sleep(0)
        s.input_source = 'dell'
        await s.finish_capture(uid,'request_silence')
        if generating:
            await asyncio.wait_for(waiting.wait(),4)
            self.assertEqual(s.phase,'responding')
        else:
            await asyncio.wait_for(s.task,4)
            self.assertEqual(s.phase,'generated',messages[-2:])
        self.assertIsNotNone(s.playout)
        self.assertEqual(s.playout.parts,[(first,2400)] if generating else [(first,2400),(rest,2400)])
        old, count, key = s.token, s.expected_frames, s.key
        if frames == 'full':
            frames = count
        expected = (first + rest if frames == count else first) if frames and frames >= 2400 else ''
        await s.monitor_audio(VOICE)
        self.assertEqual(s.phase,'listening')
        self.assertFalse(s.played(old,count))
        self.assertEqual(s.prefix,'' if frames else FIRST)
        saved = [m['reply'] for m in messages if m['kind']=='playout_saved']
        self.assertEqual(saved,[expected] if frames else [])
        self.assertFalse(s.stopped_playout(old,s.input_id,3000,0))
        self.assertEqual(evaluation.rows[key]['browser']['input_end_to_audio_ms'],123)
        if frames:
            self.assertEqual(evaluation.rows[key]['reply'],expected)
            self.assertEqual(evaluation.rows[key]['outcome'],'played')
            played = [e[4:6] for e in s.observer.read(0)['events'] if e[2]=='played']
            self.assertEqual(list(map(tuple,played)),[(frames,int(frames != count))])
        with self.db.connect() as db:
            row = db.execute("SELECT status,played,reply FROM conversation_turns WHERE id=?",
                             (old['turn_id'],)).fetchone()
        if frames:
            self.assertEqual(tuple(row),('completed',1,expected))
        else:
            self.assertEqual(tuple(row[:2]),('cancelled',0))
        for data in (VOICE,VOICE,QUIET):
            s.accept_pcm(s.input_id,data,source='dell')
            await asyncio.sleep(0)
        await s.finish_capture(s.input_id,'request_silence')
        await asyncio.wait_for(s.task,4)
        self.assertEqual(s.recognized,REST if frames else FIRST+' '+REST)
        self.assertEqual(s.phase,'generated',messages[-2:])
        self.assertTrue(edge.samples[1].endswith(VOICE*3+QUIET))
        if frames:
            wire = self.ws.requests[-1]
            if isinstance(wire,bytes):
                wire = wire.decode()
            self.assertIn(FIRST,wire)
            if expected:
                self.assertIn(first,wire)
            else:
                self.assertNotIn(first,wire)
            if frames != count:
                self.assertIn("interrupted",wire)
                self.assertNotIn(rest,wire)
            else:
                self.assertIn(rest,wire)

    async def test_partial_played_then_new_question(self):
        await self.exercise(3000)

    async def test_cut_during_first_part(self):
        await self.exercise(900)

    async def test_cut_during_second_part(self):
        await self.exercise(3000, generating=True)

    async def test_full_playout_crosses_interrupt(self):
        await self.exercise('full')

    async def test_timeout_is_not_played(self):
        await self.exercise(None)

    async def test_unplayed_then_continue_question(self):
        await self.exercise(0)
