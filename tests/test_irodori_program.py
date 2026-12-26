"""配信用48 kHzの先頭と確定WAVを、同じ番組クロックで照合する。"""
import importlib.util
import unittest
if not importlib.util.find_spec('av') or not importlib.util.find_spec('numpy') or not importlib.util.find_spec('requests'):
    raise unittest.SkipTest('Install the youtube-live extra for this integration test.')

from contextlib import ExitStack
from dataclasses import replace
import io
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid
import wave

from ravora.conversation import ConversationBridge, MemoryStore
from ravora.input_pipeline import InputPipeline
from ravora.irodori_speech import IrodoriSpeech, REPLIES
from ravora.providers import ProviderError
from ravora.ray_acting import BEATS
from ravora.ray_character import public_fixture
from ravora.safety import TurnFence
from ravora.settings import ProviderSettings
from ravora.turn_audio import SpeculativeLead
from support import Reaction
from test_youtube_live import av, microphone_wav

if av:
    import numpy as np
    from ravora.live_media import RATE, SILENCE, SpeechPrefix
    from ravora.live_program import LiveProgram
    from ravora.live_reverb import DEFAULT_RAY_REVERB_MIX, RayReverb


class NativePackets(unittest.TestCase):
    def test_unverified_candidate_is_silent_and_never_retried_after_partial_delivery(self):
        line='ゆっくり考えよう。'
        first,last=b'12'*16000,b'34'*12000
        for outcome in ('success','failed','cancelled','ready'):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as tmp:
                started,finish=threading.Event(),threading.Event()
                def synth(text,acting,publish,**kwargs):
                    publish(first)
                    started.set()
                    if not finish.wait(2):
                        raise TimeoutError
                    if outcome=='failed':
                        raise OSError
                    publish(last)
                turn=SimpleNamespace(current=lambda:True,deadline=time.monotonic()+3,
                                     controller=SimpleNamespace(clock=time.monotonic))
                voice=IrodoriSpeech(ProviderSettings())
                speculative=SpeculativeLead(line,voice,tmp,stream=True)
                target=Path(tmp)/'confirmed.wav'
                heard=[]
                def sink(packet):
                    self.assertFalse(target.exists())
                    heard.append(packet)
                    finish.set()
                with patch('ravora.irodori_speech.render',synth):
                    worker=threading.Thread(target=speculative.render)
                    worker.start()
                    try:
                        self.assertTrue(started.wait(2))
                        self.assertIsNone(speculative.adopt(turn,'やっぱり中止。',voice,target,sink))
                        mismatch=IrodoriSpeech(ProviderSettings())
                        mismatch.acting='aside'
                        self.assertIsNone(speculative.adopt(turn,line,mismatch,target,sink))
                        self.assertFalse(heard or target.exists())
                        if outcome=='failed':
                            with self.assertRaisesRegex(ProviderError,'PARTIAL_TTS_FAILED'):
                                speculative.adopt(turn,line,voice,target,sink)
                            self.assertEqual(heard,[first])
                            self.assertFalse(target.exists())
                        elif outcome=='cancelled':
                            turn.current=lambda:False
                            self.assertIsNone(speculative.adopt(turn,line,voice,target,sink))
                            self.assertFalse(heard or target.exists())
                        else:
                            if outcome=='ready':
                                finish.set()
                                worker.join(2)
                            timing=speculative.adopt(turn,line,voice,target,sink)
                            self.assertEqual(heard,[first,last] if outcome=='success' else [])
                            self.assertEqual(timing['duration'],len(first+last)/96000)
                            with wave.open(str(target)) as audio:
                                self.assertEqual(audio.readframes(audio.getnframes()),first+last)
                    finally:
                        finish.set()
                        worker.join(2)
                        self.assertFalse(worker.is_alive())

    def test_first_callback_precedes_completion_pause_is_fixed_once(self):
        v = IrodoriSpeech(ProviderSettings())
        v.enable_ray_v2()
        v.acting = next(name for name, beat in BEATS.items() if beat)
        v.pause_deadline = float('inf')
        first = b'\x11\x12'*20000
        last = b'\xff\x7f'*9000
        packets = []
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)/'speech.wav'
            def synth(text, acting, publish, **kwargs):
                self.assertEqual(kwargs['rate'], 48000)
                publish(bytes(800))
                self.assertFalse(packets)
                publish(first)
                self.assertEqual(len(packets),1)
                self.assertFalse(target.exists())
                v.pause_deadline = 0
                publish(last)
            with patch('ravora.irodori_speech.render',synth):
                result = v.create('聞いているよ。',target,on_pcm=packets.append)
            pause = round(BEATS[v.acting]*48000)
            self.assertEqual(packets,[bytes(2*pause+800)+first,last])
            with wave.open(str(target)) as source:
                self.assertEqual(source.getframerate(),48000)
                self.assertEqual(source.readframes(source.getnframes()),b''.join(packets))
                self.assertEqual(source.getnframes()/48000,result['duration'])
            self.assertEqual(result['pause_ms'],round(pause/48))

    def test_empty_odd_or_silent_first_packet_is_never_playable(self):
        v = IrodoriSpeech(ProviderSettings())
        for packet in (b'',b'\0',bytes(90000)):
            received = []
            with self.subTest(size=len(packet)), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp)/'speech.wav'
                def synth(text, acting, publish, **kwargs):publish(packet)
                with patch('ravora.irodori_speech.render',synth), self.assertRaises(ProviderError):
                    v.create('聞いているよ。',path,on_pcm=received.append)
                self.assertFalse(received or path.exists())


