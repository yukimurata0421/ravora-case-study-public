"""Check import compatibility, stale voice data and turn cleanup."""

import asyncio
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

from ravora import conversation, fast_voice, reply_generation, reply_output
from ravora.edge_grpc import EdgeError
from ravora.voice import reply_text, capture, endpoint, errors, response
from ravora.voice.recognition_preview import RecognitionPreview
from ravora.voice_evaluation import EvaluationConfig, VoiceEvaluation


class TurnBoundaries(unittest.IsolatedAsyncioTestCase):
    def test_existing_imports_share_the_output_parser_and_error_codes(self):
        for module in (conversation, reply_generation):
            self.assertIs(module.SentenceBuffer, reply_output.SentenceBuffer)
            self.assertIs(module.host_greeting_reply, reply_output.host_greeting_reply)
        self.assertIs(fast_voice.error_code, errors.error_code)
        self.assertIs(fast_voice.SpeechEndpoint, endpoint.SpeechEndpoint)
        self.assertIs(fast_voice.SpeechOnset, capture.SpeechOnset)

    async def test_late_expression_from_superseded_draft_is_not_shown(self):
        face = Mock(mode='preview')
        session = SimpleNamespace(
            s=SimpleNamespace(voice_local_overlap=False, voice_classify_delivery=False),
            endpoint=object(),
            pause_snapshots=False,
            listening_face=face,
            token=None,
        )
        lead = SimpleNamespace(attempts=1, binding=('同じ文',), prepare_only=False)
        first, second = Mock(), Mock()
        first.renew.return_value = second
        for candidate, expression in ((first, 'joy'), (second, 'neutral')):
            candidate.prepare = AsyncMock(return_value=candidate)
            candidate.speech.reply.corrected = False
            candidate.speech.final.expression = expression
        preview = RecognitionPreview(
            session, 'key', 'input', 'ja-JP', early=None, lead=lead, draft=first, endpoint_factory=None
        )
        late = preview.prepare_draft('同じ文', 0.1)
        lead.attempts = 2
        await preview.prepare_draft('同じ文', 0.2)
        self.assertIs(await late, first)
        self.assertIs(session.active_draft, second)
        face.preview.assert_called_once_with('同じ文', 'neutral')

    async def test_late_pcm_is_dropped_after_a_new_turn_claims_the_session(self):
        session = SimpleNamespace(key='first', input_id='1', send=AsyncMock())
        session.current = lambda token: session.key == token['turn_id']
        previous = response._Response(session, '前', 'ja-JP', None, None)
        previous.token = {'turn_id': session.key}
        session.key, session.input_id = 'second', '2'
        current = response._Response(session, '今', 'ja-JP', None, None)
        current.token = {'turn_id': session.key}
        await previous.emit({'kind': 'pcm', 'sequence': 1})
        await current.emit({'kind': 'pcm', 'sequence': 2})
        session.send.assert_awaited_once()
        sent = session.send.await_args.args[0]
        self.assertEqual((sent['input_id'], sent['token'], sent['sequence']), ('2', current.token, 2))

    async def test_cancelled_response_reaps_its_producer_and_discards_early_reactions(self):
        session = SimpleNamespace(
            key='key',
            input_id='1',
            cancelled=asyncio.Event(),
            cut_confirmation=None,
            store=object(),
            evaluate=Mock(),
            send=AsyncMock(),
            early=SimpleNamespace(close=AsyncMock()),
            input_current=Mock(return_value=False),
        )
        turn = response._Response(session, '文', 'ja-JP', None, None)
        head = turn.head = SimpleNamespace(close=AsyncMock())
        producer = asyncio.create_task(asyncio.Event().wait())
        turn.tasks.append(producer)
        session.cancelled.set()
        turn.accept = AsyncMock(side_effect=asyncio.CancelledError)
        self.assertIsNone(await turn.run(False))
        self.assertTrue(turn.stop.is_set())
        self.assertTrue(producer.cancelled())
        head.close.assert_awaited_once_with(session.store)
        session.early.close.assert_awaited_once_with()
        session.send.assert_not_awaited()

    def test_voice_report_identifies_the_code_used_to_recognize_and_reply(self):
        with TemporaryDirectory() as tmp:
            recorder = VoiceEvaluation(Path(tmp) / 'session', EvaluationConfig(), mode='mock')
            try:
                voice = Path(response.__file__).parent
                for name in ('microphone', 'recognition', 'recognition_preview', 'response', 'reply_text'):
                    expected = sha256((voice / (name + '.py')).read_bytes()).hexdigest()
                    self.assertEqual(recorder.implementation['voice/' + name + '.py'], expected)
            finally:
                recorder.close()

    async def test_revoke_after_matching_prevents_draft_playback(self):
        draft = Mock()
        draft.options = None
        draft.finalizing = False
        draft.revalidate = AsyncMock(return_value=False)
        ready = asyncio.get_running_loop().create_future()
        ready.set_result(draft)
        turn = SimpleNamespace(
            session=SimpleNamespace(luna=None),
            lead=Mock(),
            draft=draft,
            text='質問',
            host_reply=object(),
            candidates=(),
        )
        turn.lead.take.return_value = ready
        with self.assertRaisesRegex(EdgeError, 'CONVERSATION_GROUNDING_SOURCE_REVOKED'):
            await reply_text._matching_draft(
                turn,
                None,
                {},
                None,
                confirmed_owner=False,
                message_for_reply=turn.text,
                notes=(),
                background=None,
            )
        draft.revalidate.assert_awaited_once_with(None)
        draft.authorize.assert_not_called()
