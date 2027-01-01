"""本人の再発声で、句読点だけの違いに二案目を使わない。"""
from types import SimpleNamespace
import unittest

from ravora.fast_draft import FastDraft, _draft_words


class RearmPunctuation(unittest.TestCase):
    def test_comma_alone_does_not_rearm_but_new_words_do(self):
        session = SimpleNamespace(store=None, s=None, session_memory=True,
                                  input_current=lambda key: key == 'current', luna_sent={'first'})
        draft = FastDraft(session, 'current', SimpleNamespace(closed=False))
        draft.discarded = True
        draft.skip_reason = 'voice_resumed'
        draft.requests = 1
        draft.luna_identity = 'first'
        draft.speech = SimpleNamespace(reply=SimpleNamespace(source='あしたは朝から公園で散歩する予定がある？'))
        for comma in ('，', ',', '、', '､', ' ,　'):
            with self.subTest(comma=comma):
                words = f'あしたは{comma}朝から公園で散歩する予定がある?'
                self.assertFalse(draft.can_restart(words))
                self.assertTrue(draft.can_restart(words + '図書館にも行く？'))

    def test_numeric_separators_survive_width_and_spacing_changes(self):
        self.assertEqual(_draft_words('１， ５番、教えて欲しい？'), _draft_words('1,5番教えてほしい。'))
        self.assertEqual(_draft_words('1、2番'), _draft_words('１，２番'))
        self.assertEqual(_draft_words('－１．５度？'), _draft_words('-1.5度'))
        for first, second in (('1,5番', '15番'), ('１、２番', '12番'), ('1.5秒', '15秒'),
                              ('−3度', '3度'), ('-3度', '+3度'), ('1,000円', '1,100円')):
            with self.subTest(first=first, second=second):
                self.assertNotEqual(_draft_words(first), _draft_words(second))
