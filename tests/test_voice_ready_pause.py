"""発話を閉じず、確度の高い語末で仮案を一つだけ準備できることを確認。"""
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from ravora.fast_voice import SpeechEndpoint
from ravora.host_pipeline import VoiceLead


class SettledPauseTests(IsolatedAsyncioTestCase):
    def lead(self):
        lead = VoiceLead(lambda _: (), adaptive=True, incremental=True)
        self.addAsyncCleanup(lead.close)
        return lead

    def pause(self):
        return SimpleNamespace(count=4, active=True, minimum_ms=120, resumed=3, voice=[])

    async def test_withdrawal_is_a_draft_and_keeps_listening(self):
        for amendment in ('写真の話はもう答えなくていいよ', 'その件はやめてください', '相談はここまでにしようか'):
            with self.subTest(case=amendment):
                e = SpeechEndpoint(800, japanese=True, adaptive=True, preview=True, prefix='旅行の話だけど',
                                   client_vad=True, incremental=True)
                e.quiet_speech = SimpleNamespace(model=True, probability=.05, waiting=lambda _: False,
                                                burst_start=None, attack_power=None)
                e.last_loud_ms = 3200
                e.pause.active = True
                e.pause.count = 1
                message = dict(text=e.prefix + amendment, stability=0.)
                e.transcript(message, 3220)
                self.assertTrue(e.resumed_request)
                self.assertTrue(e.can_prepare_voice(3380, message['text']))
                self.assertIsNone(e.end_reason(3380))
                lead = self.lead()
                lead.observe(message, 3220)
                prepare = AsyncMock()
                lead.offer(3380, 180, False, None, prepare, pause=e.pause,
                           continuation=True, settled_pause=True)
                self.assertEqual(lead.attempts, 1)
                await lead.draft
                lead.offer(3520, 320, False, None, prepare, pause=e.pause, continuation=True)
                prepare.assert_awaited_once()
                lead.resumed()
                self.assertIsNone(lead.take(message['text'], None))

    async def test_unsettled_or_quoted_remains_on_the_longer_guard(self):
        for words, stable, age in [('請求を中止して', True, 150),
                                   ('待って、電話はやめようか', True, 160),
                                   ('展示はやめようか', False, 140),
                                   ('引用するとやめてください', True, 180),
                                   ('展示はやめようか', True, 110),
                                   ('もう聞かなくていい', True, 185),
                                   ('お願いした箇所だけ修正して', True, 180)]:
            with self.subTest(case=words):
                lead = self.lead()
                lead.observe(dict(text=words), 5000-age)
                prepare = AsyncMock()
                lead.offer(5000, 200, False, None, prepare, pause=self.pause(),
                           continuation=True, settled_pause=stable)
                self.assertIsNone(lead.draft)
                prepare.assert_not_called()

    async def test_new_request_after_reference_only_draft_is_bounded(self):
        lead = self.lead()
        old = 'これまでのホテルを教えてくれる'
        lead.observe(dict(text=old), 6100)
        prepare = AsyncMock()
        lead.offer(6100, 200, False, None, prepare, update=True, pause=self.pause())
        await lead.draft
        lead.resumed()
        lead.metrics['draft_skipped'] = 'reference_required'
        text = old + '。' + ('山道の散歩は休日の楽しみだよ。' * 6) + '荷物はどっちがいいと思う？'
        lead.observe(dict(text=text), 24860)
        lead.offer(25000, 180, False, None, prepare, pause=self.pause(), settled_pause=True)
        self.assertEqual(lead.attempts, 2)
        self.assertTrue(lead.metrics.get('settled_pause_draft'))
        await lead.draft
        self.assertIsNone(lead.take(text+'いや、待って。', None))
        self.assertFalse(lead.replaceable('違うよ'))
        self.assertEqual(prepare.await_count, 2)


class NanoWeakTailTests(IsolatedAsyncioTestCase):
    def test_advisory_frame_does_not_extend_normal_endpoint(self):
        from ravora.voice_activity import QuietSpeech
        detector = QuietSpeech.__new__(QuietSpeech)
        detector.model = True
        detector.attack_power = detector.burst_start = detector.possible_ms = None
        self.assertFalse(detector.snapshot_waiting(2500))
        detector.possible_ms = 2350
        self.assertTrue(detector.waiting(2550))
        self.assertFalse(detector.waiting(2590))
        self.assertTrue(detector.snapshot_waiting(2590))
        self.assertFalse(detector.snapshot_waiting(2610))

    async def test_recheck_impulse_during_decoder_even_after_detector_settled(self):
        from ravora.nano_stt import _Utterance, _Work
        from unittest.mock import Mock
        for ended in (False, True):
            with self.subTest(ended=ended):
                done = Mock()
                done.result.return_value = '明日出かけます'
                quiet = SimpleNamespace(model=True, waiting=lambda _: False, burst_last=None,
                                        last_impulse_ms=1850)
                endpoint = SimpleNamespace(last_loud_ms=1100, quiet_speech=quiet)
                emit = AsyncMock()
                u = _Utterance(None, endpoint, emit, dict(snapshots=0, superseded=0, probes=0))
                u.pcm = bytearray(1750*32)
                u.work = _Work('snapshot', len(u.pcm), done)
                u.submit = Mock()
                u.feed(bytes(300*32), False)
                await u.consume(ended)
                emit.assert_not_awaited()
                self.assertIsNone(u.candidate)
                self.assertEqual(u.usage['superseded'], 1)
                if ended:
                    u.submit.assert_not_called()
                    u.schedule(True)
                    u.submit.assert_called_once_with('final', 0, 2050*32)
                else:
                    u.submit.assert_called_once_with('snapshot', 0, 2050*32)

    def test_same_packet_does_not_erase_last_impulse_time(self):
        from ravora.voice_activity import QuietSpeech
        q = QuietSpeech.__new__(QuietSpeech)
        q.model = True
        q.attack_power = q.burst_start = q.burst_last = q.last_impulse_ms = None
        q.probability = 0.
        q.ignored_bursts = 0
        self.assertFalse(q._check_burst([600, -600]*80, 380, 8400, True, 360000))
        self.assertFalse(q._check_burst([0]*160, 510, 8530, False, 0))
        self.assertEqual(q.ignored_bursts, 1)
        self.assertIsNone(q.burst_last)
        self.assertEqual(q.last_impulse_ms, 8400)
