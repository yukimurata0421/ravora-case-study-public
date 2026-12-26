import importlib.util
import unittest
if not importlib.util.find_spec('av') or not importlib.util.find_spec('numpy') or not importlib.util.find_spec('requests'):
    raise unittest.SkipTest('Install the youtube-live extra for this integration test.')

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
"""章の追加時にも出典、直近の失敗、通し読み、最終照合を守る。"""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from complete_luna_feature import prepare, complete, new_chapter
from luna_section_history import plan_from_history
from ravora import ray_speech as speech, ray_perspectives as rp
from ravora.article_reading import EditionHeld
from ravora.database import Database
from ravora.japanese_news_evidence import broadcast_at
from test_luna_feature import OPENING, VIEW, WHY, DETAIL, BASIS, SLOT
from test_ray_perspectives import A, B, output, proposal, yes


class SectionTest(TestCase):
    def setUp(self):
        article = proposal(DETAIL, BASIS, A, B)
        self.supported = rp.match(article, yes, learn_failures=True)
        selected = next(i.focus for i,s in self.supported if i.focus.key=='0-2')
        choice = speech.Choice('feminine','detail',0,0,0,(),(),(),0,0,focus=(selected,),learn_failures=True)
        self.article = replace(article, speech_plan=choice.encode())
        self.assignment = dict(what=['0-0','0-1'], background=['0-3','0-4'],views=[],impact=[],
                               extra=[],ray=['0-2'],omit=[],conflicts=[])
        self.sent = []
        self.verdict = {}

    def plan(self, role='ray', *, omit=(), lead=True, failed=(), attempted=(), article=None, history=None):
        rows = [('what-0', OPENING, '放送局によると、図書館が駅前に返却ポストを増やすそうです。'),
                ('what-1', DETAIL, '図書館が閉まるのは、これまで通り午後7時です。')]
        if role=='ray':
            rows.extend([('background-0',A,'場所を決めるにあたっては、駅前の商店が協力しました。'),
                         ('background-1',B,'来月の開館日を決める期限は、今週末です。')])
        else:
            rows.extend([('ray-0',BASIS,VIEW),('ray-1',BASIS,WHY)])
        lines = [dict(id=i, part=k, speech=s,anchor=a,publishers=['放送局'])for i,(k,a,s)in enumerate(rows)]
        summary = dict(broadcast_jst=broadcast_at(self.article),lines=lines)
        verdict = dict(omit=list(omit),lead_ok=lead,audit={f'id{i}':v for i,v in enumerate(
                       ['新しい報道']*2+(['新しい報道']*2 if role=='ray' else ['本人の判断','判断の理由']))})
        if history is not None:
            request = rp.request(rp.candidates(self.article,learn_failures=True))
            return plan_from_history(history,SLOT,'here',article or self.article,allocation=self.assignment,
                                     sequence=summary,audit=verdict,match_request=request,
                                     match_response=yes('perspective_match',request),attempted=attempted)
        return prepare(article or self.article, self.assignment, summary, verdict, self.supported, seed=5,
                       attempted=attempted,related=(),failed=failed)

    def history(self):
        root = self.enterContext(TemporaryDirectory())
        db = self.enterContext(Database(Path(root)/'test.db').connect())
        for draft in ('first','here','later'):
            db.execute('INSERT INTO ray_news_plans(slot,draft,topic,choice) VALUES(?,?,?,?)',
                       (SLOT,draft,speech.article_key(self.article),self.article.speech_plan))
        return db

    def test_history_ignores_later_drafts_and_earlier_failures_change_the_choice(self):
        db = self.history()
        first = self.plan(history=db).focus
        record = 'INSERT INTO ray_news_failures VALUES(?,?,?,?,?)'
        db.execute(record,(SLOT,'later',first.fragment,first.axis,'review'))
        self.assertEqual(self.plan(history=db).focus,first)
        db.execute(record,(SLOT,'first',first.fragment,first.axis,'review'))
        db.execute('PRAGMA query_only=ON')
        self.assertNotEqual(self.plan(history=db).focus,first)

    def test_history_does_not_reuse_a_declined_view_or_a_prepared_draft(self):
        db = self.history()
        kept = self.plan('background',history=db).focus
        db.execute('INSERT INTO ray_news_failures VALUES(?,?,?,?,?)',
                   (SLOT,'here',kept.fragment,kept.axis,'verification'))
        self.assertIsNone(self.plan('background',history=db))
        self.assertIsNone(self.plan(history=db,article=replace(self.article, speech_plan='')))
        db.execute("UPDATE ray_news_plans SET prepared=1,features='{}' WHERE draft='here'")
        self.assertIsNone(self.plan(history=db))

    def test_history_revalidates_the_original_evidence(self):
        db = self.history()
        title, body, url, publisher = self.article.source_sections[0]
        changed = replace(self.article,source_sections=((title,body.replace('閉館後','翌朝'),url,publisher),))
        with self.assertRaisesRegex(ValueError,'INVALID_NEWS_RELATIONS'):
            self.plan(history=db,article=changed)

    def ask(self, stage, prompt, data, schema, tokens, temp):
        self.sent.append(stage)
        if stage=='ja_deep_write':
            if data['chapter']=='background':
                return dict(facts=[
                    dict(anchor='0-3',speech='駅前の商店が場所選びに協力しました。'),
                    dict(anchor='0-4',speech='来月の開館日を決める期限は、今週末です。')])
            return dict(idea=dict(left='閉館後',right='返却ポスト',take=VIEW,why=WHY,switch=''))
        if stage=='ja_deep_review':
            labels = ['判断','理由'] if data['lines'][0]['kind']=='view' else ['新事実','新事実']
            return dict(coherent=True,verdict=dict(id0=labels[0],id1=labels[1]),reason_index=1)
        self.assertEqual(stage,'ja_deep_sequence')
        return dict(lead_ok=True, omit=[], audit={f'id{i}':(
            '新しい報道' if not line['part'].startswith('ray') else '本人の判断' if line['part']=='ray-0'
            else '判断の理由')for i,line in enumerate(data['lines'])}) | self.verdict

    def test_replaces_only_missing_chapter_and_checks_everything(self):
        for role in ('ray','background'):
            with self.subTest(role=role):
                self.sent.clear()
                judge = Mock(side_effect=yes)
                plan = self.plan(role)
                self.assertEqual(plan.role,role)
                lines = complete(plan, self.ask, judge)
                self.assertGreaterEqual(len(lines),5)
                self.assertEqual(self.sent,['ja_deep_write','ja_deep_review','ja_deep_sequence'])
                self.assertEqual(judge.call_count,1)
                self.assertEqual(judge.call_args.args[0],'perspective_check')

    def test_bad_lead_or_partial_view(self):
        self.assertIsNone(self.plan(lead=False))
        self.assertIsNone(self.plan(omit=[0]))
        self.assertIsNone(self.plan('background',omit=[3]))
        self.assertIsNone(self.plan(omit=[99]))
        self.assertIsNone(self.plan(omit=[False]))
        self.assertIsNone(self.plan(article=replace(self.article,planned_minutes=0)))

    def test_excluded_and_attempted_pairs_cannot_be_reused(self):
        focus = self.plan().focus
        pair = (focus.fragment,focus.axis)
        self.assertNotEqual(self.plan(failed=[pair]).focus,focus)
        self.assertNotEqual(self.plan(attempted=[pair]).focus,focus)
        rejected = [(i.focus.fragment,i.focus.axis) for i,s in self.supported]
        self.assertIsNone(self.plan(failed=rejected))
        self.assignment['conflicts'] = ['0-2']
        self.assertIsNone(self.plan())
        self.assertIsNone(self.plan('background'))

    def test_omitted_lines_are_not_restored(self):
        plan = self.plan('background')
        banned = '駅前の商店が場所選びに協力しました。'
        with self.assertRaises(EditionHeld):
            new_chapter(replace(plan,removed=frozenset([banned])),self.ask)

    def test_sequence_and_final_judge_can_both_veto(self):
        for verdict in (dict(lead_ok=False),dict(omit=[4])):
            self.verdict = verdict
            with self.assertRaises(EditionHeld):
                complete(self.plan(),self.ask,self.fail)
        self.verdict = {}
        with self.assertRaises(EditionHeld):
            complete(self.plan(),self.ask,lambda stage,payload: output(payload,'error'))
