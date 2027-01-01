"""本人用の短い応答と長い説明。外部送信・音声機器・GPUは使わない。"""

from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

from ravora import owner_handoff
from ravora.fast_voice import SpeechEndpoint
from ravora.host_pipeline import VoiceLead


def example(text, voice=620):
    ep = SpeechEndpoint(800, japanese=True, adaptive=True, preview=True, client_vad=True,
                        incremental=True, monitored=True, owner_pause=True)
    ep.owner_b3 = True
    vad = ep.quiet_speech
    vad.model = True
    vad.probability = .04
    for t in range(voice - 90, voice + 1, 10):
        ep.observe_pcm(t, 1000 ** 2 * 160, 160)
    ep.observe_pcm(voice + 120, 0, 160)
    vad.power.extend([0] * 35)
    ep.transcript(dict(text=text, snapshot_until_ms=voice + 80), voice + 120)
    return ep


def clock(ep, gap):
    t = ep.last_loud_ms + gap
    ep.quiet_speech.vad_through_ms = t - 12
    return t


def draft(sent=False, checking=False):
    return SimpleNamespace(checking_reference=Mock(return_value=checking),
                           generated_for=Mock(return_value=sent),
                           private_buffered_for=Mock(return_value=False),
                           prepared_for=Mock(return_value=False),
                           awaiting_final_for=Mock(return_value=False))


class OwnerHandoff(unittest.IsolatedAsyncioTestCase):
    def test_brief_reaction_timing_and_breath(self):
        for words, delay in [('え。', 1100), ('ね。', 1100), ('はい。', 1400)]:
            with self.subTest(words=words):
                ep = example(words)
                self.assertIsNone(ep.end_reason(clock(ep, delay - 1), draft=draft()))
                self.assertEqual(ep.end_reason(clock(ep, delay), draft=draft()), 'owner_silence')
        ep = example('はい。', 480)
        self.assertIsNone(ep.end_reason(clock(ep, 1300), draft=draft()))
        ep.observe_pcm(1800, 160 * 1000**2, 160)
        self.assertIsNone(ep.end_reason(1880, draft=draft()))
        self.assertFalse(owner_handoff.can_prepare(ep, 420, ep.interim))

    def test_old_snapshot_no_vad_prepare_or_wait_keeps_the_floor(self):
        for change in ('owner_b3', 'monitored', 'prefix', 'snapshot_ms', 'vad', 'draft'):
            with self.subTest(change=change):
                ep = example('え。')
                now = clock(ep, 1140)
                if change == 'vad':
                    ep.quiet_speech.vad_through_ms -= 300
                elif change != 'draft':
                    setattr(ep, change, {'prefix': '話を続けて。', 'snapshot_ms': 600}.get(change, False))
                self.assertIsNone(ep.end_reason(now, draft=draft(checking=change == 'draft')))
        for words in ('うーん。', 'あのね。', 'え…', 'え', '待って。', 'レイ。', '「え。」'):
            ep = example(words)
            clock(ep, 500)
            self.assertFalse(owner_handoff.can_prepare(ep, 500, words))
            self.assertFalse(owner_handoff.can_finish(ep, clock(ep, 1450), draft(), True, lambda _: False))

    def test_long_turn_rechecks_wait_and_prior_breath(self):
        words = 'ここまでの資料を見ながら思い出したことを少しずつ話していたら、ずいぶん長くなったけど'
        ep = example(words, 9400)
        self.assertIsNone(ep.end_reason(clock(ep, 1999), draft=draft()))
        self.assertEqual(ep.end_reason(clock(ep, 2000), draft=draft()), 'owner_silence')
        ep.longest_break_ms = 1780
        self.assertIsNone(ep.end_reason(clock(ep, 2010), draft=draft()))
        ep = example(words + '少し待って。', 10000)
        self.assertIsNone(ep.end_reason(clock(ep, 2050), draft=draft()))

    def test_statement_requires_matching_reply(self):
        ep = example('今日はすごく楽しかったね。最高の一日でした。', 3100)
        ready = draft(sent=True)
        self.assertFalse(owner_handoff.can_finish(ep, clock(ep, 1200), draft(), True, lambda _: True))
        self.assertEqual(ep.end_reason(clock(ep, 1200), draft=ready), 'owner_silence')
        ready.generated_for.assert_called_with(ep.interim, ep.last_loud_ms)

    async def test_generation_only_on_fresh_full_quiet_and_retract_on_voice(self):
        for words, gap, match, active in [('え。', 419, True, False), ('え。', 420, True, True),
                                          ('ね。', 500, False, False), ('ね。', 500, True, True)]:
            with self.subTest(words=words, gap=gap, match=match):
                ep = example(words)
                now = clock(ep, gap)
                lead = VoiceLead(lambda _: (), adaptive=True, incremental=True)
                self.addAsyncCleanup(lead.close)
                lead.observe(dict(text=words if match else '別の文。', stability=0.,
                                  snapshot_until_ms=700), 740)
                call = AsyncMock()
                reaction = owner_handoff.can_prepare(ep, gap, words)
                lead.preview(words, now, gap, call, ep.pause, early=True, snapshot=True,
                             owner_full=reaction, boundary=reaction, prepare_only=True,
                             silence=True, full_quiet=True)
                self.assertEqual(bool(lead.draft), active)
                if active:
                    self.assertTrue(lead.prepare_only)
                    await lead.draft
                    call.assert_awaited_once()
                    lead.resumed()
                    self.assertEqual(lead.metrics['draft_result'], 'voice_resumed')
