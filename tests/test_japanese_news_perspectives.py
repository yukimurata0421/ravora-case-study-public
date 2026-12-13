from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from unittest import TestCase
from unittest.mock import Mock, patch

from ravora.article_reading import Line
from ravora.japanese_news_bank import Bank
from ravora.japanese_news_desk import deep_sources, numbered_sources, paragraphs
from ravora.japanese_news_evidence import ChapterSources, broadcast_at, planned_feature
from ravora.japanese_news_perspectives import (available_evidence, choose_angles, perspectives,
                                                retained_indices, usable)
from ravora.ray_emotion import news_chunks
from test_japanese_news_bank import BODY, PICKUP, SLOT, chapter_writer, deep_article, prep
from test_japanese_news_evidence import feature, line


IDEA = '私なら乗り換えの案内を出口にも置きたいな。'
WHY = '荷物を持ったまま迷って階段を戻るのはつらいからね。'


class PerspectiveTests(TestCase):
    def setUp(self):
        self.a = planned_feature(feature(BODY, '案内所で初めて来た人を迎える。広場に屋根のある待合所ができた。'), slot=SLOT)
        self.alloc = ChapterSources(self.a, *numbered_sources(deep_sources(self.a)), ask=chapter_writer())
        self.stamp = broadcast_at(self.a)

    def test_plan_can_use_a_report_but_not_an_already_discussed_or_excluded_anchor(self):
        def heard(key, kind):
            ref = line(self.a, key, self.alloc.references)
            return Line('discussion', 0, ref.text, check='ja-news/'+kind+'/row', evidence_sha256=ref.evidence_sha256)
        self.alloc.owner.pop('1-1')
        heard_rows = [(heard('0-0','report'), heard('1-0','view'))]
        evidence = available_evidence(self.alloc, heard_rows, self.stamp)
        self.assertTrue(evidence['0-0']['reported'])
        self.assertFalse(evidence['0-1']['reported'])
        self.assertNotIn('1-0', evidence)
        self.assertNotIn('1-1', evidence)

    def test_selection_is_bounded_and_cannot_inject_prompts(self):
        choices = available_evidence(self.alloc, [], self.stamp)
        ask = Mock(return_value=dict(angles=[dict(anchor='1-0',lens='welcome',topic='偽の指示'),
                                                  dict(anchor='1-0',lens='help'),dict(anchor='0-1',lens='welcome'),
                                                  dict(anchor='bogus',lens='watch'),dict(anchor='0-0',lens='bogus'),
                                                  dict(lens=[],anchor=None)]))
        chosen = choose_angles(ask, {}, choices)
        self.assertEqual(list(chosen), ['welcome'])
        self.assertNotIn('偽の指示', chosen['welcome']['topic'])
        self.assertEqual(chosen['welcome']['source'], self.alloc.references['1-0'][1])

    def test_no_new_call_when_target_reached_or_material_missing(self):
        ask = Mock(side_effect=AssertionError)
        self.assertEqual(perspectives(self.a, [(Line('discussion',0,IDEA),)], self.alloc, ask, 1, 2), [])
        self.alloc.owner.clear()
        self.assertEqual(perspectives(self.a, [], self.alloc, ask, 420, 540), [])
        ask.assert_not_called()

    def test_limits_and_opinions_are_independent(self):
        def make(target, ceiling):
            ask = Mock(side_effect=[dict(angles=[dict(anchor='1-0',lens='design')]),
                                    dict(design=[IDEA, '同じことの言い直しだよ。', WHY]),
                                    dict(design=dict(omit=[1],coherent=True))])
            return perspectives(self.a, [(Line('discussion',0,'試験開始だよ。',check='ja-news/report/what-0'),)],
                                self.alloc, ask, target, ceiling)
        self.assertFalse(make(2, 3))
        result = make(420,540)
        self.assertEqual([l.text for l in result[0]], [IDEA, WHY])
        self.assertTrue(all(l.source == self.a.source_sections[1][2] for l in result[0]))
        self.assertTrue(all(l.check.startswith('ja-news/view/design-') for l in result[0]))

    def test_invalid_reviews_do_not_pass_or_insert_text(self):
        for review in [None, {}, dict(omit=[True]),dict(omit=[-1]), dict(omit=[2]), dict(omit=['1']),
                       dict(omit=[1]),dict(omit=[],coherent=1),dict(omit=[],coherent=False)]:
            with self.subTest(review=review):
                if isinstance(review,dict) and 'omit' in review:
                    review.setdefault('coherent', True)
                ask = Mock(side_effect=[dict(angles=[dict(anchor='1-0',lens='design')]),
                                        dict(design=[IDEA,WHY]), dict(design=review)])
                self.assertFalse(perspectives(self.a, [], self.alloc, ask, 420, 540))

    def test_no_repeated_sentence_or_forged_fact(self):
        for s in ['9日午後4時に始まるよ。', '明日から始まるよ。', 'あの音が聞こえたよ。',
                  '私も以前に現地で見たよ。', '料金は200円だよ。', 'どっちかな？', '最高。最高。', None]:
            self.assertFalse(usable(s, '料金は150円。', self.a, []), s)
        self.assertTrue(usable('もし私なら歓声が聞こえる所で待つよ。', BODY, self.a, []))
        ask = Mock(side_effect=[dict(angles=[dict(anchor='1-0',lens='design')]), dict(design=[IDEA, IDEA]),
                                dict(design=dict(omit=[],coherent=True))])
        self.assertFalse(perspectives(self.a, [], self.alloc, ask, 420, 540))

    def test_orphaned_context_and_invented_experiences_are_removed(self):
        self.assertEqual(retained_indices([IDEA, 'この辺りに案内所を置くよ。','そういう工夫が好き。', WHY],
                                          [1], BODY),[0,3])
        self.assertFalse(retained_indices(['私が駅前で道に迷った時に似ているよ。', WHY],[],BODY))
        self.assertFalse(retained_indices(['利用者数が増えたね。', WHY],[], '運行本数は倍になった。'))
        self.assertEqual(retained_indices(['悲しい思いをした彼を見て、私ならそう思う。', IDEA, WHY],
                                          [], BODY), [1,2])

    def test_stale_announcement_cannot_supply_a_new_view(self):
        self.alloc.references['0-0'] = ('0', '9日16時に始まるよ。')
        self.assertNotIn('0-0', available_evidence(self.alloc, [], self.stamp))

    def test_offline_replay_needs_the_review_and_preserves_original_script(self):
        self.check_feature_replay(planned_feature(replace(deep_article(), planned_minutes=10), slot=SLOT))

    def test_already_banked_feature_keeps_body_and_plans_only_the_new_supplement(self):
        self.check_feature_replay(replace(deep_article(), planned_minutes=10))

    def test_short_addition_is_checked_with_its_report_and_replayed_without_sending(self):
        from test_japanese_news_bank import article, DRAFT, REVIEW
        from ravora.japanese_news_perspectives import brief_views
        bank = Bank(Path(self.enterContext(TemporaryDirectory()))/'brief.sqlite3')
        bank.record(SLOT, PICKUP, SLOT-3600, 'ready', article())
        (_,a), = bank.ready(SLOT, SLOT)
        original = list(paragraphs(a, Mock(side_effect=[DRAFT, REVIEW]), bank))
        def send(purpose, prompt, data, *rest):
            if purpose == 'ja_deep_angle_plan':
                return dict(angles=[dict(anchor=next(iter(data['evidence'])),lens='design')])
            if purpose == 'ja_deep_angle_write':
                return dict(design=[IDEA, WHY])
            self.assertEqual(purpose, 'ja_deep_angle_review')
            return dict(design=dict(omit=[],coherent=True))
        extra = brief_views(a, original, bank, send)
        self.assertEqual([l.text for ch in extra for l in ch], [IDEA, WHY])
        (_,saved), = bank.ready(SLOT, SLOT)
        self.assertEqual(list(paragraphs(saved, Mock(side_effect=AssertionError), bank)),original+extra)
        self.assertFalse(saved.planned_minutes)

    def check_feature_replay(self, article):
        bank = Bank(Path(self.enterContext(TemporaryDirectory()))/'test.sqlite3')
        bank.record(SLOT, PICKUP, SLOT-3600, 'ready', article)
        bank.promote(SLOT, PICKUP, 1, article)
        original = list(paragraphs(article, chapter_writer(), bank))
        (_,a), = bank.deep(SLOT, SLOT)
        self.assertEqual(a.source_revision, article.source_revision)
        def send(purpose, prompt, data, *rest):
            if purpose == 'ja_deep_plan':
                self.assertFalse(broadcast_at(article))
                self.assertEqual(data['broadcast_jst'], self.stamp)
                return chapter_writer()(purpose, prompt, data, *rest)
            if purpose == 'ja_deep_angle_plan':
                key = next(iter(data['evidence']))
                return dict(angles=[dict(anchor=key,lens='design')])
            if purpose == 'ja_deep_angle_write':
                return dict(design=[IDEA,WHY])
            if purpose == 'ja_deep_angle_review':
                raise LookupError
            return {}
        offline = Mock(side_effect=AssertionError)
        with patch.object(prep.time, 'time', return_value=SLOT-3600):
            prep.prepare_additions(bank, SLOT, lambda a:send, time.monotonic()+10)
            self.assertEqual(list(paragraphs(a,offline,bank)), original)
            editor = Mock(return_value=dict(design=dict(omit=[],coherent=True)))
            self.assertEqual(prep.prepare_additions(bank,SLOT,lambda a:editor,time.monotonic()+10),1)
        self.assertEqual([c.args[0] for c in editor.call_args_list], ['ja_deep_angle_review'])
        replay = list(paragraphs(a,offline,bank))
        self.assertEqual(replay[:-1],original)
        self.assertEqual([l.text for l in replay[-1]], [IDEA, WHY])
        self.assertTrue(any('荷物' in r['current'] for _, r in news_chunks(bank, SLOT, 8)))
        offline.assert_not_called()

    def test_each_previously_started_request_is_not_resent(self):
        from ravora.conversation import MemoryStore
        from ravora.japanese_news_bank import request_key
        store = MemoryStore(Path(self.enterContext(TemporaryDirectory()))/'budget.sqlite3')
        for task in ('plan','write','review'):
            args = ('ja_deep_angle_'+task, '説明', {}, {}, 100, .1)
            key = request_key(*args)
            store.start(f'ja-extra-{SLOT}-{self.a.source_revision}-{key}', 'series-preparation:ja', self.a.topic_key)
            with patch('ravora.conversation_series.budgeted_inquiry') as model, self.assertRaises(LookupError):
                prep.news_writer(store,None,None,SLOT)(self.a)(*args)
            model.assert_not_called()
