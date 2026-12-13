from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from unittest import TestCase
from unittest.mock import Mock, patch

from ravora.article_reading import Line
from ravora.japanese_news_bank import Bank
from ravora.japanese_news_desk import paragraphs
from ravora.japanese_news_radio import assemble, excerpts, prepare_radio, reports, save, saved
from ravora.japanese_news_rewrite import near_copy, rewrite_rejected
from ravora.providers import ProviderError
from test_japanese_news_bank import article, DRAFT, REVIEW, SLOT, REPORT, PICKUP


class RewriteTests(TestCase):
    def setUp(self):
        self.a = replace(article(), retrieval=(('brief_slot', str(SLOT)),))
        self.f = (Line('discussion', 0, '市の交通局が週末の試験運行を始めたよ。', REPORT, '',
                       'ja-news/report/0', 'a'*64, self.a.expires),)
        self.ok = dict(anchor='0', point='買い物の帰りに使いたい', speech=['帰りの便が買い物の時間と合えば便利だね。'])
        self.bad = dict(anchor='0', point='新しい路線を応援する', speech=['これからも応援しているよ。'])
        self.s = dict(blocks=[self.ok, self.bad], question='朝と夕方ならどちらがいい？', answer='私は夕方の便がいいな。')
        self.d = dict(hold=False, keep=[0], drop_reports=[], exchange=True)
        self.plan = dict(p1=dict(issue='shallow', basis='f0', note='応援から週末に限った調査の限界へ'))
        self.changes = dict(p1=dict(point='週末だけでは平日の混雑を測れない', report='',
                                    speech=['休日に空いていても、通勤時の混雑まではわからないと思うな。']))
        self.review = dict(risk='ordinary', exchange=False, b0=True)
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.bank = Bank(Path(self.temp.name)/'bank.db')

    def run_rewrite(self, *answers):
        self.ask = Mock(side_effect=list(answers))
        return rewrite_rejected(self.a, self.f, self.s, self.d, [], self.ask)

    def test_repair_links_reason_source_and_new_verdict_then_survives_restart(self):
        s, d = self.run_rewrite(self.plan, self.changes, self.review)
        self.assertEqual([c.args[0] for c in self.ask.call_args_list],
                         ['ja_radio_diagnose', 'ja_radio_rewrite', 'ja_radio_review'])
        tasks = self.ask.call_args_list[1].args[2]['tasks']
        self.assertEqual(tasks['p1']['note'], self.plan['p1']['note'])
        self.assertIn(self.ok['speech'][0], self.ask.call_args_list[2].args[2]['aired'])
        self.assertEqual(d['keep'], [0, 2])
        self.assertEqual(d['rewrite']['p1']['status'], 'accepted')
        self.assertTrue(d['exchange'])
        self.assertEqual(s['blocks'][0], self.ok)
        self.assertEqual(save(self.bank, self.a, self.f, s, d, []), 2)
        chapters, notes = saved(self.bank, self.a, self.f)
        self.assertEqual([l.text for l in chapters[-1]], [self.s['question'], self.s['answer']])
        self.assertEqual(chapters[2][0].text, self.changes['p1']['speech'][0])
        self.assertNotIn(self.bad['speech'][0], [l.text for c in chapters for l in c])
        self.assertEqual(rewrite_rejected(self.a, self.f, s, d, [], Mock(side_effect=AssertionError)), (s, d))

    def test_review_omission_wrong_key_unapproved_numbers_and_duplicate_do_not_air(self):
        for answers in [
                [dict(p1=dict(issue='omit',basis='none',note='根拠不足'))],
                [dict(p1=dict(issue='shallow',basis='s999',note='誤参照'))],
                [self.plan, dict(p0=self.changes['p1'])],
                [self.plan, dict(p1=dict(self.changes['p1'],ref='0'))],
                [self.plan, dict(p1=dict(self.changes['p1'],speech=self.ok['speech']))],
                [self.plan, self.changes, {}],
                [self.plan, self.changes, dict(self.review, b0=False)],
                [self.plan, dict(p1=dict(self.changes['p1'],speech=['運賃は4500円だよ。'])), self.review],
                [self.plan, LookupError()]]:
            with self.subTest(answers=answers):
                s, d = self.run_rewrite(*answers)
                self.assertEqual(d['keep'], [0])
                self.assertNotEqual(d['rewrite']['p1']['status'],'accepted')
                self.assertEqual(assemble(self.a,self.f,s,d,[]),assemble(self.a,self.f,self.s,self.d,[]))

    def test_fresh_source_requires_its_own_report_and_is_bound_to_its_digest(self):
        plan = dict(p1=dict(self.plan['p1'], basis='s0'))
        s, d = self.run_rewrite(plan, self.changes)
        self.assertEqual(d['keep'], [0])
        report = '市は利用者の声を聞いてから、本格運行を決めるそうだよ。'
        s, d = self.run_rewrite(plan, dict(p1=dict(self.changes['p1'], report=report)), self.review)
        chapters, _ = assemble(self.a,self.f,s,d,[])
        self.assertEqual(chapters[2][0].text,report)
        self.assertEqual(chapters[2][0].evidence_sha256,chapters[2][1].evidence_sha256)

    def test_bad_source_intro_can_be_replaced_once_but_requires_review(self):
        plan = dict(p1=dict(self.plan['p1'], basis='s0'))
        source = excerpts(self.a, self.f)['0'][2]
        changes = dict(p1=dict(self.changes['p1'], report=source))
        report = '市は利用者の声を聞いてから、本格運行を決めるそうだよ。'
        s, d = self.run_rewrite(plan, changes, dict(p1=report), self.review)
        self.assertEqual([c.args[0] for c in self.ask.call_args_list][2:], ['ja_radio_intro', 'ja_radio_review'])
        self.assertEqual(d['rewrite']['p1']['intro_check'], 'copy')
        self.assertEqual(d['rewrite']['p1']['status'], 'accepted')
        self.assertEqual(s['blocks'][-1]['report'], report)
        self.assertEqual(s['blocks'][-1]['speech'], self.changes['p1']['speech'])
        for answer in [dict(p1=source), dict(p1=''), dict(p2=report), dict(p1=None), dict(p1=report)]:
            with self.subTest(answer=answer):
                _, d = self.run_rewrite(plan, changes, answer, dict(self.review, b0=False))
                self.assertEqual(d['keep'], [0])
                self.assertNotEqual(d['rewrite']['p1']['status'], 'accepted')
                self.assertEqual(sum(c.args[0]=='ja_radio_intro' for c in self.ask.call_args_list), 1)

    def test_numeric_or_quote_changes_alone_are_still_a_source_copy(self):
        source = '市の交通局の発表では、利用者の意見を受けて「市役所前」のバス停を１２月１日から移す。'
        self.assertTrue(near_copy('交通局の発表では利用者の意見を受けて市役所前のバス停を十二月一日から移すそうだよ。', source))
        self.assertFalse(near_copy('十二月から市役所前で待つ場所が変わるのは、乗る人の要望がきっかけなんだって。', source))

    def test_existing_fact_removes_the_cue_before_review_and_limits_the_evidence(self):
        source = excerpts(self.a, self.f)['0'][2]
        self.f = (replace(self.f[0], text='利用者の声で本格運行の時期が変わるかもしれないよ。'),)
        self.assertEqual(excerpts(self.a, self.f)['0'][2], source)
        plan = dict(p1=dict(self.plan['p1'], basis='s0'))
        changes = dict(p1=dict(self.changes['p1'], report='市は利用者の声を聞いてから、本格運行を決めるそうだよ。'))
        s, d = self.run_rewrite(plan, changes, dict(p1='0'), self.review)
        self.assertEqual(d['rewrite']['p1']['status'], 'accepted')
        self.assertEqual(d['rewrite']['p1']['prior_fact'], '0')
        self.assertEqual(s['blocks'][-1], self.changes['p1'] | dict(anchor='0'))
        self.assertEqual(self.ask.call_args_list[-1].args[2]['blocks']['b0'], s['blocks'][-1])
        for response in [dict(p1='omit'), dict(p1='999'), dict(p2='0')]:
            _, d = self.run_rewrite(plan, changes, response)
            self.assertEqual(d['keep'], [0])
            self.assertEqual(self.ask.call_count, 3)

    def test_local_rejection_reason_and_duplicate_role_are_recorded(self):
        self.s['blocks'][1] = dict(self.bad, speech=['私の職場では後輩がいつも先に乗るよ。'])
        self.d.update(keep=[0,1])
        s, d = self.run_rewrite(self.plan,self.changes,self.review)
        self.assertEqual(d['rewrite']['p1']['check'],'persona')
        self.assertEqual(d['keep'],[0,2])

    def test_colliding_ideas_can_only_draw_on_remaining_facts(self):
        self.f += (replace(self.f[0], text='駅の乗り場は買い物通りの向かい側なんだよ。', check='ja-news/report/1'),)
        self.s['blocks'].append(dict(self.bad, point='停留所の場所が気になる'))
        both = dict(self.plan, p2=self.plan['p1'])
        idea = dict(basis='f1', point='帰りの荷物と横断歩道',
                    speech=['荷物が多いときは道を渡る手間も気になりそうだね。'])
        for basis, keep in [('f1',[0,3,4]),('f0',[0,3]),('none',[0,3])]:
            with self.subTest(basis=basis):
                s, d = self.run_rewrite(both, self.changes, self.review,
                                        dict(p2=dict(idea, basis=basis)), self.review)
                call = self.ask.call_args_list[3]
                self.assertEqual(call.args[0], 'ja_radio_reassign')
                self.assertEqual(list(call.args[2]['facts']), ['f1'])
                self.assertEqual(d['keep'], keep)
                if basis == 'f1':
                    self.assertEqual(d['rewrite']['p2']['reassigned'], 'f1')
                    self.assertEqual(s['blocks'][4]['anchor'], '1')
                    self.assertEqual(self.ask.call_count, 5)

    def test_no_rewrite_for_holds_sensitive_topics_or_when_all_passed(self):
        offline = Mock(side_effect=AssertionError)
        for a,d in [(self.a,dict(self.d,hold=True)), (self.a,dict(self.d,keep=[0,1])),
                    (replace(self.a,edition=replace(self.a.edition,title='意識不明の重体')),self.d),
                    (replace(self.a,edition=replace(self.a.edition,title='竜巻への警戒情報')),self.d)]:
            self.assertEqual(rewrite_rejected(a,self.f,self.s,d,[],offline),(self.s,d))
        _, held = self.run_rewrite(self.plan, self.changes, dict(self.review, risk='victim'))
        self.assertTrue(held['hold'])
        self.assertEqual(held['rewrite']['p1']['status'], 'held')

    def test_budget_exhaustion_preserves_original_and_playback_does_not_retry(self):
        self.bank.record(SLOT, PICKUP, SLOT-3000, 'ready', article())
        base = list(paragraphs(self.a, Mock(side_effect=[DRAFT,REVIEW]), self.bank))
        with patch('time.time',return_value=SLOT-600), \
                patch('ravora.japanese_news_radio.propose',return_value=self.s), \
                patch('ravora.japanese_news_radio.review_story',return_value=self.d):
            with self.assertRaises(ProviderError):
                prepare_radio(self.bank,SLOT,lambda _: Mock(side_effect=ProviderError('limit')),time.monotonic()+10)
            self.assertEqual(prepare_radio(self.bank,SLOT,Mock(side_effect=AssertionError),time.monotonic()+10),0)
        out = list(paragraphs(self.a,Mock(side_effect=AssertionError),self.bank))
        self.assertEqual(out,saved(self.bank,self.a,reports(self.a,base))[0])
        self.assertIn(self.ok['speech'][0],[l.text for c in out for l in c])