@unittest.skipUnless(av, 'live extra required')
class NativeProgram(unittest.TestCase):

    def test_multipage_waits_and_rate_is_explicit(self):
        prefix = SpeechPrefix('星の名前をひとつ教えて。'*36, sample_rate=RATE)
        self.assertFalse(prefix.single_page)
        prefix.feed(b'\x00\x10'*RATE)
        self.assertIsNone(prefix.take())
        self.assertTrue(prefix.matches(prefix.text, b'\x00\x10'*RATE))
        with self.assertRaises(ValueError):
            SpeechPrefix('不正なレート',sample_rate=44100)
        prefix = SpeechPrefix('内緒だよ。',sample_rate=RATE,acting='aside',close_up=True)
        pcm = b'\x00\x10'*16000
        prefix.feed(pcm)
        clip = prefix.take()
        self.assertEqual((clip.acting,clip.close_up,clip.pcm),('aside',True,pcm))
        self.assertFalse(prefix.matches('違う台詞。',pcm))
        self.assertFalse(prefix.matches(prefix.text,pcm[:-2]))
        self.assertTrue(prefix.matches(prefix.text,pcm))

    def run_program(self, outcome, mix):
        line = '星の話をしよう。'
        class Reply:
            def stream(self,*args):yield public_fixture(line)
            stream.ray_public_output = True
        sound = (np.sin(2*np.pi*440*np.arange(RATE*2+971)/RATE)*8000).astype('<i2').tobytes()
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            root = Path(tmp)
            first, finish = threading.Event(), threading.Event()
            settings = replace(ProviderSettings(),language='ja-JP',memory_enabled=False,character_initiative_enabled=False)
            voice = IrodoriSpeech(settings)
            requests = []
            def synth(text, acting, publish, **kwargs):
                requests.append(text)
                publish(sound[:36000])
                first.set()
                if not finish.wait(5):raise TimeoutError
                if outcome == 'failed':raise OSError('truncated')
                publish(sound[36000:])
            stack.enter_context(patch('ravora.irodori_speech.render', synth))
            store = MemoryStore(root/'live.db')
            bridge = ConversationBridge(settings,store,root,TurnFence(),threading.RLock(),
                                        providers=(Reply(),Reaction(),voice))
            program = LiveProgram(InputPipeline(settings,store,bridge,[]),root,ray_reverb_mix=mix)
            stack.callback(program.close)
            stack.callback(finish.set)
            with patch.object(program.stt,'transcribe',return_value={'speech':True,'text':'星の話をして。'}):
                program.submit_audio(uuid.uuid4().hex,microphone_wav(),already_aired=True)
            heard, monitor = [], {}
            def tick():
                stage,pcm = program.next_frame()
                if stage.speaker == 'Ray':
                    heard.append(pcm)
                    self.assertEqual(stage.caption,line)
                if program.monitor:
                    name,wav = program.monitor
                    with wave.open(io.BytesIO(wav)) as item:
                        self.assertEqual(item.getframerate(),RATE)
                        monitor[name]=item.readframes(item.getnframes())
                program.encoded(stage)
            tick()
            token = program.token
            self.assertTrue(first.wait(3),program.last_error)
            self.assertIsNotNone(program.prefix)
            self.assertFalse(bridge.claim(token,0))
            target = root/(token['turn_id']+'-0.wav')
            self.assertFalse(target.exists())
            for _ in range(10):tick()
            self.assertEqual(len(heard),10)
            self.assertEqual(program.completed,0)
            if outcome=='cancelled':program.pipeline.cancel()
            finish.set()
            bridge.worker.join(4)
            self.assertFalse(bridge.worker.is_alive())
            self.assertEqual(requests,[line])
            if outcome=='mismatch':
                data = target.read_bytes()
                target.write_bytes(data[:-1]+bytes([data[-1]^1]))
            for _ in range(90):
                tick()
                if program.token is None:break
            self.assertIsNone(program.token)
            with store.connect() as db:
                played, = db.execute('SELECT played FROM conversation_turns WHERE turn_id=?',(token['turn_id'],)).fetchone()
            self.assertEqual(played,int(outcome=='success'))
            self.assertEqual(program.completed,int(outcome=='success'))
            if outcome=='success':
                expected=RayReverb(mix).render(sound,final=True) if mix else sound
                self.assertEqual(b''.join(monitor.values()),expected)
                self.assertEqual(b''.join(heard),expected+bytes(-len(expected)%len(SILENCE)))
                self.assertEqual(program.last_latency['prefix_frames'],10)
            else:
                self.assertIsNone(program.monitor)
                self.assertFalse(program.monitor_history)
                self.assertEqual(len(heard),10)
                if outcome=='mismatch':self.assertEqual(program.last_error,'PROGRAM_PCM_MISMATCH')

    def test_encoded_audio_and_monitor_have_one_copy(self):
        for mix in (0.,DEFAULT_RAY_REVERB_MIX):
            with self.subTest(mix=mix):self.run_program('success',mix)

    def test_late_failure_interruption_and_wrong_file_do_not_ack(self):
        for outcome in ('failed','cancelled','mismatch'):
            with self.subTest(outcome=outcome):self.run_program(outcome,0.)
