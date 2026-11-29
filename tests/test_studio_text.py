from contextlib import ExitStack
from dataclasses import replace
from http.client import HTTPConnection
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4
import wave

from ravora.conversation import ConversationBridge, MemoryStore
from ravora.developer_http import DeveloperHTTP
from ravora.input_pipeline import InputPipeline
from ravora.safety import TurnFence
from ravora.settings import ProviderSettings
from support import Reaction, Text

try:
    import av
    import numpy
except ModuleNotFoundError:
    HAS_MEDIA = False
else:
    from ravora.live_http import LiveHandler
    from ravora.live_program import LiveProgram
    HAS_MEDIA = True


class AudibleSpeech:
    def create(self, text, output):
        with wave.open(str(output), 'wb') as audio:
            audio.setparams((1, 2, 48000, 0, 'NONE', ''))
            audio.writeframes(b'\xe0\x03' * 4800)
        return {'duration': .1, 'source': 'test', 'visemes': []}


@unittest.skipUnless(HAS_MEDIA, "youtube-live extra required")
class StudioTextTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        settings = replace(ProviderSettings(), character_initiative_enabled=False, memory_enabled=False)
        self.store = MemoryStore(root/'test.sqlite3')
        bridge = ConversationBridge(settings, self.store, root, TurnFence(), threading.RLock(),
                                    providers=(Text(), Reaction(), AudibleSpeech()))
        self.program = LiveProgram(InputPipeline(settings, self.store, bridge, []), root)
        stack.callback(self.program.close)
        self.server = stack.enter_context(DeveloperHTTP(self.program, 'fixture', 0, handler=LiveHandler))
        worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        worker.start()
        stack.callback(worker.join)
        stack.callback(self.server.shutdown)
        self.key = uuid4().hex

    def request(self, text=None, *, key=None, headers=None):
        req_id = self.key if key is None else key
        common = {'Authorization': 'Bearer fixture', 'Content-Type': 'application/json', 'X-Input-ID': req_id}
        conn = HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
        try:
            url = '/v1/host/comment'
            conn.request('GET' if text is None else 'POST', url+'/'+req_id if text is None else url,
                         body=None if text is None else json.dumps({'text': text}), headers=common | (headers or {}))
            response = conn.getresponse()
            return response.status, json.load(response)
        finally:
            conn.close()

    def test_authenticated_text_reaches_heard_reply_without_mic_or_stt(self):
        with patch.object(self.program.stt, 'transcribe', side_effect=AssertionError('STT invoked')):
            self.assertEqual(self.request('テキストで質問')[0], 202)
            self.assertEqual(self.request('テキストで質問')[1]['status'], 'queued')
            self.assertEqual(self.request('別の文字')[0], 409)
            self.assertEqual(self.request('次の発言', key=uuid4().hex)[1]['error'], 'HOST_COMMENT_BUSY')
            heard = False
            until = time.monotonic()+5
            while time.monotonic() < until and not self.program.completed:
                stage, pcm = self.program.next_frame()
                self.program.encoded(stage)
                heard |= stage.speaker == 'Ray' and any(pcm)
                time.sleep(.006)
        self.assertTrue(heard)
        self.assertEqual(self.request()[1]['status'], 'played')
        self.assertEqual(self.request('テキストで質問')[1]['status'], 'played')
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM conversation_turns WHERE played=1').fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT source,text FROM comment_inbox WHERE status='played'").fetchone()[:],
                             ('live-host', 'テキストで質問'))
        self.assertFalse(self.program.host_stt_counts)
        self.assertIsNone(self.program.host_recognition)

    def test_auth_validation_and_draining(self):
        self.assertEqual(self.request('a', headers={'Authorization': 'wrong'})[0], 401)
        self.assertEqual(self.request('a', headers={'Origin': 'https://example.invalid'})[0], 403)
        self.assertEqual(self.request(' ')[0], 400)
        self.assertEqual(self.request('a'*1001)[0], 400)
        self.assertEqual(self.request('a', key='invalid')[0], 400)
        self.assertEqual(self.request()[0], 404)
        self.program.slot_draining = True
        self.assertEqual(self.request('a')[0], 409)
        self.assertEqual(self.request()[0], 404)
