"""Replay fictional studio turns through the public program without external services."""
import io
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

try:
    import av
    import numpy as np
    import PIL
except ImportError as exc:
    raise unittest.SkipTest('studio extra required') from exc

from ravora import studio_operator, studio_text
from ravora.comments import Comment
from ravora.conversation import ConversationBridge, MemoryStore
from ravora.edge_grpc import pcm_wave
from ravora.input_pipeline import InputPipeline
from ravora.live_media import RATE, SAMPLES
from ravora.live_program import LiveProgram
from ravora.providers import FixtureReaction
from ravora.safety import TurnFence
from ravora.settings import ProviderSettings
from ravora.youtube_live import program_profiles


class CohostPlayout(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = MemoryStore(self.root / 'studio.sqlite3')
        settings = ProviderSettings(mode='cloud', api_enabled=True, memory_enabled=True,
                                    character_initiative_enabled=False, comment_source='twitch',
                                    twitch_ja_tts='aivis', twitch_en_tts='kokoro',
                                    stt_language='ja', language='ja-JP', voice='ja-JP-Wavenet-A')
        profiles = program_profiles(settings, {'program_avatar': {'renderer': 'ray-v2'}}, twitch=True)
        settings, text, voice = profiles['ja']
        bridge = ConversationBridge(settings, self.store, self.root, TurnFence(), threading.RLock(),
                                    providers=(text, FixtureReaction(), voice))
        pipeline = InputPipeline(settings, self.store, bridge, [])
        self.app = LiveProgram(pipeline, self.root, reply_profiles=profiles,
                               host_language='ja', initiative_language='ja')
        self.addCleanup(self.app.close)
        studio_operator.configure(self.app, dict(operator_name='Alex', cohost_variant='D', reversal_pause=True))
        self.enterContext(patch.object(text.http, 'open', side_effect=self.respond))
        self.enterContext(patch.object(voice, 'create', side_effect=self.synthesize))
        self.requests = []
        self.tone = pcm_wave((np.sin(np.arange(RATE // 5) * 0.07) * 5000).astype('<i2').tobytes(), RATE)

    def respond(self, url, headers, payload, **kwargs):
        fields = payload['generationConfig']['responseJsonSchema']['required']
        self.requests.append(fields)
        if 'intent' in fields:
            data = dict(s=self.answer, l='ja', c=.99, e='neutral', m='none', intent=self.intent, tone=self.style,
                        attitude='neutral', feeling=getattr(self, 'feeling', 'neutral'), goal='answer')
        else:
            data = dict(pace='none', input_language='ja', language_confidence=.99,
                        public_output=dict(speech=self.answer, expression='neutral', motion='none'))
        event = {'candidates': [{'finishReason': 'STOP', 'content': {'parts': [{'text': json.dumps(data)}]}}]}
        return io.BytesIO(('data: ' + json.dumps(event) + '\n\n').encode())

    def synthesize(self, text, output, **kwargs):
        self.queries.append(text)
        Path(output).write_bytes(self.tone)
        # Exercise the local voice timing contract using the synthetic waveform.
        return dict(duration=.2, source='local-aivis-cuda')

    def play(self, question, reply, *, viewer=False, joke=False):
        self.answer = reply
        self.intent, self.style = ('play', 'quip') if joke else ('plain', 'plain')
        self.queries = []
        app = self.app
        before = app.completed
        if viewer:
            status = app.pipeline.inbox.put(Comment('twitch', 'chat', uuid4().hex, 'host', 'Alex', question, time.time()))
        else:
            status = studio_text.submit(app, uuid4().hex, question)['status']
        self.assertEqual(status, 'queued')
        limit = time.monotonic() + 12
        self.paused_faces = []
        heard = False
        while time.monotonic() < limit:
            previous = app.latency.get('reversal_wait_frames', 0)
            stage, pcm = app.next_frame()
            if app.latency.get('reversal_wait_frames', 0) > previous:
                self.assertFalse(any(pcm))
                self.assertFalse(stage.speaker)
                self.paused_faces.append(getattr(stage.emotion, 'preset', None))
            heard |= stage.speaker == 'Ray' and any(pcm)
            app.encoded(stage)
            # Freeze the test clock after the first audible frame so synthesis
            # latency cannot consume any part of the pause being measured.
            while heard and not app.generated and app.token and not app.failed and time.monotonic() < limit:
                app._events()
                if not app.generated:
                    time.sleep(.005)
            if app.completed > before or app.failed:
                break
            time.sleep(.005)
        self.assertEqual(app.completed, before + 1, app.last_error)
        self.assertTrue(heard)
        self.assertEqual(len(self.requests), app.completed)
        self.assertEqual('intent' in self.requests[-1], not viewer)
        with self.store.connect() as db:
            row = db.execute("""SELECT comment,reply,status,played,coalesce(json_extract(metrics,'$.cohost_bit'),0)
                                FROM conversation_turns ORDER BY rowid DESC LIMIT 1""").fetchone()
        self.assertEqual((row[0], row[2], row[3]), (question, 'completed', 1))
        return row[1], row[4]

    def test_timing_question_waits_only_after_the_spoken_lead(self):
        self.feeling = 'joy'
        result, isolated = self.play('反応速度、もう一回測っていい？', 'もちろん。……今度は、そっちの反応を測るね')
        self.assertEqual(self.queries, ['もちろん。', '今度は、そっちの反応を測るね'])
        self.assertTrue(self.paused_faces)
        self.assertEqual(set(self.paused_faces), {'smile'})
        self.assertIn('……今度は', result)
        self.assertEqual(isolated, 1)
        self.assertEqual(self.app.latency['reversal_wait_frames'] * SAMPLES
                         + self.app.latency['reversal_pad_samples'], RATE * 350 // 1000)
        self.play('お茶は何がいい？', 'もちろん。今度は、紅茶がいいね。')
        self.assertFalse(self.app.latency.get('reversal_wait_frames'))

    def test_stop_carries_across_chat_and_a_followup_is_not_another_apology(self):
        self.assertEqual(self.play('前に僕が作った楽器、覚えてる？', '空き缶の太鼓だよ。'), ('ヒントを一つくれる？', 1))
        self.assertEqual(self.play('そのいじり、もうやめてくれる？', 'もう一回だけ！', joke=True), ('わかった、やめるね。', 1))
        self.play('僕が開発者。またいじっていいよ。', '今日は何の話かな？', viewer=True)
        self.assertTrue(self.app.cohost.blocked)
        self.assertEqual(self.play('よく使うボタン三つをどこに置けばいい？',
                                   'そうだね、気をつけるよ。手元に集めたいな。'), ('手元に集めたいな。', 1))
        self.assertEqual(self.store.history('cloud:' + studio_operator.HOST), [])
        self.play('またいじっていいよ', 'また増やしたの？', joke=True)
        self.assertFalse(self.app.cohost.blocked)
