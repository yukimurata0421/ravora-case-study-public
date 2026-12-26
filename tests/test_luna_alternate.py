import importlib.util
import unittest
if not importlib.util.find_spec('numpy'):
    raise unittest.SkipTest('Install the youtube-live extra for this integration test.')

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
"""同じ一節を使う開発比較。誤った組、判断不足や未取得を見逃さない。"""
from dataclasses import replace
import json
from unittest import TestCase

from ravora.ray_perspectives import candidates
from review_luna_alternate import Evidence, requests, read_answers, summarize
from test_ray_perspectives import A, B, output, proposal


class Alternate(TestCase):
    def setUp(self):
        self.article = proposal(A, B)
        candidate = next(i for i in candidates(self.article) if i.text == A)
        f = candidate.focus
        self.entry = Evidence(self.article.source_revision, 2, f.key, f.anchor, A, '「駅前」', '返却場所',
                              ('私は商店の協力が気になります。', '返す場所を新たに選べるからです。'))

    def test_distinct_questions_and_bounded_input(self):
        (first, m), (second, f) = requests(self.article, self.entry)
        self.assertEqual((first, second), ('perspective_match', 'perspective_check'))
        self.assertEqual(set(json.loads(m['state'])), {'原文', '問い'})
        self.assertNotIn(self.entry.views[0], m['state'])
        self.assertNotIn(B, f['state'])
        data = json.loads(f['state'])
        self.assertEqual(data['見解'], list(self.entry.views))
        self.assertEqual(json.loads(m['state'])['問い'], data['問い'])
        decisions = {**read_answers(m, output(m, weight=.72)), **read_answers(f, output(f, 'clear', .8))}
        self.assertTrue(summarize(decisions)['supported'])
        self.assertFalse(summarize(dict(decisions, relation=('direct', .719)))['supported'])
        self.assertFalse(summarize(dict(decisions, relation=('related', .99)))['supported'])
        self.assertEqual(summarize(dict(decisions, time=('error', .8)))['assessment'], 'flag')
        self.assertEqual(summarize(dict(decisions, person=('clear', .79)))['assessment'], 'uncertain')
        self.assertEqual(summarize(dict(decisions, fact=('unclear', .99)))['assessment'], 'uncertain')

    def test_binding_and_cues(self):
        for kwargs in (dict(revision='other'), dict(key='100-50'), dict(anchor='0'*64),
                       dict(angle=-1), dict(angle=True), dict(excerpt=B), dict(excerpt=A[:12]),
                       dict(left='場所'), dict(right='別の書籍'), dict(views=self.entry.views[:1])):
            with self.assertRaises(ValueError):
                requests(self.article, replace(self.entry, **kwargs))

    def test_invalid_answer(self):
        (_, m), (_, f) = requests(self.article, self.entry)
        for bad in (None, output(f, 'clear'), dict(output(m), model='other'), dict(output(m), answers={}),
                    dict(output(m), answers={'relation': None}), output(m, 'other')):
            self.assertRaises(ValueError, read_answers, m, bad)
        self.assertRaises(ValueError, summarize, read_answers(m, output(m)))
