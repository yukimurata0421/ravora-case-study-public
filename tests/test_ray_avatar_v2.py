from importlib.util import find_spec
from unittest import SkipTest
if any(find_spec(dep) is None for dep in ('av', 'numpy', 'PIL', 'websocket')):
    raise SkipTest('Install the youtube-live extras for media tests.')

from dataclasses import replace
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import threading
import tomllib
import unittest
from unittest.mock import patch
import wave

import numpy as np

from ravora import host_text, ray_v2, ray_v2_voice, spoken_language
from ravora.live_avatar import bind_program_avatar
from ravora.live_media import Clip, SAMPLES, Stage
from ravora.settings import ProviderSettings, SettingsError

ROOT = Path(__file__).resolve().parents[1]
CONFIG = tomllib.loads((ROOT/'examples/studio-nvenc.toml').read_text())


class RayV2Tests(unittest.TestCase):
    def setUp(self):
        from ravora import youtube_live
        self.settings = replace(ProviderSettings(), mode='cloud', api_enabled=True, comment_source='twitch',
                                memory_enabled=False, twitch_ja_tts='aivis', twitch_en_tts='kokoro')
        self.profiles = youtube_live.program_profiles(self.settings, CONFIG, twitch=True)
        self.voice = self.profiles['ja'][2]

    def test_assets_pinned_at_startup(self):
        server = SimpleNamespace()
        bind_program_avatar(server,ROOT,CONFIG)
        self.assertEqual(server.avatar_manifest['type'],'ray-v2')
        self.assertEqual(sum(name.endswith('.png') for name in server.program_model),27)
        with self.assertRaisesRegex(SettingsError,'ASSET_CHANGED'):
            bind_program_avatar(server,ROOT,dict(program_avatar=dict(renderer='ray-v2',bundle_sha256='bad')))

    def test_slot_start_preserves_kanon_profile(self):
        from ravora.conversation import ConversationBridge, MemoryStore
        from ravora.input_pipeline import InputPipeline
        from ravora.live_program import LiveProgram
        from ravora.providers import FixtureReaction
        from ravora.safety import TurnFence
        from ravora.what_if_board import WhatIfBoard, select_prompt
        from ravora import youtube_live
        old = youtube_live.program_profiles(self.settings,{},twitch=True)
        self.assertEqual(old['ja'][2].sample_rate,24000)
        self.assertIs(type(old['en'][2]),type(self.profiles['en'][2]))
        s,text,voice = self.profiles['ja']
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = MemoryStore(root/'main.db')
        bridge = ConversationBridge(s,store,root,TurnFence(),threading.RLock(),providers=(text,FixtureReaction(),voice))
        pipe = InputPipeline(s,store,bridge,[])
        app = LiveProgram(pipe,root,reply_profiles=self.profiles,prefetch=True,interrupt_initiatives=True,
                          what_if_board=WhatIfBoard(select_prompt(0)),reply_extension=True,initiative_language='ja')
        self.addCleanup(app.close)
        with patch('socket.create_connection',side_effect=AssertionError('unexpected network')):
            self.assertFalse(app.speech_policy.host_speaking(app))
        self.assertIs(self.voice,app.reply_profiles['ja'][2])
        self.assertFalse(voice.streams_program_pcm)
        self.assertEqual(voice.sample_rate,44100)

    def test_jev_continuous_scores_even_for_neutral_label(self):
        for expected,values in dict(smile=(.8,.25,.2),shy=(.6,.5,.2),tease=(.18,.5,.25,.82),
                                    allure=(.48,.45,.2),surprise=(.4,.8,.2),troubled=(.1,.3,.61),
                                    soft_smile=(.52,.3,.2),neutral=(.2,.2,.2)).items():
            scores = dict(zip(('joy','surprise','concern','playful'),values))
            self.assertEqual(ray_v2.pose('neutral','none',scores,True)['preset'],expected)

    def test_mouth_uses_dry_pcm_and_closes_during_reverb(self):
        clip = Clip('Ray','お',pcm=np.full(SAMPLES,8000,'<i2').tobytes(),
                    mouth_plan=[dict(shape='O',start=0.,end=.1)])
        clip.playout_pcm *= 2
        clip.take()
        stage = Stage(speaker='Ray')
        self.assertGreater(ray_v2.controls(stage,clip)[1],.5)
        self.assertGreater(ray_v2.controls(stage,clip)[3],.5)
        self.assertEqual(ray_v2.controls(stage,clip,lead_frames=1)[1],0.)
        self.assertEqual(ray_v2.controls(Stage(),clip)[1],0.)
        clip.take()
        self.assertEqual(ray_v2.controls(stage,clip)[1],0.)

    def test_known_frequencies_shift_and_do_not_clip(self):
        for n in (17498,44100,103939):
            t = np.arange(n)/44100
            y = ray_v2_voice.pitch_down(np.rint(32767*np.sin(2*np.pi*288*t)).astype('<i2'))
            self.assertLessEqual(np.max(abs(y.astype(int))),31650)
            freq = np.argmax(abs(np.fft.rfft(y*np.hanning(len(y)),n=441000)))/10
            self.assertAlmostEqual(12*np.log2(freq/288),-.8,delta=.005)
            self.assertAlmostEqual(len(y)/n,2**(.8/12),delta=.0001)

    def test_split_synthesis_keeps_vowel_offsets_at_adjusted_pace(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        output = root/'reply.wav'
        samples = np.full(44100,6000,'<i2')
        buf = io.BytesIO()
        with wave.open(buf,'wb') as wav:
            wav.setparams((1,2,44100,0,'NONE',''))
            wav.writeframes(samples.tobytes())
        voice = self.voice.with_pace(.82)
        def post(endpoint,params,body,limit):
            if endpoint=='/audio_query':
                return json.dumps(dict(accent_phrases=[dict(moras=[dict(vowel=v,vowel_length=0)
                                                                    for v in 'aiueo'])])).encode()
            query = json.loads(body)
            self.assertAlmostEqual(query['speedScale'],.82*2**(.8/12),places=5)
            self.assertEqual((query['intonationScale'],query['pitchScale'],query['outputSamplingRate']),(.95,0,44100))
            return buf.getvalue()
        voice._post = post
        result = spoken_language.split_reply_audio('あいうえお、あいうえお。',output,voice.create)
        self.assertEqual(''.join(p['shape'] for p in result['mouth_plan']),'AIUEOAIUEO')
        self.assertAlmostEqual(result['mouth_plan'][5]['start'],result['duration']/2)
        with wave.open(str(output)) as wav:
            self.assertEqual(wav.getframerate(),44100)
            self.assertAlmostEqual(wav.getnframes()/44100,result['duration'])
        query = dict(accent_phrases=[dict(moras=[dict(vowel='e',consonant_length=.2,vowel_length=.7)])])
        ray_v2_voice.configure(query,1)
        plan = ray_v2_voice.mouth_plan(query,samples)
        self.assertGreater(plan[0]['start'],.2)
        self.assertLess(plan[0]['end'],1.)

    def test_missing_recording_uses_configured_profile(self):
        self.enterContext(patch.object(spoken_language, "ASSETS", Path(self.enterContext(tempfile.TemporaryDirectory()))))
        for kind in (*spoken_language.FIXED, *spoken_language.CLARIFICATIONS):
            self.assertIs(spoken_language.fixed_reply(kind, 'ja', self.voice)[1], self.voice)
        for line in host_text.public_lines():
            self.assertIs(host_text.recorded(self.voice, line), self.voice)
