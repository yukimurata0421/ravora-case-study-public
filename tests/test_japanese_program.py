import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from ravora.article_reading import Article, Edition
from ravora.conversation import MemoryStore
from ravora.japanese_program import (SCHEMA, TARGETS, evidence_key, fill_from_bank, fit_chapters, normal, readings,
                                     reusable, select_topics)
from ravora.providers import ProviderError


class JapaneseProgramTests(unittest.TestCase):
    slot = 1796724000

    def article(self, idx, **fields):
        name = '題材'+str(idx)
        url = f'https://ja.wikipedia.org/w/index.php?oldid={idx}'
        ed = Edition('ja',name,'',name,'2026-12-04','日本語版Wikipedia',url,'CC BY-SA 4.0',url,())
        a = Article(ed,(name,),name,(),self.slot+7200,origin='wiki_background',discovery='x_jp',
                    x_poll=3,x_observed=self.slot-600,discovery_region='JP',x_ranks=(3,),
                    event_terms=(name,),wiki_url=url,source_sections=(('背景・'+name,name+'の説明。',url,'日本語版Wikipedia'),))
        return replace(a,**fields)

    def chapter(self,a,text):
        urls=[a.wiki_url]
        return dict(text=text,heading='仕組み',urls=urls,proof='a'*64,written_for=self.slot-86400,
                    source_hash=evidence_key(a,urls))

    def test_select_before_the_slot_and_allocate_only_ten_distinct_subjects(self):
        source = [self.article(i) for i in range(20)]
        source += [self.article(20,x_observed=self.slot+1),self.article(21,x_observed=self.slot-4*86400)]
        picked = select_topics(source,self.slot,{source[0].topic_key},{'題材1'})
        self.assertEqual(len({a.topic_key for a in picked}),10)
        self.assertFalse(set(['題材0','題材1','題材20','題材21']) & {a.trend for a in picked})
        self.assertEqual(sum(TARGETS),120)

    def test_bank_bound_to_revision_and_overlap_uses_actual_text(self):
        a=self.article(3)
        first=self.chapter(a,'以前に説明した熱帯の海水温の比較。')
        different=self.chapter(a,'貿易風が弱まった期間の観測。')
        self.assertTrue(reusable(first,a))
        self.assertFalse(reusable(first,self.article(4)))
        self.assertFalse(reusable(dict(first,text='今日の観測です。'),a))
        item=dict(key=a.topic_key,article=asdict(a),target_minutes=20,available=[first,different,first])
        fit_chapters([item],[normal(first['text'])])
        self.assertEqual(len(item['chapters']),2)
        self.assertAlmostEqual(item['overlap_seconds'],item['chapters'][0]['seconds'])
        plan=dict(schema=SCHEMA,slot=self.slot,topics=[item])
        output=readings(json.loads(json.dumps(plan)),self.slot)[a.topic_key]
        self.assertEqual(output[0].planned_minutes,30)
        self.assertEqual([c[0].text for c in output[1]],[first['text'],different['text']])
        with self.assertRaises(ValueError):readings(plan,self.slot+86400)

    def test_empty_assignment_can_use_one_standalone_chapter_from_yesterday(self):
        a = self.article(2,x_observed=self.slot-86400)
        old = self.chapter(a,'題材2の観測点で気温を測りました。')
        second = self.chapter(a,'題材2では観測記録に従って前月の気温とも比較できます。')
        yesterday = {self.slot-86400:{'topics':[dict(key=a.topic_key,article=asdict(a),available=[old,second])]}}
        empty = []
        fill_from_bank(empty,[],yesterday,self.slot,())
        self.assertEqual(len(empty),1)
        self.assertEqual(empty[0]['available'],[second])
        denied = []
        fill_from_bank(denied,[],yesterday,self.slot,a.event_terms)
        self.assertEqual(denied,[])

    def test_saved_request_cannot_be_dispatched_twice_under_the_same_slot(self):
        with TemporaryDirectory() as folder:
            store = MemoryStore(Path(folder)/'ledger')
            store.start('t','series-preparation:ja','program')
            def claim():
                key = store.prepare_call('t','gemini','generate',{'ja_prewrite_slot':self.slot,'ja_prewrite_request':'same'},
                                         model='gemini-3.5-flash-lite',mode='cloud')
                store.dispatch_budgeted_reply(key,600,300,1,20)
                return key
            key = claim()
            store.call_state(key,'outcome_unknown')
            with self.assertRaisesRegex(ProviderError,'JA_PREWRITE_REQUEST_ALREADY_DISPATCHED'):
                claim()

    def test_same_slot_cap_is_atomic_and_does_not_reset_on_reopen(self):
        with TemporaryDirectory() as folder:
            path=Path(folder)/'budget.db'
            store=MemoryStore(path)
            store.start('t','series-preparation:ja','program')
            def reserve(slot):
                summary={'ja_prewrite_slot':slot}
                call=store.prepare_call('t','gemini','generate',summary,model='gemini-3.5-flash-lite',mode='cloud')
                try:
                    store.dispatch_budgeted_reply(call,1000,20_000,1,20)
                except ProviderError as error:
                    self.assertEqual(str(error),'JA_PREWRITE_SLOT_LIMIT')
                    store.call_state(call,'cancelled_before_send')
                    return False
                return True
            with ThreadPoolExecutor(max_workers=4) as workers:
                self.assertEqual(sum(workers.map(reserve,[self.slot]*5)),3)
            store=MemoryStore(path)
            self.assertFalse(reserve(self.slot))
            self.assertTrue(reserve(self.slot+86400))
            with store.connect() as db:
                total,=db.execute("SELECT SUM(json_extract(summary,'$.reply_reserved_microusd')) FROM provider_calls WHERE attempted=1 AND json_extract(summary,'$.ja_prewrite_slot')=?",(self.slot,)).fetchone()
            self.assertLessEqual(total,200_000)


if __name__ == '__main__':
    unittest.main()
