"""開発用の表情はマイク、発話の確定、検査済み音声の許可とは独立。"""
from array import array
import asyncio
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

from ravora.conversation import MemoryStore
from ravora.edge_grpc import EdgeError
from ravora.fast_voice import FastVoiceSession
from ravora.listening_face import FaceSender, ListeningFace, listening_expression
from ravora.settings import ProviderSettings
from test_host_pipeline import PreviewEdge, sound
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))

from ravora.edge_grpc import pcm_wave


def blocks(ms, amplitude=0):
    return array('h', [amplitude]) * (ms*16)


class ListeningTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.face = ListeningFace('preview', self.events.append)

    def cues(self):
        return [(e['cue'], e['at_ms']) for e in self.events]

    def test_fractional_frames_and_noise_do_not_accumulate(self):
        self.face.feed(blocks(1000, 80) + blocks(40, 1500) + blocks(410, 47))
        self.assertFalse(self.events)
        self.face.feed(blocks(10, 99) + blocks(73, 1800))
        self.assertEqual(self.cues(), [('attention',1520)])
        self.face.feed(blocks(7, 1800) + blocks(199, 10))
        self.assertEqual(self.cues()[-1], ('soften',1700))
        self.face.feed(blocks(1))
        self.assertEqual(self.cues()[-1], ('pause',1740))
        self.assertFalse(self.events[-1]['nod'])

    def test_long_breath_is_not_a_turn(self):
        self.face.feed(blocks(1500, 3000)+blocks(1700))
        self.assertTrue(self.events[-1]['nod'])
        self.assertNotIn('think', dict(self.cues()))
        self.face.feed(blocks(100, 3000)+blocks(200))
        self.assertEqual(self.cues()[-3:], [('resume',3260),('soften',3460),('pause',3500)])
        self.assertFalse(self.events[-1]['nod'])
        self.face.seal()
        self.assertEqual(self.events[-1]['quiet_ms'],200)
        self.face.feed(blocks(1000, 3000))
        self.assertEqual(self.events[-1]['cue'],'seal')

    def test_voiced_time_crosses_breaths_but_resets_after_a_nod(self):
        self.face.feed((blocks(1400, 3000) + blocks(240)) * 3)
        pauses = [e['nod'] for e in self.events if e['cue']=='pause']
        self.assertEqual(pauses, [False, True, False])
        # 直前の1.4秒は間隔制限にかかったが、次の0.1秒に合算する。
        self.face.feed(blocks(1500) + blocks(100, 3000) + blocks(200))
        self.assertTrue(self.events[-1]['nod'])
        self.face.feed(blocks(3200) + blocks(100, 3000) + blocks(200))
        self.assertFalse(self.events[-1]['nod'])

    def test_nod_cooldown_and_manual_stop(self):
        self.face.feed(blocks(1500, 3000) + blocks(200))
        self.face.feed(blocks(1500, 3000) + blocks(200))
        self.assertEqual([e['nod'] for e in self.events if e['cue']=='pause'], [True, False])
        self.face.feed(blocks(1400) + blocks(100, 3000))
        self.face.seal()
        self.assertTrue(self.events[-1]['nod'])
        self.assertEqual(self.events[-1]['quiet_ms'], 0)

    def test_loud_background_and_optional_speech_score(self):
        for score in (None, .01, .88):
            with self.subTest(score=score):
                events=[]
                face=ListeningFace('sound',events.append)
                face.feed(blocks(900,600),speech_probability=score)
                self.assertFalse(events)
                face.feed(blocks(1700,3200)+blocks(900,600),speech_probability=score)
                self.assertEqual([e['cue'] for e in events],['attention','soften','pause'])
                self.assertTrue(events[-1]['nod'])

    def test_noise_or_bad_recognition_cannot_authorize_thinking(self):
        self.face.feed(blocks(500,3000))
        self.face.transcript({'text':'どっちがいいと思う？','stability':'high'})
        self.face.feed(blocks(820))
        self.assertNotIn('think',dict(self.cues()))
        self.face.transcript({'text':'ちょっと待って。','segment_final':True})
        self.assertNotIn('think',dict(self.cues()))

    def test_draft_cannot_outlive_correction_or_resume(self):
        for change in ('resume','correction'):
            with self.subTest(change=change):
                self.setUp()
                text = 'どれがいいと思う？'
                self.face.feed(blocks(900, 3000))
                self.face.transcript({'text':text,'stability':.1})
                self.face.feed(blocks(300))
                self.face.preparing_reply(text)
                self.face.feed(blocks(300))
                self.assertEqual(self.cues()[-1],('think',1500))
                self.face.preview(text, 'surprise')
                self.assertEqual(self.events[-1]['expression'],'surprise')
                if change == 'resume':
                    self.face.feed(blocks(100, 3000))
                else:
                    self.face.transcript({'text':text+'やっぱり違う。'})
                self.face.preview(text, 'joy')
                self.assertEqual([e[0] for e in self.cues() if e[0] in ('preview','withdraw')],['preview','withdraw'])

    def test_steady_request_or_seal_is_required_for_thinking(self):
        self.face.feed(blocks(900, 1600))
        self.face.transcript({'text':'どっちがいいと思う？', 'stability':.95})
        self.face.feed(blocks(580))
        self.assertNotIn('think',dict(self.cues()))
        self.face.feed(blocks(20))
        self.assertEqual(self.cues()[-1],('think',1500))
        self.face.feed(blocks(80,1500))
        self.assertEqual(self.cues()[-1][0],'resume')
        self.face.seal()
        self.assertEqual(self.events[-1]['quiet_ms'],0)

    def test_strict_joy_and_ambiguous_scores(self):
        def face(reaction, **scores):
            return listening_expression(dict(reaction=reaction,scores=scores))
        self.assertEqual(face('joy',joy=.79),'neutral')
        self.assertEqual(face('joy',joy=.92,concern=.81),'neutral')
        self.assertEqual(face('joy',joy=.84,surprise=.69),'joy')
        self.assertEqual(face('concerned',concern=.71,joy=.4),'concerned')
        self.assertEqual(face('surprise',surprise=.73,joy=.72),'neutral')
        self.assertEqual(face('joy'),'neutral')
        self.assertEqual(face('joy',joy=float('nan')),'neutral')
        self.assertEqual(face('joy',joy=True),'neutral')


