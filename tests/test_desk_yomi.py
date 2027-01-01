"""TTSへ渡す一片の読みと、口形を波形に任せる境界。"""

import importlib.util
import unittest
from unittest.mock import patch

from ravora.desk_yomi import morae, part_morae


class DeskYomi(unittest.TestCase):
    def test_bilabials_and_kana(self):
        self.assertEqual(morae('まみむめも、バビブベボ、ﾊﾟﾋﾟﾌﾟﾍﾟﾎﾟ。'),
                         'ma mi mu me mo pau ba bi bu be bo pau pa pi pu pe po'.split())
        self.assertEqual(morae('みゃびゅぴょ'), ['mya', 'byu', 'pyo'])

    def test_sokuon_nasal_and_long_vowels(self):
        self.assertEqual(morae('「ぱん」…ジュース！？ティッシュ。'),
                         'pa N pau ju u su pau ti Q shu'.split())
        self.assertEqual(morae('んー、ハッピー！'), ['N', 'N', 'pau', 'ha', 'Q', 'pi', 'i'])
        for text in ('', '……', 'ーま', '、、、'):
            self.assertEqual(morae(text), [])

    def test_no_dictionary_does_not_skip_unknown_characters(self):
        with patch('ravora.spoken_article._dictionary', return_value=None):
            self.assertEqual(morae('パンダ、びょういん。'), 'pa N da pau byo u i N'.split())
            self.assertEqual(morae('ま山ぱ'), [])
            self.assertEqual(morae('まABCぱ'), [])
        with patch('ravora.spoken_article._dictionary') as dictionary:
            dictionary.return_value.tokenizer.side_effect = RuntimeError()
            self.assertEqual(morae('まばぱ'), ['ma', 'ba', 'pa'])
            self.assertEqual(morae('町へ'), [])

    def test_part_uses_the_same_reading_and_boundaries_as_the_synthesizer(self):
        with patch('ravora.spoken_article._dictionary', return_value=None):
            self.assertEqual(part_morae('３つ、2つ'), 'mi Q tsu pau fu ta tsu'.split())
            # 80文字を超え句読点もない場合、Irodori は先頭60文字に句点を付ける。
            self.assertEqual(part_morae('ま' * 60 + 'ぱ' * 21), ['ma'] * 60 + ['pau'] + ['pa'] * 21)

    def test_invalid_part_has_no_timing_hints(self):
        for text in ('', 'ま' * 401, 'ま}ぱ'):
            self.assertEqual(part_morae(text), [])
        with patch('ravora.desk_yomi.morae', side_effect=RuntimeError()):
            self.assertEqual(part_morae('ぱ'), [])

    @unittest.skipUnless(importlib.util.find_spec('sudachipy') and importlib.util.find_spec('sudachidict_core'),
                         'spoken-search が未導入')
    def test_dictionary_readings_and_particles(self):
        self.assertEqual(morae('僕はパンを持って、町へ行く。'),
                         'bo ku wa pa N o mo Q te pau ma chi e i ku'.split())
        self.assertEqual(morae('母はパパと。'), 'ha ha wa pa pa to'.split())
        self.assertEqual(morae('こんばんは。'), 'ko N ba N wa'.split())
        self.assertEqual(morae('一つずつ。'), 'hi to tsu zu tsu'.split())
        self.assertEqual(morae('まXYZXYZ1070ぱ'), [])
        self.assertEqual(morae('ま☆ぱ'), [])
