"""本人用の全文認識で、60 ms未満の語尾と孤立した物音を区別する。"""
from unittest import TestCase

from test_voice_monitored_handoff import endpoint, snapshot


class SparseTail(TestCase):
    def turn(self, text='来月は引っ越しなんだよね。', *, confidence=.94, owner=True):
        e = endpoint(monitored=False, owner_pause=owner)
        # 直前の区切りの後、弱い音が途切れ途切れに届く。
        e.quiet_speech.probability = .92
        for t in (2140, 2240):
            e.observe_pcm(t, 160*500**2, 160)
        e.quiet_speech.probability = confidence
        e.observe_pcm(2330, 160*500**2, 160)
        e.observe_pcm(2450, 0, 160)
        self.assertFalse(e.pause.active)
        self.assertIsNone(e.pause.before_burst)
        self.assertEqual(sum(ms for _, ms in e.pause.voice), 30)
        snapshot(e, text, covered=2400)
        e.quiet_speech.probability = .04
        e.quiet_speech.power.extend([20**2] * 12)
        return e

    def test_weak_statement_uses_its_own_delay(self):
        for phrase, delay in [('明日は外出だよ。', 700), ('先週と同じ場所だよね。', 900),
                              ('今日の撮影会で公園の花を撮ってきたよ。', 1100)]:
            with self.subTest(phrase=phrase):
                e = self.turn(phrase)
                self.assertIsNone(e.end_reason(2330 + delay - 1))
                self.assertEqual(e.end_reason(2330 + delay), 'owner_silence')
                self.assertEqual(e.handoff_ms, delay)

    def test_a_click_or_unfinished_speech_keeps_the_original_wait(self):
        for e in (self.turn(confidence=.14), self.turn(owner=False), self.turn('晴れるらしいけど。'),
                  self.turn('えーっと。'), self.turn('綴りはA-B-C。')):
            self.assertIsNone(e.end_reason(3330))

    def test_quiet_model_and_low_power_are_both_required(self):
        for attr, value in [('probability', .2), ('model', None), ('possible_ms', 3180),
                            ('burst_start', 3000), ('last_impulse_ms', 2590),
                            ('power', [20**2] * 11), ('power', [300**2] + [20**2] * 11)]:
            with self.subTest(attr=attr):
                e = self.turn()
                setattr(e.quiet_speech, attr, value)
                self.assertIsNone(e.end_reason(3230))

    def test_snapshot_must_still_cover_the_last_voice(self):
        for attr, value in [('snapshot_ms', 2320), ('snapshot_ms', 3300),
                            ('short_split', True), ('segment_final', True)]:
            with self.subTest(attr=attr):
                e = self.turn()
                setattr(e, attr, value)
                self.assertIsNone(e.end_reason(3230))
        e = self.turn()
        e.observe_pcm(2620, 160*1000**2, 160)
        self.assertIsNone(e.end_reason(3530))
