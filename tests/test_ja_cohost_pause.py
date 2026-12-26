"""日本語の共演者だけに適用する間を、確認済みの文章から実際の再生フレームまで検査する。"""
import importlib.util
import unittest
if not importlib.util.find_spec('av') or not importlib.util.find_spec('numpy') or not importlib.util.find_spec('requests'):
    raise unittest.SkipTest('Install the youtube-live extra for this integration test.')


from dataclasses import replace
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from ravora import studio_operator
from ravora.settings import ProviderSettings


class HostPause(unittest.TestCase):
    question = '反応速度、もう一回図っていい？'
    lead = 'もちろん。'
    tail = '今度は、そっちの反応を測るね'

    def test_exact_reply_and_only_two_parts(self):
        self.assertTrue(studio_operator._MEASURE.fullmatch(self.question))
        self.assertFalse(studio_operator._MEASURE.fullmatch('反応速度を測った？'))
        self.assertEqual(studio_operator.reversal_tail([self.lead, '……' + self.tail]), self.tail)
        for reply in ([self.lead], [self.lead, self.tail, '続き。'], ['残念。', self.tail],
                      [self.lead, '……いま測るね。']):
            self.assertIsNone(studio_operator.reversal_tail(reply))

    def play(self, *, enabled=True, cancel=False, delay=0):
        from ravora import irodori_speech, studio_text
        from ravora.conversation import MemoryStore, ConversationBridge
        from ravora.input_pipeline import InputPipeline
        from ravora.live_media import RATE, SAMPLES
        from ravora.live_program import LiveProgram
        from ravora.live_voice import live_reply_profiles
        from ravora.providers import GeminiStreamConnection
        from ravora.safety import TurnFence
        from support import Reaction

        root = Path(self.enterContext(TemporaryDirectory()))
        settings = replace(ProviderSettings(), comment_source='twitch', memory_enabled=False,
                           character_initiative_enabled=False, twitch_ja_tts='irodori',
                           stt_language='ja', language='ja-JP', voice='ja-JP-Wavenet-A')
        profiles = live_reply_profiles(settings, twitch=True)
        settings, model, voice = profiles['ja']
        voice.enable_ray_v2()
        model.http = GeminiStreamConnection(settings)
        store = MemoryStore(root / 'test.db')
        bridge = ConversationBridge(settings, store, root, TurnFence(), threading.RLock(),
                                    providers=(model, Reaction(), voice))
        app = LiveProgram(InputPipeline(settings, store, bridge, []), root, reply_profiles=profiles,
                          host_language='ja', initiative_language='ja')
        self.addCleanup(app.close)
        studio_operator.configure(app, dict(operator_name='Host', cohost_variant='F', reversal_pause=enabled))

        def respond(url, headers, payload, **kwargs):
            required = payload['generationConfig']['responseJsonSchema']['required']
            body = dict(s=self.lead + '……' + self.tail, e='joy', m='none', l='ja', c=.99, a='clear',
                        intent='plain', attitude='sincere', goal='answer', feeling='joy', tone='happy')
            part = dict(text=json.dumps({k: body[k] for k in required}, ensure_ascii=False))
            event = dict(candidates=[dict(finishReason='STOP', content=dict(parts=[part]))])
            return io.BytesIO(('data: ' + json.dumps(event) + '\n\n').encode())

        gate = threading.Event()
        self.addCleanup(gate.set)
        spoken = []

        def render(text, acting, publish, *, rate, **kwargs):
            self.assertEqual(rate, RATE)
            spoken.append(text)
            if delay and len(spoken) == 2:
                self.assertTrue(gate.wait(5))
            publish(b'\x00\x08' * (SAMPLES * 12))

        self.enterContext(patch.object(model.http, 'open', side_effect=respond))
        self.enterContext(patch.object(irodori_speech, 'render', side_effect=render))
        self.assertEqual(studio_text.submit(app, uuid4().hex, self.question)['status'], 'queued')
        heard = set()
        interrupted = False
        end = time.monotonic() + 6
        while time.monotonic() < end:
            if delay and app.host_turn and app.host_lead_end is not None and not gate.is_set():
                if app.frame * SAMPLES >= app.host_lead_end + delay * SAMPLES:
                    gate.set()
                    app.bridge.worker.join(timeout=2)
            if cancel and app.latency.get('reversal_wait_frames') == 3 and not interrupted:
                app.pipeline.cancel('host_interrupt')
                interrupted = True
            stage, _ = app.next_frame()
            index = getattr(app.clip, 'chunk_index', None)
            if stage.speaker == 'Ray' and index is not None:
                if index == 0 and not delay and index not in heard:
                    app.bridge.worker.join(timeout=2)
                heard.add(index)
            app.encoded(stage)
            if app.completed or app.failed or (interrupted and not app.token):
                break
            time.sleep(.003)
        self.assertFalse(app.failed, app.last_error)
        if cancel:
            self.assertTrue(interrupted)
            self.assertEqual(heard, {0})
        else:
            self.assertEqual(app.completed, 1, (app.last_error, spoken))
            self.assertEqual(heard, {0, 1})
            self.assertEqual(spoken, [self.lead, self.tail if enabled else '……' + self.tail])
            with store.connect() as db:
                lines = db.execute('SELECT text FROM utterances ORDER BY chunk_index').fetchall()
            self.assertEqual(lines, [(self.lead,), ('……' + self.tail,)])
            if enabled and not delay:
                wait = app.last_latency['reversal_wait_frames'] * SAMPLES + app.last_latency['reversal_pad_samples']
                self.assertEqual(wait, RATE * 350 // 1000)
            else:
                self.assertNotIn('reversal_wait_frames', app.last_latency)

    def test_pause_and_keep_caption(self):
        self.play()

    def test_dont_add_a_second_wait_when_tts_is_late(self):
        self.play(delay=16)

    def test_interrupt_during_pause_discards_tail(self):
        self.play(cancel=True)

    def test_opt_out(self):
        self.play(enabled=False)
