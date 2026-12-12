import json
import socket
import unittest
from datetime import datetime
from unittest.mock import patch

from ravora import japanese_primary as jp


class PrimarySearchTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2027,1,12,19,tzinfo=jp.JST).timestamp()
        self.term = 'エルニーニョ現象'
        self.index = 'https://ocean.example.go.jp/climate/'
        self.url = self.index+'monthly/42.html'
        self.entries = [dict(userId=str(i),createdAt=int(self.now)-10,
                             displayTextBody='エルニーニョ現象の観測月報が公表された', urls=[dict(expandedUrl=self.url)])
                        for i in range(2)]
        self.docs = {
            self.index:'<title>海洋観測庁 | 気候</title><main><a href="monthly/42.html">監視速報 最新号</a></main>',
            self.url:'''<title>海洋観測庁 | 観測結果</title><main><h1>エルニーニョ現象の観測月報</h1>
                        <div class="publisherInf">海洋観測庁 令和9年1月10日</div>
                        <p>赤道付近の複数の観測点から月ごとの水温を集めました。</p>
                        <p>観測期間ごとの基準値と各地点の平均値を比較しました。</p></main>'''
        }

    def get(self,url):
        if 'realtime/search?' in url:
            timeline = dict(entry=self.entries)
            data = dict(props=dict(pageProps=dict(pageData=dict(timeline=timeline))))
            return ('<script id="__NEXT_DATA__">'+json.dumps(data)+'</script>').encode()
        if url.startswith(jp.SEARCH):
            return ('<div id=web><ol><li><a href="'+self.index+'">観測月報</a></li></ol></div>').encode()
        if url in self.docs:
            return self.docs[url].encode()
        raise OSError('offline')

    def test_unlisted_agency_next_month_and_latest_bulletin(self):
        # Search result points to the index, neither of the posts supplies the bulletin URL.
        for entry in self.entries:
            entry['urls']=[]
        result = jp.resolve(self.term,self.now,self.get)
        self.assertEqual(result.reason, 'matched')
        self.assertEqual((result.story.edition.url,result.story.edition.publisher,result.story.edition.date),
                         (self.url,'海洋観測庁','2027/01/10'))
        self.assertEqual(len(result.story.source_sections),2)

    def test_same_person_future_copy_and_future_revision(self):
        self.entries[1]['createdAt']+=120
        self.assertIsNone(jp.resolve(self.term,self.now,self.get).story)
        self.entries[1]=dict(self.entries[0])
        self.assertIsNone(jp.resolve(self.term,self.now,self.get).story)
        self.entries[1]['userId']='2'
        self.docs[self.url]+='<meta property="article:modified_time" content="2027-01-13T12:00:00+09:00">'
        self.assertIsNone(jp.resolve(self.term,self.now,self.get).story)

    def test_same_word_on_a_different_occasion(self):
        for e in self.entries:
            e['urls']=[]
            e['hashtags']=[{'text':'海洋観測衛星の打ち上げ'}]
        self.entries.append(dict(self.entries[0],userId='4'))
        self.assertIsNone(jp.resolve(self.term,self.now,self.get).story)

    def test_secondary_site_and_ambiguous_sources(self):
        url='https://reporter.example.jp/news/weekly.html'
        self.docs[url]=self.docs[self.url]
        self.assertIsNone(jp.record(url,self.get,self.term,self.entries,self.now))
        other = self.index+'monthly/43.html'
        self.docs[other]=self.docs[self.url].replace('観測月報</h1>','観測月報・号外</h1>')
        for e in self.entries:
            e['urls'].append(dict(expandedUrl=other))
        self.assertEqual(jp.resolve(self.term,self.now,self.get).reason,'ambiguous_records')

    def test_private_destinations_and_sensitive_context(self):
        for url in ('https://127.0.0.1/', 'https://person@example.com/a', 'http://example.com/a'):
            self.assertFalse(jp.clean_url(url))
        with patch.object(socket,'getaddrinfo', return_value=[(2,1,6,'',('127.0.0.2',443))]):
            with self.assertRaisesRegex(ValueError,'source_address'):
                jp.fetch_public(self.index)
        for e in self.entries:
            e['displayTextBody']+=' 訃報'
        self.assertEqual(jp.resolve(self.term,self.now,self.get).reason,'sensitive_event')

    def test_binds_to_current_x_poll(self):
        from types import SimpleNamespace
        from ravora.world_topics import WorldTopics
        from ravora.world_sources import key
        index = jp.PrimaryIndex()
        row = (self.term,7,self.now,None,11)
        story, = index.find([row],self.get,lambda:True)
        worker = SimpleNamespace(opts=SimpleNamespace(x_region='JP',google_region='JP'))
        grouped = {key(self.term):{'google':row,'x':row}}
        bound, = WorldTopics.japanese_articles(worker,[story],grouped,{},(),self.now)
        self.assertEqual((bound.x_poll,bound.x_ranks,bound.discovery),(11,(7,),'x_jp'))
        grouped[key(self.term)]['x']=(*row[:-1],12)
        self.assertEqual(WorldTopics.japanese_articles(worker,[bound],grouped,{},(),self.now),())
        self.assertEqual(index.find([],self.get,lambda:True),())

    def test_group_keeps_aliases_for_one_event_and_holds_conflicting_documents(self):
        from dataclasses import replace
        from ravora.japanese_event import Context, group
        first, second = self.term,'海洋観測月報'
        rows=[(first,1,self.now,None,12),(second,2,self.now,None,12)]
        event=jp.record(self.url,self.get,first,self.entries,self.now)
        ctx=Context(jp.normalize(second),(('1',first+second),('2',second+first)),frozenset())
        context={first:ctx,second:ctx}
        aliases,groups=group(rows,{},context,[event])
        self.assertEqual((aliases[0].event_terms,groups),((first,second),((first,second),)))
        other=replace(event,trend=second,edition=replace(event.edition,url=self.index+'independent',title='異なる公表資料'))
        self.assertFalse(group(rows,{},context,[event,other])[0])
        linked=replace(event,links=(other.edition.url,))
        merged,_=group(rows,{},context,[linked,other])
        reverse,_=group(rows[::-1],{},context,[other,linked])
        self.assertEqual(merged,reverse)
        self.assertEqual(len(merged),1)
        self.assertEqual(set(dict(merged[0].source_dates)),{self.url,other.edition.url})

    def test_supplement_needs_dated_document_and_preserves_its_version(self):
        from ravora.japanese_event import supplement
        event=jp.record(self.url,self.get,self.term,self.entries,self.now)
        child=self.index+'guide/monthly-method'
        template=('<title>観測方法の解説資料</title><meta property="article:modified_time" content="{}">'
                  '<main><h2>対象地点</h2><p>各観測地点の水温は同じ基準期間の平均からの差として記録されます。</p></main>')
        get=lambda stamp: lambda url:template.format(stamp).encode()
        url,version,facts=supplement(event,child,get('2026-12-01T12:00:00+09:00'),self.now)
        self.assertEqual((url,version,facts[0][2]),(child,'2026/12/01',child))
        self.assertIsNone(supplement(event,child,get('2027-02-01T12:00:00+09:00'),self.now))

    def test_issuer_quote_needs_two_witnesses_and_a_dated_account_link(self):
        url='https://prtimes.jp/main/html/rd/p/000000123.000456789.html'
        status='2129878585771196885'
        q=dict(screenName='SampleIssuer',id=status,url='https://x.com/SampleIssuer/status/'+status,createdAt=int(self.now)-60,
               displayTextBody='海の観測会で計測した水温を公開いたします。三つの地点で前年よりも温かい海水が観測されました。')
        rows=[dict(e,quotedTweet=q) for e in self.entries]
        html=('<meta name="description" content="海洋研究社のプレスリリース（海洋の記録）">'
              '<meta property="article:published_time" content="2026-10-02T12:00:00+09:00">'
              '<div id="press-release-body"><p>公式X：<a href="https://x.com/SampleIssuer">観測チーム</a></p></div>')
        def find(entries, source):
            return jp.quoted_announcement('海の観測会',entries,[url],lambda u:source.encode(),self.now)
        self.assertIsNotNone(find(rows,html))
        self.assertIsNone(find(rows[:1],html))
        self.assertIsNone(find(rows,html.replace('/SampleIssuer','/Unknown')))
        self.assertIsNone(find(rows,html.replace('2026-10-02','2027-10-02')))
        self.assertIsNone(find([dict(rows[0],quotedTweet={'url':None}),rows[1]],html))
