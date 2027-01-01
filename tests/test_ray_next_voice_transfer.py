"""本人用の再生中断、再発声、参照と評価の境界を調べる。実機と外部APIは使わない。"""

import asyncio
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from ravora import developer_query, developer_reference, fast_voice, host_pipeline, voice_playout
from ravora.llm.openai import voice
from ravora.voice import intent, owner_exchange, owner_style, played_audio, utterance
from ravora.voice_evaluation import EvaluationConfig, VoiceEvaluation


class ModuleBoundaries(unittest.TestCase):
    def test_existing_callers_resolve_the_same_query_and_playback_rules(self):
        for name in ('_CORRECTION', '_reading_intent', 'spoken_query', 'spoken_terms', 'safe'):
            self.assertIs(getattr(developer_reference, name), getattr(developer_query, name))
        self.assertIs(host_pipeline.named_work_question, intent.named_work_question)
        self.assertIs(fast_voice._closed_question, utterance.closed_question)
        self.assertIs(voice._related_detail, owner_exchange.related_detail)
        self.assertIs(voice._owner_direction, owner_style.owner_direction)
        self.assertIs(voice_playout.VoicePlayout, played_audio.VoicePlayout)
        self.assertIs(voice_playout.Heard, played_audio.Heard)

    def test_evaluation_identifies_code_including_draft_and_storage(self):
        source = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            evaluation = VoiceEvaluation(Path(tmp) / 'evaluation', EvaluationConfig(), mode='mock')
            try:
                for module in (
                    'developer_query',
                    'voice/turn_completion',
                    'voice/owner_exchange',
                    'voice/draft_status',
                    'voice/played_audio',
                    'storage/voice_cut',
                    'gpu_devices',
                    'nano_stt',
                    'nano_cuda',
                ):
                    path = f'src/ravora/{module}.py'
                    self.assertEqual(
                        evaluation.implementation[module + '.py'],
                        hashlib.sha256((source / path).read_bytes()).hexdigest(),
                    )
            finally:
                evaluation.close()


class InterruptedPlayback(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pending = asyncio.get_running_loop().create_future()
        self.token = {'turn_id': 'old'}
        session = self.session = object.__new__(fast_voice.FastVoiceSession)
        session.closed = session.mic_muted = False
        session.expected_frames = 400
        session.token = self.token
        session.cut_confirmation = (self.token, 'next', self.pending)
        session.playout = played_audio.VoicePlayout(24000, bytearray(b'12' * 400), ['前。', '後。'], {})
        session.playout.sent = 400
        session.playout.parts = [('前。', 200), ('後。', 200)]

    async def test_wrong_input_or_turn_cannot_consume_the_pending_confirmation(self):
        stop = self.session.stopped_playout
        self.assertFalse(stop(self.token, 'other', 300, 50))
        self.assertFalse(stop({'turn_id': 'other'}, 'next', 300, 50))
        self.assertFalse(self.pending.done())
        self.assertTrue(stop(self.token, 'next', 300, 50))
        self.assertFalse(stop(self.token, 'next', 400, 0))
        self.assertEqual(self.pending.result().text, '前。')
        self.assertTrue(self.pending.result().metrics['interrupted_playback'])

    async def test_late_ack_after_mute_or_timeout_does_not_save_a_turn(self):
        self.session.mic_muted = True
        self.assertFalse(self.session.stopped_playout(self.token, 'next', 400, 0))
        self.assertFalse(self.pending.done())
        self.session.mic_muted = False
        self.pending.cancel()
        self.assertFalse(self.session.stopped_playout(self.token, 'next', 400, 0))

    async def test_unconfirmed_owner_never_touches_storage(self):
        heard = self.session.playout.heard(300, 50, 400)
        db = Mock()
        self.assertFalse(heard.record(db, 'old', 'input', '', Path('unused.wav'), 0))
        db.execute.assert_not_called()
