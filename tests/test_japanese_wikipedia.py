from dataclasses import replace
from datetime import datetime, timezone
import json
from unittest import TestCase
from unittest.mock import Mock
from urllib.parse import urlsplit,parse_qs
from ravora.article_reading import Article,Edition,EditionHeld
from ravora.japanese_event import Context
from ravora.japanese_wikipedia import Lead,revision,corroborated,with_lead
from ravora.japanese_manuscript import chapters,on_date
from ravora.news_followup import Library,feature_sources
from ravora.conversation_series import estimated_seconds

OBS=datetime(2026,12,8,10,tzinfo=timezone.utc).timestamp()
FACT='海洋観測の結果は毎月集計され、観測点ごとの海水温の変化を比較できます。'
WIKI='https://ja.wikipedia.org/w/index.php?oldid=8'
SOURCE='https://ocean.example.jp/news/12'
class JapaneseWikipediaTests(TestCase):
    def test_reads_pinned_lead_and_overview_even_if_page_changes(self):
        calls=[]
        def get(url):
            q={k:v[0] for k,v in parse_qs(urlsplit(url).query).items()};calls.append(q)
            if q['action']=='query':
                v={'query':{'pages':[dict(ns=0,pageid=17,title='海洋観測',revisions=[dict(revid=8,timestamp='2026-12-08T09:00:00Z',slots={'main':{'content':FACT}})])]}}
            else:
                self.assertEqual(q['oldid'],'8')
                v={'parse':dict(pageid=17,revid=8,properties={},categories=[],sections=[dict(line='概要',level='2',index='1')],
                                text='<p>'+FACT+'</p><table><tr><td><p>ここは除外する</p></td></tr></table>')}
            return json.dumps(v).encode()
        lead=revision(get,'海洋観測',OBS)
        self.assertEqual(lead.paragraphs,(FACT,))
        self.assertEqual([x['section'] for x in calls if 'section' in x],['0','1'])
        self.assertEqual(calls[0]['rvstart'],'2026-12-08T10:00:00Z')
        self.assertIsNone(revision(get,'海洋観測',OBS-7200))
    def test_secondary_mention_cannot_identify_an_unrelated_event(self):
        lead=Lead(12,'振り子',9,'2026-11-10T00:00:00Z',('振り子とは、おもりをつるした装置を指す。','後にオーケストラの作品名にも用いられた。'))
        ctx=Context('',tuple((str(i),'オーケストラの新曲振り子') for i in range(10)),frozenset())
        self.assertFalse(corroborated(lead,'振り子',ctx,None,'振り子'))
    def test_reviewed_scope_and_estimated_duration(self):
        ed=Edition('ja','観測報告','','海洋観測報告','2026/11/28','観測所',SOURCE,'発表',SOURCE,())
        a=Article(ed,('海洋観測報告',),'海洋観測',(),OBS+7200,origin='publisher_event',discovery='x_jp',x_poll=1,
                  x_observed=OBS,x_ranks=(1,),event_terms=('海洋観測',),source_dates=((SOURCE,ed.date),),
                  source_sections=(('測定結果','2026年12月8日に観測結果を公表する予定です。',SOURCE,'観測所'),))
        a=with_lead(a,Lead(3,'海洋観測',8,'2026-11-28T09:00:00Z',(FACT,)))
        cs=feature_sources(a,Library(None,lambda:OBS))
        speech='水温を比べるときは観測点をそろえます。日本語版Wikipediaの概要には、各地で得られた水温の変化を月ごとに比べられるとあります。'
        draft=dict(heading='観測の背景',sources=[1],today=False,speech=speech)
        verdict=dict(index=0,evidence=[dict(id=1,excerpt='観測点ごとの海水温')])
        ask=Mock(side_effect=[[draft],[verdict]])
        approved,=chapters(a,cs,ask)
        self.assertEqual(approved[0].source_urls,(WIKI,))
        self.assertEqual(ask.call_args_list[0].args[2]['sources'][1]['role'],'背景')
        self.assertEqual(ask.call_args_list[0].args[2]['sources'][0]['role'],'当日を確認できる一次資料')
        self.assertGreaterEqual(estimated_seconds(['あ'*1719],'ja'),300)
        self.assertLess(estimated_seconds(['あ'*1718],'ja'),300)
        with self.assertRaises(EditionHeld):list(chapters(a,cs,Mock(return_value=[dict(draft,today=True)])))
        with self.assertRaises(EditionHeld):
            list(chapters(a,cs,Mock(side_effect=[[draft],[dict(index=0,evidence=[dict(id=0,excerpt='観測点ごとの海水温')])],[]])))
        with self.assertRaises(EditionHeld):
            unsupported = dict(draft, speech='12月8日に新しい観測結果を発表しました。地域ごとの詳しい水温の違いも説明しています。')
            list(chapters(a,cs,Mock(return_value=[unsupported])))
        self.assertFalse(on_date('2025年12月8日に開催した','2026/12/01',OBS))

    def test_primary_with_dated_attribution_and_a_pinned_definition(self):
        ed = Edition('ja','観測所','','観測の予定','2026/12/01','海洋観測所',SOURCE,'発表',SOURCE,())
        a = Article(ed,('観測の予定',),'海洋観測',(),OBS+7200, origin='publisher_event', discovery='x_jp',
                    x_poll=1, x_observed=OBS, event_terms=('海洋観測',), source_dates=((SOURCE,ed.date),),
                    source_sections=(('測定日','12月8日に海水温の観測を予定しています。',SOURCE,'海洋観測所'),))
        summary = '海洋観測とは、海洋で水温や水質を測定してその変化を記録することです。'
        a = with_lead(a, Lead(3,'海洋観測',8,'2026-11-28T09:00:00Z',(summary,)))
        checks = feature_sources(a,Library(None,lambda:OBS))
        draft = dict(heading='今回の測定',sources=[0],today=True,
                     speech='海洋観測所は、本日12月8日に海水温を測定する予定を発表しています。')
        verdict = dict(index=0,evidence=[dict(id=0,excerpt='海水温の観測を予定')])
        result = list(chapters(a,checks,Mock(side_effect=[[draft],[verdict],[]])))
        self.assertEqual([chapter[0].source_urls for chapter in result],[(SOURCE,),(WIKI,)])
        self.assertIn('12月1日付の発表',result[0][0].text)
        self.assertIn(summary.rstrip('。'),result[1][0].text)

    def test_background_cache_rechecks_revision_day_and_complete_duration(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from ravora.article_reading import Line
        from ravora.japanese_manuscript import reviewed_background
        ed = Edition('ja','天文台','','天文台','2026/11/28','百科事典',WIKI,'背景',WIKI,())
        a = Article(ed,('天文台',),'天文台',(),OBS+7200,origin='wiki_background',discovery='x_jp',
                    x_observed=OBS,event_terms=('天文台',),wiki_url=WIKI,source_sections=(('背景・天文台',FACT,WIKI,'百科事典'),))
        def run(article, write, cache):
            checks=feature_sources(article,Library(None,lambda:article.x_observed))
            return list(reviewed_background(article,checks,write,cache))
        chapter=(Line('discussion',0,'観測した地点ごとに条件を比較します。'*130,WIKI,'測定条件','観測','0'*64,a.expires,source_urls=(WIKI,)),)
        next_day=replace(a,x_observed=OBS+86400,expires=a.expires+86400)
        with TemporaryDirectory() as temp:
            path=Path(temp)/'articles.db'
            self.assertTrue(run(a,lambda:[chapter],path))
            miss=Mock(return_value=[])
            self.assertEqual(run(a,miss,path),[])
            self.assertTrue(run(next_day,Mock(side_effect=AssertionError('re-generated')),path))
            other=replace(next_day,source_sections=(('背景・天文台',FACT+'測定方法が変わりました。',WIKI,'百科事典'),))
            self.assertEqual(run(other,miss,path),[])
            self.assertEqual(run(replace(next_day,origin='publisher_event'),miss,path),[])

    def test_quoted_title_requires_distinct_wording(self):
        from ravora.japanese_event import summarize
        entries=[dict(userId=str(i),displayTextBody='合唱会で「青い湖」を聴いた',urls=[]) for i in range(3)]
        self.assertEqual(summarize('合唱会',entries).titles,())
        for row,prefix in zip(entries,['初めて','久しぶりに','友達と']):
            row['displayTextBody']=prefix+row['displayTextBody']
        self.assertEqual(summarize('合唱会',entries).titles,('青い湖',))

    def test_enumeration_with_contradictory_cardinality_is_removed(self):
        from ravora.japanese_manuscript import broadcast_copy
        from ravora.article_reading import Line
        from types import SimpleNamespace
        a=SimpleNamespace(source_sections=(),wiki_url=WIKI)
        text='選んだ装備によって役割が変わります。火・水・風・土・光・闇の4属性が用意されています。'
        result=broadcast_copy(a,(Line('discussion',0,text,source_urls=(WIKI,)),))
        self.assertEqual(result[0].text,'選んだ装備によって役割が変わります。')
