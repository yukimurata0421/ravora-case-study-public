"""見解の失敗は放送履歴にしない。別の根拠に移っても同じ審査を通す。"""
import importlib.util
import unittest
if not importlib.util.find_spec('av') or not importlib.util.find_spec('numpy') or not importlib.util.find_spec('requests'):
    raise unittest.SkipTest('Install the youtube-live extra for this integration test.')

from dataclasses import replace
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from ravora import luna_brief, ray_perspectives as rp, ray_speech as speech
from ravora.database import Database, MIGRATIONS
from ravora.japanese_news_desk import _chapter_order
from ravora.japanese_news_evidence import broadcast_at
from ravora.luna_news import LunaBank
from ravora.providers import ProviderError
from test_luna_feature import OPENING, SLOT, VIEW, WHY, line
from test_ray_perspectives import A, B, C, proposal, yes, output


class FailureMemory(TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.store = Database(self.root / 'dev.db')
        self.article = proposal(A, B)

    def plan(self, name='one', *, article=None, judge=yes, store=None, slot=SLOT):
        return speech.plan_article(store or self.store, slot, article or self.article, draft=name,
                                   perspective_judge=judge, learn_failures=True)

    def rows(self):
        with self.store.connect() as db:
            return list(db.execute('SELECT draft,fragment,lens,reason FROM ray_news_failures ORDER BY rowid'))

    def test_upgrade_and_old_plan(self):
        prior = self.root / 'before'
        prior.mkdir()
        for p in MIGRATIONS.glob('[0-9][0-9][0-9]_*.sql'):
            if int(p.name[:3]) <= 41:
                (prior / p.name).symlink_to(p)
        old = Database(self.root / 'upgrade.db', migrations=prior)
        existing = speech.plan_article(old, SLOT, self.article, draft='fixed', perspective_judge=yes)
        self.assertNotIn('learn_failures', existing.speech_plan)
        judge = Mock(side_effect=yes)
        with self.assertRaisesRegex(ValueError, 'NEWS_FAILURE_HISTORY_REQUIRED'):
            self.plan('new', store=old, judge=judge)
        judge.assert_not_called()
        old.migrate(MIGRATIONS)
        self.assertEqual(existing.speech_plan, self.plan('fixed', store=old, judge=judge).speech_plan)
        judge.assert_not_called()
        self.assertTrue(speech.Choice.decode(self.plan('new', store=old).speech_plan).learn_failures)

    def test_requires_opt_in_and_writable_history(self):
        with self.assertRaises(ValueError):
            self.plan(judge=None)
        with self.assertRaises(ValueError):
            self.plan(store=Database.existing(self.store.path))
        with self.assertRaises(ValueError):
            LunaBank(self.store, None, learn_failures=True)
        legacy = speech.plan_article(self.store, SLOT, self.article, draft='old', perspective_judge=yes)
        with self.assertRaises(ValueError):
            speech.rejected(self.store, SLOT, legacy, speech.Choice.decode(legacy.speech_plan).focus[0],
                            'extract', draft='old')
        self.assertEqual(self.rows(), [])

    def test_durable_once_and_separate_from_accepted(self):
        planned = self.plan()
        matched = speech.Choice.decode(planned.speech_plan)
        f, g = matched.focus
        for _ in range(2):
            speech.rejected(self.store, SLOT, planned, f, 'extract', draft='one')
        self.assertEqual(self.rows(), [('one', f.fragment, f.axis, 'extract')])
        reopened = Database.existing(self.store.path, readonly=False)
        judge = Mock(side_effect=AssertionError)
        self.assertEqual(self.plan(store=reopened, judge=judge).speech_plan, planned.speech_plan)
        judge.assert_not_called()
        with reopened.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM ray_speech_history').fetchone(), (0,))
            self.assertEqual(db.execute('SELECT features,prepared FROM ray_news_plans').fetchone(), (None,None))
        refs = {'0-1': A,'0-2': B}
        def script(x):
            return [line(t, 'view/ray-0', refs[x.key]) for t in (VIEW,WHY)]
        with self.assertRaisesRegex(ValueError, 'REJECTED_NEWS_FOCUS'):
            speech.prepared(reopened, SLOT, planned, script(f), draft='one')
        speech.prepared(reopened, SLOT, planned, script(g), draft='one')
        speech.rejected(self.store, SLOT, planned, g, 'review', draft='one')
        self.assertEqual(len(self.rows()), 1)
        later = speech.Choice.decode(self.plan('two').speech_plan)
        self.assertEqual((later.related, later.recent), (1,1))
        self.assertEqual(later.evidence, (g.anchor,))

    def test_reject_wrong_id_or_data(self):
        a = self.plan()
        f = speech.Choice.decode(a.speech_plan).focus[0]
        for slot, d, x, reason in [(SLOT+1,'one',f,'extract'),(SLOT,'one',f,'timeout'),
                                    (SLOT,'abc',f,'review'),(SLOT,'one',replace(f,fragment='f'*64),'extract')]:
            with self.assertRaises(ValueError):
                speech.rejected(self.store,slot,a,x,reason,draft=d)
        self.assertFalse(self.rows())

    def test_deprioritize_same_pair_only_and_age_out(self):
        first = self.plan()
        selection = speech.Choice.decode(first.speech_plan)
        f, g = selection.focus
        options = [(i,.94) for i in rp.candidates(self.article) if i.focus in (f,g)]
        self.assertEqual(len(options),2)
        def top(slot=SLOT, topic=speech.article_key(self.article), empty=False):
            with self.store.connect() as db:
                decision = speech.choose(db, slot=slot,topic=topic,empty=empty,learn_failures=True,
                                         seed=3,supported=options)
            return decision.focus[0]
        f = top()
        speech.rejected(self.store, SLOT, first, f, 'extract', draft='one')
        self.assertNotEqual(top(),f)
        self.assertEqual(top(empty=True),f)
        self.assertEqual(top(slot=SLOT+1),f)
        self.assertEqual(top(topic='different'),f)
        for n in range(12):
            self.plan(f'other{n}')
        self.assertEqual(top(),f)
        self.assertEqual(len(self.rows()),1)

    def test_independent_question_or_speaker_and_no_permanent_veto(self):
        art = proposal(C)
        planned = self.plan(article=art)
        choice = speech.Choice.decode(planned.speech_plan)
        items = [(x,.92) for x in rp.candidates(art,learn_failures=True)]
        f, = rp.rank(items,[],choice)
        self.assertEqual(len({x.focus.fragment for x,_ in items}),2)
        same = [r for r in items if r[0].focus.fragment==f.fragment]
        failures = [(f.fragment,f.axis)]*6
        self.assertNotEqual(rp.rank(items,[],choice,failures=failures)[0], f)
        if len(same)>1:
            self.assertNotEqual(rp.rank(same,[],choice,failures=failures)[0], f)
        exact = [r for r in same if r[0].focus==f]
        self.assertEqual(rp.rank(exact,[],choice,failures=failures),(f,))

    def test_final_verification_is_recorded_once(self):
        planned = self.plan()
        f = speech.Choice.decode(planned.speech_plan).focus[0]
        bad = lambda _,p:output(p, lambda k:'error' if k=='person' else 'clear')
        record = partial(speech.rejected,self.store,SLOT,planned,draft='one')
        for _ in range(2):
            self.assertFalse(rp.review(planned, [line(VIEW,'view/ray-0',{'0-1':A,'0-2':B}[f.key])],
                                       bad,rejected=record))
        self.assertEqual(self.rows(),[('one',f.fragment,f.axis,'verification')])


class SecondChoice(TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.db = Database(Path(work.name)/'db')
        self.art = speech.plan_article(self.db,SLOT,proposal(A,B),draft='d',perspective_judge=yes,learn_failures=True)
        self.choice = speech.Choice.decode(self.art.speech_plan)
        self.f,self.g = self.choice.focus
        self.save = Mock(side_effect=partial(speech.rejected,self.db,SLOT,self.art,draft='d'))
        self.send = Mock()
        self.writer = luna_brief.feature_writer(self.send,choice=self.choice,article=self.art,rejected=self.save)
        self.excerpts = {'0-0':OPENING,'0-1':A,'0-2':B}
        self.base = dict(broadcast_jst=broadcast_at(self.art),
                         sources=[dict(id='0',title='図書館',excerpts=self.excerpts)])
        self.send.return_value = dict(what=['0-0'],ray=[self.f.key,self.g.key],omit=[],conflicts=[],
                                      background=[],views=[],impact=[],extra=[])
        self.plan = self.writer('ja_deep_plan','',self.base,dict(properties={'ray':{'type':'array'}}),700,0.)
        self.assertEqual(self.plan['ray'],[self.f.key,self.g.key])

    def write(self, value):
        self.send.return_value = value
        return self.writer('ja_deep_write','',dict(self.base,chapter='ray',earlier=[]),{},750,.4)

    def draft(self,f):
        text = self.excerpts[f.key]
        return dict(idea=dict(left=text[2:6],right=text[-6:-1],take=VIEW,why=WHY,switch=''))

    def test_blank_then_other_clause_with_independent_review(self):
        self.assertIsNone(self.write(dict(idea=dict.fromkeys(('left','right','take','why','switch'),''))))
        self.save.assert_called_once_with(self.f,'extract')
        self.assertTrue(self.writer.next_opinion())
        d = self.write(self.draft(self.g))
        self.assertTrue(d)
        self.assertEqual({l['anchor'] for l in d['lines'] if l},{self.g.key})
        self.assertFalse(self.writer.next_opinion())
        self.assertEqual(len(self.send.call_args.args[2]['sources'][0]['excerpts']),1)
        self.assertTrue(all(t in self.excerpts[self.g.key] for t in self.send.call_args.args[2]['cues']))

    def test_unknown_or_no_reply_does_not_trigger_alternative(self):
        self.assertIsNone(self.write(None))
        self.assertFalse(self.writer.next_opinion())
        self.send.side_effect = ProviderError('UNKNOWN')
        with self.assertRaises(ProviderError):
            self.write(None)
        self.assertFalse(self.writer.next_opinion())
        self.save.assert_not_called()

    def test_review_declined_then_explicit_other_choice_only(self):
        d = self.write(self.draft(self.f))
        self.assertFalse(self.writer.next_opinion())
        self.send.return_value = dict(coherent=False)
        self.assertIsNone(self.writer('ja_deep_review','',
                        dict(self.base,lines=[x for x in d['lines']if x]),{},700,.1))
        self.save.assert_called_once_with(self.f,'review')
        self.assertTrue(self.writer.next_opinion())
        self.assertIsNone(self.write(dict(idea=dict.fromkeys(('left','right','take','why','switch'),''))))
        self.assertEqual(self.save.call_args.args,(self.g,'extract'))
        self.assertFalse(self.writer.next_opinion())

    def test_cannot_restore_excluded_or_deplete_reports(self):
        plan = dict(what=['a'],ray=['b'],extra=['c','d'],background=['e','f'],impact=[],views=[],
                    conflicts=['g'],omit=['h'])
        self.assertEqual(luna_brief._reserve_opinion(plan,'aefghb'),plan)
        spare = luna_brief._reserve_opinion(plan,'abgcde')
        self.assertEqual((spare['ray'],spare['extra']), (['b','c'],['d']))
        self.assertEqual(plan['extra'],['c','d'])
        self.assertEqual([n for n,_ in _chapter_order(lambda:None)].count('ray'),1)

    def test_invalid_choice_and_unused_observation(self):
        self.assertRaises(ValueError,speech.Choice.decode,replace(self.choice,focus=()).encode())
        self.assertEqual(self.write(None),None)
        self.assertEqual(len(list(_chapter_order(self.writer))),5)
