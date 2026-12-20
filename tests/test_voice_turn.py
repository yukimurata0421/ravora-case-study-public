"""長尺の音声入力と先行合成の境界。外部API・GPU・VADモデルは不要。"""
import asyncio
from dataclasses import replace
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from ravora.conversation import MemoryStore
from ravora.fast_voice import SpeechEndpoint
from ravora.host_delivery import Estimate, compact
from ravora.host_pipeline import PhrasePause, PrivateSpeech, VoiceLead
from ravora.host_reply import _capability_limit
from ravora.ray_character import CharacterError
from ravora.settings import ProviderSettings, SettingsError
from ravora.voice_activity import QuietSpeech


class TurnTests(unittest.IsolatedAsyncioTestCase):
    def test_only_streaming_may_exceed_thirty_seconds(self):
        settings = ProviderSettings(voice_stream_max_seconds=60, stt_timeout=65)
        settings.validate()
        self.assertEqual(settings.stt_max_seconds, 30)
        for changes in (dict(stt_timeout=64), dict(stt_max_seconds=31),
                        dict(voice_stream_max_seconds=61), dict(voice_stream_max_seconds=True)):
            with self.subTest(changes=changes), self.assertRaises(SettingsError):
                replace(settings, **changes).validate()

    async def test_turn_connection_does_not_merge_transactions_or_cross_threads(self):
        with tempfile.TemporaryDirectory() as root:
            store = MemoryStore(Path(root)/'talk.db')

            def independent():
                with store.connect() as other:
                    self.assertIsNot(other, first)
                    return other.execute('SELECT n FROM counter').fetchall()

            with store.voice_input_connection():
                with store.connect() as first:
                    first.execute('CREATE TABLE counter(n)')
                    first.execute('INSERT INTO counter VALUES (1)')
                with self.assertRaises(ValueError), store.connect() as second:
                    self.assertIs(second, first)
                    second.execute('INSERT INTO counter VALUES (2)')
                    raise ValueError('abort')
                with store.connect():
                    self.assertEqual(len(independent()), 1)
                self.assertEqual(len(await asyncio.to_thread(independent)), 1)
                delayed = store.connect()
            with self.assertRaises(sqlite3.ProgrammingError):
                first.execute('SELECT 1')
            with delayed as fresh:
                self.assertIsNot(fresh, first)
                self.assertEqual(fresh.execute('SELECT sum(n) FROM counter').fetchone()[0], 1)

    async def test_early_short_request_can_still_be_retracted(self):
        pause = PhrasePause()
        pause.feed(1800, True, 100)
        pause.feed(2200, False, 10)
        question = '合計で何円になりますか？'
        for text, score, quiet in [('ええと、あのね', .95, 400), (question, .5, 400),
                                   (question, .95, 300), (question, .95, 400)]:
            lead = VoiceLead(lambda _: ())
            lead.observe(dict(text=text, stability=score), 1800)
            lead.offer(2200, quiet, False, None, lambda *_: asyncio.sleep(0), pause=pause)
            self.assertEqual(bool(lead.draft), text == question and score == .95 and quiet == 400)
            if lead.draft:
                lead.resumed()
                self.assertIsNone(lead.take(text, None))
                await lead.draft

    @patch('ravora.voice_activity.speech_model', return_value=None)
    def test_segment_and_floor_handover_are_separate(self, _):
        endpoint = SpeechEndpoint(800, japanese=True, adaptive=True)
        endpoint.has_text = endpoint.stable = endpoint.speech_ended = True
        endpoint.last_loud_ms = endpoint.event_ms = endpoint.heard_until = endpoint.changed_at = 9000
        text = endpoint.interim = '長い説明でした。'*15 + '一つ選んでください。'
        self.assertFalse(endpoint.can_finish_segment(9399, text))
        self.assertFalse(endpoint.can_finish_segment(9400, text + '訂正'))
        self.assertTrue(endpoint.can_finish_segment(9400, text))
        self.assertIsNone(endpoint.end_reason(9400))
        text = endpoint.interim = '一つ選んでください。'
        self.assertFalse(endpoint.can_finish_segment(9400, text))
        self.assertTrue(endpoint.can_finish_segment(9550, text))
        endpoint.short_split = True
        self.assertIsNone(endpoint.end_reason(9950))
        self.assertTrue(endpoint.end_reason(10050))

    @patch('ravora.voice_activity.speech_model', return_value=None)
    def test_weak_speech_requires_evidence_and_model_failure_preserves_loud_gate(self, _):
        vad = QuietSpeech()
        block = [100]*160
        self.assertFalse(vad.observe(block, 1600000, 400, 1000, False))
        vad.model = True
        vad.floor = 5000
        vad.split = True
        with patch.object(vad, '_infer'):
            self.assertFalse(vad.observe(block, 1600000, 450, 1050, False))
            self.assertTrue(vad.waiting(1100))
            self.assertFalse(vad.waiting(1275))
            vad.probability = .8
            self.assertTrue(vad.observe(block, 1600000, 500, 1100, False))
            self.assertEqual(vad.speech_ms, 10)
        with patch.object(vad, '_infer', side_effect=RuntimeError):
            self.assertTrue(vad.observe(block, 1600000, 0, 1110, True))
            self.assertIsNone(vad.model)

    def test_local_preview_cannot_commit_a_malformed_suffix(self):
        draft = PrivateSpeech(None, 65, local_preview=True, source='一緒に決める？')
        self.assertIsNone(draft.feed('{"public_output":{"speech":"一緒に選ぼう。'))
        self.assertEqual(draft.feed('"'), '一緒に選ぼう。')
        self.assertIsNone(draft.final)
        with self.assertRaises(CharacterError):
            draft.feed(',"expression":"smile","motion":"none"},"delivery":"invalid"}')
            draft.finish()
        self.assertIsNone(draft.final)

    def test_brief_praise_does_not_decide_the_delivery_of_a_long_turn(self):
        start = 'これはとても素晴らしい。'
        estimate = Estimate('happy', .94, 'happy', compact(start), True)
        self.assertTrue(estimate.applies(start))
        self.assertFalse(estimate.applies(start + 'しかし困ったことになりました。'*10))

    def test_scoped_edit_is_advice_and_not_a_promise(self):
        edit = '悪いけど、今のところだけ、元に戻してくれる？'
        answer = _capability_limit(edit, '戻すよ。')
        self.assertIn('そこだけ', answer)
        self.assertIn('変更できない', answer)
        self.assertNotIn('そこだけ', _capability_limit('全部戻して。', '戻すよ。'))

    def test_no_pressure_or_invented_evidence(self):
        self.assertTrue(_capability_limit('この話はここまで。', 'なぜ？'))
        self.assertTrue(_capability_limit('実際に確認したのはどこまで？', 'ログの記録から見えるよ。'))

    async def test_rpc_stream_limit_counts_bytes_and_never_truncates(self):
        from unittest.mock import AsyncMock, MagicMock
        from ravora.edge_grpc import EdgeClients, EdgeError

        client = EdgeClients({'access_token': ''}, project='test-project', language='ja-JP')
        client.speech_types = MagicMock()
        client.speech_types.StreamingRecognizeRequest.side_effect = lambda **opts: opts
        counts = []

        async def drain(*, requests, **_):
            sent = 0
            async for message in requests:
                sent += len(message.get('audio', b''))
            counts.append(sent)

            async def no_results():
                for item in ():
                    yield item
            return no_results()

        client.stt = MagicMock(streaming_recognize=drain)

        async def frames(extra):
            for _ in range(120):
                yield bytes(16000)
            if extra:
                yield bytes(2)

        for limit, extra, error in ((30, False, 'INVALID_STREAMING_PCM'), (60, True, 'INVALID_STREAMING_PCM'),
                                    (61, False, 'INVALID_STREAMING_STT_LIMIT'), (60, False, 'STT_NO_FINAL_TRANSCRIPT')):
            with self.subTest(limit=limit, extra=extra), self.assertRaisesRegex(EdgeError, error):
                await client.transcribe_frames(frames(extra), AsyncMock(), max_seconds=limit)
        self.assertEqual(counts, [60*32000])
