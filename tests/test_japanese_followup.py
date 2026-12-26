import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from ravora.conversation import MemoryStore
from ravora.japanese_followup import QUESTION, REVIEW, WRITE, pursue, signature
from ravora.japanese_perspective import commentary_plan
from ravora.japanese_program import article_from, normal, readings
from ravora.providers import ProviderError
import test_japanese_perspective as perspective_fixture


class JapaneseFollowupTests(unittest.TestCase):
    def setUp(self):
        self.plan=perspective_fixture.JapanesePerspectiveTests().program()
        commentary_plan(self.plan,{},[],lambda rows,ctx:[
            '返却口の高さに注目したよ。|子ども自身の手が届くかどうかで、一人で返せる場所の意味が変わるから。'])
        self.topic=self.plan['topics'][0]
        self.a=article_from(self.topic['article'])
        self.slot=self.plan['slot']
        self.child='https://example.jp/design/report'
        self.excerpt='利用者と車いすの当事者が一緒に試作機で操作を確かめました。'
        self.answer='発行元の設計記録には、試作の段階で車いすの利用者が操作を試したとあります。返却口の位置は、実際の使い方を確かめながら決めていたんですね。'
        self.doc=dict(url=self.child,title='返却口の設計記録',publisher='発表元',captured=self.slot-20,
                      version=self.slot-40,passages=[self.excerpt])
        self.sources=Mock(return_value=dict(documents=[self.doc],attempted_urls=1,index_failures=0))
        self.writer=Mock(side_effect=lambda stage,*_:{
            QUESTION:{'question':'返却口の使いやすさを誰が試したのかな？','query':'返却口 試作'},
            WRITE:{'doc':0,'answer':self.answer,'excerpt':self.excerpt},
            REVIEW:{'approved':True,'reason':'試作と参加者の記録に根拠がある。'}}[stage])
        script_dir=str(Path(__file__).resolve().parents[1]/'scripts')
        with patch.object(sys,'path',[script_dir,*sys.path]):
            import japanese_followup_sources
        self.fetch=japanese_followup_sources

    def prepare(self, **kwargs):
        pursue(self.plan,{},lambda _:self.writer,self.sources,**kwargs)
        return self.plan['followups'][0]

    def test_positive_roundtrip_and_tamper_or_deferred_capture(self):
        base=self.plan['seconds']
        result=self.prepare()
        self.assertEqual(result['status'],'accepted')
        self.assertGreater(result['seconds'],result['answer_seconds'])
        self.assertAlmostEqual(base+result['seconds'],self.plan['seconds'])
        data=json.loads(json.dumps(self.plan))
        chapter=data['topics'][0]['chapters'][-1]
        lines=readings(data,self.slot)[self.topic['key']][1][-1]
        self.assertEqual(''.join(l.text for l in lines),chapter['text'])
        chapter['text']+='本文改変'
        with self.assertRaises(ValueError):
            readings(data,self.slot)
        chapter['text']=chapter['question']+chapter['answer']
        chapter['captured']=self.slot+1
        chapter['proof']=signature(chapter)
        with self.assertRaises(ValueError):
            readings(data,self.slot)
        data['replay']=True
        readings(data,self.slot)
        chapter['version']=None
        chapter['proof']=signature(chapter)
        with self.assertRaises(ValueError):
            readings(data,self.slot)

    def test_previous_day_other_topic_and_mirrored_release(self):
        self.assertEqual(self.prepare(earlier_copy=[normal(self.answer)])['status'],'already_spoken')
        self.assertEqual(self.writer.call_count,2)
        self.doc['passages']=[self.topic['article']['source_sections'][0][1]]
        self.excerpt=self.doc['passages'][0]
        self.assertEqual(self.prepare()['status'],'no_supported_answer')

    def test_no_document_and_rejected_or_unavailable_review_give_zero_credit(self):
        self.sources.return_value['documents']=[]
        self.assertEqual(self.prepare()['status'],'no_additional_document')
        self.writer.assert_called_once()
        self.sources.return_value['documents']=[self.doc]
        original=self.writer.side_effect
        self.writer.side_effect=lambda stage,*args: {'approved':False} if stage==REVIEW else original(stage,*args)
        self.assertEqual(self.prepare()['status'],'review_rejected')
        self.writer.side_effect=ProviderError('JA_PREWRITE_REQUEST_ALREADY_DISPATCHED')
        self.assertEqual(self.prepare()['status'],'question_held')
        self.assertEqual(len(self.topic['chapters']),2)
        self.assertEqual(self.plan['followup_seconds'],0)

    def test_discovery_requires_an_issuer_and_a_dated_document_for_historical_retrieval(self):
        f=self.fetch
        head='<html><head><title>発表元の返却口の設計</title></head>'
        body='<article><p>'+self.excerpt+'</p></article>'
        dated='<meta property="article:published_time" content="2026-12-04T12:00:00+09:00">'
        def html(extra):
            return (head.replace('</head>',extra+'</head>')+body+'</html>').encode()
        def verify(url,extra,hosts=()):
            return f.document(url,html(extra),self.a,hosts,self.slot+10,self.slot,['試作','返却口'])
        self.assertIsNotNone(verify(self.child,dated))
        self.assertIsNone(verify(self.child,'<time datetime="2026-12-04">別記事・開演日</time>'))
        self.assertIsNone(verify(self.child,dated+'<meta property="article:modified_time" content="2026-12-09">'))
        self.assertIsNone(verify(self.child,dated.replace('2026-12-04T12:00:00+09:00','2026-12-08')))
        other='https://unrelated.example.jp/report'
        self.assertIsNone(verify(other,dated))
        self.assertIsNone(verify(self.a.edition.url,dated))
        with TemporaryDirectory() as folder:
            calls=[]
            def get(url):
                calls.append(url)
                if url==self.a.edition.url:
                    return ('<main><a href="'+self.child+'">返却口の試作</a></main>').encode()
                if url==self.child:
                    return html(dated)
                raise OSError('no index')
            args=(self.a,'どんな試作を行ったの？',['返却口','試作'],self.slot)
            result=f.discover(*args,get,Path(folder))
            self.assertEqual([d['url'] for d in result['documents']],[self.child])
            self.assertEqual(result['index_failures'],2)
            offline=f.discover(*args,Mock(side_effect=AssertionError('offline issued HTTP')),Path(folder),offline=True)
            self.assertEqual(offline,result)

    def test_background_can_locate_an_official_site_but_cannot_supply_the_answer(self):
        a=replace(self.a,origin='wiki_background',wiki_url='https://ja.wikipedia.org/w/index.php?oldid=88')
        wiki=dict(parse=dict(title='図書館',revid=88,text=(
            '<table class="infobox"><tr><th>公式サイト</th><td><a class="external" href="https://example.jp/library/">'
            '公式サイト</a></td></tr></table>')))
        def get(url):
            if 'w/api.php' in url:
                return json.dumps(wiki).encode()
            return '<title>図書館公式サイト</title>'.encode()
        with patch.object(self.fetch.time,'time',return_value=self.slot-10):
            seed=self.fetch.official_seed(a,get,self.slot)
            self.assertEqual(seed.edition.url,'https://example.jp/library/')
            self.assertEqual(seed.edition.publisher,'図書館公式サイト')
            wiki['parse']['title']='別の団体'
            self.assertIsNone(self.fetch.official_seed(a,get,self.slot))

    def test_question_cap_and_bucket_do_not_reset_with_new_process(self):
        with TemporaryDirectory() as folder:
            file=Path(folder)/'budget.sqlite3'
            store=MemoryStore(file)
            store.start('t','series-preparation:ja','test')
            def reserve(item):
                stage,request,tokens=item
                call=store.prepare_call('t','gemini','generate',
                    dict(purpose=stage,ja_prewrite_slot=self.slot,ja_prewrite_request=request),
                    model='gemini-3.5-flash-lite',mode='cloud')
                try:
                    store.dispatch_budgeted_reply(call,50,tokens,1,5)
                except ProviderError as error:
                    store.call_state(call,'cancelled_before_send')
                    return str(error)
                return 'sent'
            with ThreadPoolExecutor(max_workers=4) as workers:
                results=list(workers.map(reserve,[(QUESTION,str(i),50) for i in range(4)]))
            self.assertEqual(results.count('sent'),3)
            self.assertIn('JA_FOLLOWUP_QUESTION_LIMIT',results)
            store=MemoryStore(file)
            winner=str(results.index('sent'))
            self.assertEqual(reserve((QUESTION,winner,50)),'JA_PREWRITE_REQUEST_ALREADY_DISPATCHED')
            self.assertEqual(reserve((QUESTION,'fourth',50)),'JA_FOLLOWUP_QUESTION_LIMIT')
            self.assertEqual(reserve((WRITE,'too-big',30_000)),'JA_PREWRITE_SLOT_LIMIT')
            self.assertEqual(reserve(('ja_manuscript_write','base',30_000)),'sent')


if __name__=='__main__':
    unittest.main()
