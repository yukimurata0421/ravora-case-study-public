import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from dataclasses import asdict
import unittest
from unittest.mock import patch

from japanese_issuer_document import original_document
from ravora.article_reading import Article, Edition
from ravora.japanese_issuer_details import (
    check_new_information, extend, focused_lines, resolve_claims, validate, write_detail,
)


class IssuerDetailsTests(unittest.TestCase):
    slot = 1796724000
    url = 'https://example.jp/news/wind'
    publisher = '海洋観測所'
    title = '海水温と貿易風の観測'
    lines = ['東西の観測点で水温差を比較します。', '観測期間は14日間でした。', '西側では水温差が小さくなりました。']
    sentence = '14日間の観測で、西側の水温差の縮小が分かりました。'

    def setUp(self):
        ed = Edition('ja', self.title, '', self.title, '2026-12-07', self.publisher, self.url, '', self.url, ())
        article = Article(ed, (self.title,), self.title, (), self.slot+7200, origin='publisher_event',
                          discovery='x_jp', x_observed=self.slot-300, event_terms=(self.title,),
                          source_sections=(('発表', self.lines[0], self.url, self.publisher),))
        self.topic = dict(key=article.topic_key, title=self.title, article=asdict(article), target_minutes=20,
                          chapters=[dict(kind='explanation',text='沿岸で海水温を調べています。'),dict(kind='perspective',text='沿岸が気になります。')], seconds=10, explanation_seconds=5)
        self.doc = dict(lines=self.lines, url=self.url, title=self.title, source_kind='dated_article',
                        captured=self.slot-100, as_of=self.slot-200, eligible_lines=None, raw_hash='0'*64)
        self.ctx = dict(question='西側はどう変わったの？', spoken=[], previous=[])

    def ask(self, stage, *args):
        if stage == 'write':
            return [dict(sentence=self.sentence, lines=[2, 3])]
        if stage == 'claim_review':
            return dict(reviews=[dict(id=1, supported=True, relevant=True, new_fact=True)])
        if stage == 'novelty_review':
            return dict(checks=[dict(id=1, addition='水温差の縮小')])
        self.fail(stage)

    def test_multi_line_claim_and_deterministic_publisher_survive_replay(self):
        plan = dict(slot=self.slot, schema='ravora.ja.prewritten.v2', seconds=10, explanation_seconds=5,
                    topics=[self.topic], goal_seconds=7200)
        extend(plan, [], {}, lambda _: self.doc, lambda _: self.ask)
        c = self.topic['chapters'][1]
        self.assertEqual(self.topic['chapters'][2]['kind'],'perspective')
        self.assertEqual(c['claims'][0]['quotes'], self.lines[1:])
        self.assertEqual(c['text'], self.publisher+'の発表によると、'+self.sentence)
        validate(c, self.topic, self.slot, False)
        for k, value in [('publisher','別の観測所'), ('text','別の原稿'), ('document_hash','1'*64)]:
            with self.subTest(k=k), self.assertRaises(ValueError):
                validate(dict(c, **{k:value}), self.topic, self.slot, False)
        self.assertGreater(plan['issuer_seconds'], plan['issuer_details'][0]['fact_seconds'])
        self.assertEqual(len(extend(plan, [], {}, None, None)['topics'][0]['chapters']), 3)

    def test_unauthorized_lines_numbers_and_attribution(self):
        for raw in (dict(sentence=self.sentence,lines=[0,3]),dict(sentence=self.sentence,lines=[True]),
                    dict(sentence=self.sentence.replace('14','41'),lines=[2,3]),
                    dict(sentence='Rayのラジオによると、'+self.sentence,lines=[2,3])):
            with self.subTest(raw=raw):
                self.assertEqual(resolve_claims([raw],self.doc,[]), [])
        self.assertEqual(resolve_claims([dict(sentence=self.sentence,lines=[2,3])],
                                       dict(self.doc,eligible_lines=[3]),[]), [])

    def test_review_error_and_cross_sentence_repetition(self):
        def reject(stage,*args):
            if stage == 'claim_review': return {'reviews': []}
            return self.ask(stage,*args)
        self.assertEqual(write_detail(self.doc,self.ctx,reject), ([], 'review_unavailable'))
        previous = dict(self.ctx, previous=['観測では水温差の縮小が明らかでした。'])
        self.assertEqual(write_detail(self.doc,previous,self.ask), ([], 'no_verified_addition'))

    def test_known_count_with_different_kanji_spelling_is_not_new(self):
        c = dict(id=1, sentence='2つの部品で風を測ります。', lines=[1], quotes=['2つの部品'])
        ctx = dict(spoken=['二つの部品の役割を紹介しました。'], previous=[])
        ask = lambda *args: dict(checks=[dict(id=1, addition='2つの部品')])
        self.assertEqual(check_new_information([c],ctx,ask), ([], 'no_verified_addition'))

    def test_question_based_reread_preserves_eligible_bounds(self):
        lines = ['海岸で観測しました。']*11
        lines[5] = '貿易風の観測方法について説明します。'
        doc = dict(self.doc,lines=lines,eligible_lines=[5,6,7])
        self.assertEqual([i for i,_ in focused_lines(doc,'貿易風の観測方法は？')], [5,6,7])
        self.assertEqual(focused_lines(doc,''), [])

    def test_mismatched_document_or_future_revision_is_held(self):
        body = ('<meta property="og:title" content="'+self.title+'"><meta property="og:url" content="'+self.url+
                '"><meta property="article:published_time" content="2026-12-07T10:00:00+09:00">'+
                '<article><p>'+self.lines[0]+'</p></article>')
        with patch('japanese_issuer_document.time.time', return_value=self.slot-10):
            pair = original_document(self.topic,self.slot,lambda _: body.encode())
            self.assertIsNotNone(pair)
            for bad in (body.replace(self.title,'異なる観測'),body.replace('12-07T','12-09T')):
                self.assertIsNone(original_document(self.topic,self.slot,lambda _:bad.encode()))
