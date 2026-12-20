"""Irodori用の声質を、台詞やレイの演技に依存させない。"""
import unittest

from ravora.host_reply import ACTING
from ravora.irodori_voice import CAPTIONS, synthesis_options


class IrodoriVoiceTests(unittest.TestCase):
    def test_voice_is_constant_and_style_is_selected_independently(self):
        self.assertEqual(set(CAPTIONS), set(ACTING))
        for acting in ACTING:
            with self.subTest(acting=acting):
                opts = synthesis_options('先に３つ選ぶね', acting)
                self.assertEqual(opts['voice_caption'],
                                 'ヒロイン女性16歳、若くて高め、女友達、おっとり、落ち着きのある')
                self.assertEqual(opts['text'], '先にみっつ選ぶね。')
                self.assertEqual(opts['num_steps'], 2)
                self.assertEqual(opts['style_caption'], CAPTIONS[acting])

    def test_requests_are_isolated(self):
        first = synthesis_options('もう一回？', 'ironic')
        first['voice_caption'] = 'override'
        self.assertNotEqual(first['voice_caption'], synthesis_options('おはよう。')['voice_caption'])
        self.assertEqual(synthesis_options('おはよう。'), synthesis_options('おはよう。', 'normal'))
        with self.assertRaises(KeyError):
            synthesis_options('おはよう。', 'unknown')

    def test_reference_voice_reproduction(self):
        text = '私が君を残すなら予想外なところかな。'
        opts = synthesis_options(text, 'delighted')
        self.assertEqual(opts['text'], text)
        self.assertEqual(opts['style_caption'], '発見を分かち合うように明るく、弾む声で話す。')
        self.assertEqual((opts['seed'], opts['duration_scale']), (0, 1.0))

    def test_single_reference_replaces_only_the_voice_description(self):
        for preset in ('default', 'relaxed'):
            for acting in ACTING:
                args = ('えっ、もう星が見えてるの？', acting)
                original = synthesis_options(*args, preset=preset)
                original.pop('voice_caption')
                pinned = synthesis_options(*args, preset=preset, reference_latent='voice.pt')
                self.assertEqual(pinned, dict(original, ref_latent='voice.pt'))
                self.assertNotIn('ref_latent', synthesis_options(*args, preset=preset))

    def test_bad_reference_never_falls_back_to_description(self):
        for invalid in ('', '  ', False, 1):
            with self.assertRaises(ValueError):
                synthesis_options('テスト', reference_latent=invalid)

    def test_optional_preset_never_changes_voice_or_default(self):
        for acting in ACTING:
            default = synthesis_options('明日も会おうね', acting)
            alt = synthesis_options('明日も会おうね', acting, preset='relaxed')
            for key in ('text', 'voice_caption', 'num_steps'):
                self.assertEqual(default[key], alt[key])
            self.assertNotEqual(default['style_caption'], alt['style_caption'])
            self.assertEqual((alt['seed'], alt['duration_scale']), (42, 1.035))
            self.assertEqual(default, synthesis_options('明日も会おうね', acting))
        with self.assertRaises(ValueError):
            synthesis_options('この音は？', preset='undefined')