class FaceSessionTests(unittest.IsolatedAsyncioTestCase):
    def create(self, edge):
        root = self.enterContext(tempfile.TemporaryDirectory())
        store = MemoryStore(Path(root)/'talk.db')
        cfg = ProviderSettings(api_enabled=True,stt_api_enabled=True,memory_enabled=False,
                               voice_speculative=True,monthly_reply_llm_usd=1)
        self.events, self.audio = [], []
        async def receive(message):
            self.events.append(message)
        async def pcm(token, data):
            self.audio.append(data)
        session = FastVoiceSession(cfg,store,root,edge,receive,pcm,dialogue_reactions=True)
        self.addAsyncCleanup(session.close)
        return session

    async def test_wrong_mode_and_language_rejected_before_reservation(self):
        session = self.create(PreviewEdge())
        for language, mode in [('en-US','early'), ('ja-JP','always'),('ja-JP',None)]:
            with self.assertRaisesRegex(EdgeError,'INVALID_LISTENING_FACE'):
                await session.start_audio(uuid.uuid4().hex, language, listening_face=mode)
            self.assertIsNone(session.key)

    async def test_default_and_single_request_limit(self):
        session=self.create(PreviewEdge())
        for mode in (None,'early'):
            if mode:
                # 既存の利用上限が1回なら、確定前の短文で枠を使わない。
                session.s=replace(session.s, early_reaction_max_requests=1)
                session.records.reaction_limit=1
            key=uuid.uuid4().hex
            await session.start_audio(key,'ja-JP',**({'listening_face':mode} if mode else {}))
            self.assertEqual(session.listening_face is None,mode is None)
            self.assertFalse(session.early.short_face)
            await session.audio_chunk(key,sound(100))
            await asyncio.sleep(.02)
            signals=[e for e in self.events if e.get('input_id')==key and e['kind']=='listen_signal']
            self.assertEqual(bool(signals),bool(mode))
            await session.cancel()
            self.assertIsNone(session.listening_face)

    async def test_sound_shows_only_filtered_final_without_a_new_request(self):
        edge = PreviewEdge()
        session = self.create(edge)
        key = uuid.uuid4().hex
        await session.start_audio(key, 'ja-JP', listening_face='sound')
        early = session.early
        self.assertFalse(early.short_face)
        for phase,score in [('partial', .98), ('final', .79), ('final', .91)]:
            await early.emit(dict(kind='reaction',phase=phase,reaction='joy',scores={'joy':score}))
        faces=[e.get('face_reaction') for e in self.events if e['kind']=='reaction']
        self.assertEqual(faces, [None,'neutral','joy'])
        self.assertEqual(sum(early.phase_requests.values()), 0)
        await session.cancel()
        await early.emit(dict(kind='reaction',phase='final',reaction='joy',scores={'joy':1.}))
        self.assertEqual(len([e for e in self.events if e['kind']=='reaction']), 3)

    async def test_early_slot_is_visual_only_and_final_has_its_own_claim(self):
        edge = PreviewEdge()
        edge.text = 'いちにさんしごろ'
        session = self.create(edge)
        calls = []
        class Reaction:
            def __init__(self, settings):
                self.usage = {}
            def classify(self, text, **options):
                calls.append(options)
                return {'reaction':'joy','scores':{'joy':.92}}
        with patch('ravora.early_reaction.JevReaction',Reaction):
            key = uuid.uuid4().hex
            await session.start_audio(key,'ja-JP',listening_face='early')
            early = session.early
            early.offer({'text':'いちにさんしご','stability':.9})
            early.offer({'text':edge.text,'stability':.4})
            await asyncio.sleep(.02)
            self.assertFalse(calls)
            await session.audio_chunk(key,sound(200))
            await session.end_audio(key)
            async with asyncio.timeout(3):
                while not early.emitted:await asyncio.sleep(.005)
            self.assertNotIn('host_delivery',calls[0])
            self.assertIsNone(early.value)
            self.assertFalse(early.delivery)
            reaction = next(e for e in self.events if e['kind']=='reaction')
            self.assertTrue(reaction['visual_only'])
            self.assertEqual(reaction['face_reaction'],'joy')
            await edge.notify(dict(kind='stt_partial',text='違う、ここで終わり。',stability=.99))
            await asyncio.sleep(.02)
            self.assertTrue(any(e.get('cue')=='revise' for e in self.events))
            edge.confirm.set()
            await asyncio.wait_for(session.task,4)
            self.assertEqual(len(calls),2)
            self.assertEqual(calls[-1]['host_delivery'],'final')
            self.assertEqual(session.phase,'generated')
            with session.store.connect() as db:
                claims = list(db.execute('SELECT stage FROM reaction_stage_claims WHERE input_id=?',(session.key,)))
            self.assertCountEqual(claims,[('partial',),('final',)])

    async def test_preview_never_publishes_text_or_audio_until_confirmed(self):
        class Waiting(PreviewEdge):
            async def generate(self, text, **options):
                async for part in super().generate(text,**options):
                    yield part.replace('"joy"','"surprise"')
            generate.ray_public_output = True
        edge = Waiting('やっぱりやめて。')
        session = self.create(edge)
        async def react(controller, text):
            return {'reaction':'neutral'},{}
        with patch('ravora.early_reaction.EarlyReactions._classify', react):
            key = uuid.uuid4().hex
            await session.start_audio(key,'ja-JP',listening_face='preview')
            for data in [sound(100)]*52 + [bytes(3200)]*3:
                await session.audio_chunk(key,data)
                await asyncio.sleep(0)
            await session.end_audio(key)
            await asyncio.wait_for(edge.drafted.wait(),3)
            self.assertFalse(any(x.get('cue')=='preview' for x in self.events))
            await asyncio.sleep(.08)
            preview, = [x for x in self.events if x.get('cue')=='preview']
            self.assertEqual(set(preview),{'kind','at_ms','cue','expression','input_id'})
            self.assertEqual(preview['expression'],'surprise')
            self.assertFalse(self.audio or edge.spoken)
            self.assertFalse(any(e['kind'] in ('text','character_action') for e in self.events))
            edge.confirm.set()
            await asyncio.wait_for(session.task,4)
            self.assertEqual(edge.spoken,['ここでやめるよ。'])
            self.assertTrue(any(e.get('cue')=='withdraw' for e in self.events))
            self.assertEqual([e['expression'] for e in self.events if e['kind']=='character_action'],['neutral'])

    async def test_stalled_visual_channel_is_bounded_and_cancelled(self):
        waiting = asyncio.Event()
        sent = []
        async def send(msg):
            await waiting.wait()
            sent.append(msg)
        sender = FaceSender('old',lambda:True,send)
        for _ in range(100):sender({'cue':'pause'})
        await asyncio.sleep(0)
        self.assertLessEqual(len(sender.pending),8)
        sender.stop()
        await asyncio.gather(sender.task,return_exceptions=True)
        self.assertFalse(sent)
