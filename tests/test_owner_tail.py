"""本人の話が長くなっても、再発声を保護しつつ発話末からの時間で判定する。"""
import unittest

from test_voice_monitored_handoff import endpoint, snapshot


class OwnerTail(unittest.TestCase):
    def example(self, text, *, b3=True, start=17000, monitored=False):
        ep = endpoint(owner_pause=True, monitored=monitored)
        ep.owner_b3 = b3
        ep.last_loud_ms = start
        ep.decoded_ms = start + 80
        if text:
            snapshot(ep, text, start + 80)
        return ep

    def check_delay(self, ep, delay, result='transcript_silence'):
        for quiet in (delay - 1, delay):
            end = ep.last_loud_ms + quiet
            ep.quiet_speech.vad_through_ms = end - 12
            self.assertEqual(ep.end_reason(end), None if quiet < delay else result)

    def test_late_statement_and_incomplete_are_distinct(self):
        for duplex in (True, False):
            for words, gap in [('説明が長くなったね。', 1600), ('別の方法もあるよね', 1800),
                               ('まだ説明の途中だから', 2200), ('少し待って', 2600),
                               ('長い文を説明していた。次に', 2400)]:
                with self.subTest(words=words, duplex=duplex):
                    self.check_delay(self.example(words, monitored=duplex), gap)
        self.check_delay(self.example(''), 2600, 'local_silence')
        self.check_delay(self.example('説明が長くなったね。', b3=False), 3000)

    def test_recent_breath_stale_decode_and_voice_restart(self):
        ep = self.example('以前の資料に書いてあった。')
        ep.longest_break_ms = 1480
        self.check_delay(ep, 1980)
        ep = self.example('以前の資料に書いてあった。')
        ep.snapshot_ms = ep.last_loud_ms - 10
        self.check_delay(ep, 2600)
        ep = self.example('以前の資料に書いてあった。')
        ep.observe_pcm(18590, 160 * 1000**2, 160)
        self.assertIsNone(ep.end_reason(18600))
        self.assertIsNone(ep.end_reason(20200))

    def test_short_pause_does_not_acquire_long_turn_fallback(self):
        for monitored in (False, True):
            for text, duration in [('よね。', 300), ('その、次だけど', 1700)]:
                with self.subTest(text=text, monitored=monitored):
                    ep = self.example(text, start=duration, monitored=monitored)
                    ep.snapshot_ms = None
                    self.check_delay(ep, 1600)
            self.check_delay(self.example('少し待って', start=1500, monitored=monitored), 2600)
