from dataclasses import replace
import json
import unittest
from unittest.mock import Mock, patch

from ravora import english_trend_features as features
from ravora.news_followup import Library, feature_sources


class EnglishTrendTests(unittest.TestCase):
    def setUp(self):
        self.now = 100000
        self.rows = [('First team',1,self.now,None,7),('Other name',2,self.now,None,7),
                     ('Shared name',3,self.now,None,7),('Unrelated',4,self.now,None,7)]
        self.event = features.event('Cup draw','December 7','https://example.org/draw','Cup office',
            [('Draw','The first two teams were paired.')],('First team','Other name','Shared name'),self.now+1000)
        self.other = features.event('Another draw','December 7','https://example.org/other','Another office',
            [('Draw','Four teams entered.')],('Shared name',),self.now+1000)
        self.index = features.Index()

    def test_distinct_event_alias_ambiguous_candidate_and_failed_provider(self):
        with patch.object(features,'awards',return_value=[self.event,self.other]), patch.object(
                features,'draws',side_effect=OSError),patch.object(features,'television',return_value=[]),patch.object(
                features,'sports',return_value=[]),patch.object(features,'transfers',return_value=[]),patch.object(features,'public_notices',return_value=[]):
            articles,decisions,health = self.index.select(self.rows,set(),Mock(),self.now,self.now+500,True)
            self.assertEqual(decisions,{1:'matched',2:'same_event',3:'ambiguous',4:'no_verified_event'})
            self.assertEqual(health['fa_draw']['outcome'],'OSError')
            article, = articles
            self.assertEqual(article.x_ranks,(1,2))
            self.assertEqual(article.citation(0)['x_poll'],7)
            self.assertEqual(article.expires,self.now+500)
            check, = feature_sources(article,Library(Mock(),lambda:self.now))
            self.assertIn('Cup office',check.evidence)
            self.assertNotIn('Other name',check.evidence)
            self.assertFalse(feature_sources(article,Library(Mock(),lambda:article.expires)))
            kept, _, _ = self.index.select(self.rows,{'first team'},Mock(),self.now,self.now+500,False)
            self.assertNotIn(article.edition.url,[a.edition.url for a in kept])
            next_poll=[(*r[:4],8) for r in self.rows]
            self.assertFalse(self.index.select(next_poll,set(),Mock(),self.now,self.now+500,False)[0])

    def test_ten_distinct_eligible_events_with_uncorroborated_higher_ranks(self):
        rows = [('Candidate '+str(i),i,self.now,None,1) for i in range(1,21)]
        matches = [features.event('Event '+str(i),'December 7',f'https://example.org/{i}',
                   'Publisher',[('Result','A current event.')],(row[0],),self.now+3000)
                   for i,row in enumerate(rows[10:],1)]
        with patch.object(features,'awards',return_value=matches),patch.object(features,'draws',return_value=[]),patch.object(
                features,'television',return_value=[]),patch.object(features,'sports',return_value=[]),patch.object(
                features,'public_notices',return_value=[]),patch.object(features,'transfers',return_value=[]):
            articles, decisions,_ = self.index.select(rows,set(),Mock(),self.now,self.now+1000,True)
        self.assertEqual([a.x_ranks for a in articles],[(i,) for i in range(11,21)])
        self.assertEqual(len({a.topic_key for a in articles}),10)
        self.assertEqual([decisions[i] for i in range(1,11)],['no_verified_event']*10)

    def test_register_avoids_bare_person_name_or_enforcement_notice(self):
        data=dict(title='Morgan Taylor administrative decision', publication_date='2026-12-07',
                  agencies=[dict(name='Example Commission')], type='Notice',
                  html_url='https://www.federalregister.gov/documents/2026/12/07/notice',abstract='Notice of a decision.')
        now=features.datetime(2026,12,7,16,tzinfo=features.EASTERN).timestamp()
        loader=lambda url:json.dumps({'results':[data]}).encode()
        self.assertFalse(features.public_notices(loader,now,{'morgan taylor','example commission'}))
        data['type']='Rule'
        self.assertFalse(features.public_notices(loader,now,{'morgan taylor'}))

    def test_cache_outage_has_bounded_lifetime_and_cannot_revive_a_different_poll(self):
        records = [replace(self.event,article=replace(self.event.article,expires=self.now+9000))]
        with patch.object(features,'awards',side_effect=[records,OSError(),[]]),patch.object(features,'draws',return_value=[]),patch.object(
                features,'television',return_value=[]),patch.object(features,'sports',return_value=[]),patch.object(
                features,'public_notices',return_value=[]),patch.object(features,'transfers',return_value=[]):
            select=lambda at,research:self.index.select(self.rows,set(),Mock(),at,self.now+5000,research)
            self.assertEqual(len(select(self.now,True)[0]),1)
            before,_,health=select(self.now+1200,True)
            self.assertEqual((len(before),health['golden_globes']['outcome']),(1,'OSError'))
            self.assertFalse(select(self.now+1380,False)[0])
            self.assertFalse(select(self.now+1380,True)[0])

    def test_spoken_credit_and_table_checks(self):
        from ravora.news_followup import feature_credit
        source=features.event('Example nominations','2026-12-07','https://example.org/list','Golden Globes',
            [('Film','Nominees, not winners: WIND IN THE TREES (Example Studio)')],('Example',),self.now+1000)
        article=replace(source.article,x_poll=7,x_ranks=(8,))
        credit=feature_credit(article)
        self.assertIn('Golden Globes',credit.text)
        self.assertIn('December 7, 2026',credit.text)
        self.assertEqual(credit.kind,'source')
        self.assertFalse(features.supported_copy(article,'Wind in Trees earned a nomination.'))
        self.assertTrue(features.supported_copy(article,'Wind in the Trees earned a nomination.'))
        draw=replace(article,edition=replace(article.edition,publisher='The Football Association'))
        self.assertFalse(features.supported_copy(draw,'The City team will host United.'))
        self.assertTrue(features.supported_copy(draw,'City will face United.'))

    def test_stale_poll_cannot_start_a_feature(self):
        get=Mock(side_effect=AssertionError('no network on expired poll'))
        self.assertFalse(self.index.select(self.rows,set(),get,self.now+4*3600,self.now+5*3600,True)[0])
        get.assert_not_called()


class PublisherFeedTests(unittest.TestCase):
    now = features.datetime(2026,12,7,18,tzinfo=features.EASTERN).timestamp()
    bbc = 'https://www.bbc.co.uk/news/articles/abc123'
    feed = features.NEWS_FEEDS['bbc_us_canada'][0]

    @staticmethod
    def rss(*rows):
        from xml.etree.ElementTree import Element, SubElement, tostring
        channel = SubElement(root := Element('rss'),'channel')
        for title,detail,url in rows:
            item = SubElement(channel,'item')
            for field,value in [('title',title),('description',detail),('link',url),('pubDate','Mon, 07 Dec 2026 13:30:00 GMT')]:
                SubElement(item,field).text=value
        return tostring(root)

    def test_feed_is_discovery_and_only_publisher_body_can_support_a_match(self):
        rss=self.rss(('Northstar opens a campus','A new campus opens this week.',self.bbc+'?at_medium=rss'),
                     ('Northstar opens a campus','','https://example.com/news/articles/abc123'))
        page=f'<link rel="canonical" href="{self.bbc}"><h1>Northstar opens a campus</h1><div data-block="text"><p>The manufacturer Northstar opened its new campus in the city on Monday.</p><aside><p>Related headlines are not part of the story.</p></aside></div>'
        inputs={self.feed:rss,self.bbc:page.encode()}
        get=Mock(side_effect=inputs.__getitem__)
        found,=features.publisher_news(get,self.now,{'northstar'},self.feed,'BBC News')
        self.assertEqual([a.args[0] for a in get.call_args_list],[self.feed,self.bbc])
        self.assertEqual(len(found.article.source_sections),1)
        self.assertFalse(features.publisher_news(get,self.now+3*features.DAY,{'northstar'},self.feed,'BBC News'))
        inputs[self.bbc]=page.replace(self.bbc,'https://example.org/page').encode()
        self.assertFalse(features.publisher_news(get,self.now,{'northstar'},self.feed,'BBC News'))
        self.assertFalse(features.news_anchors({'jaxon smith'},'Jaxon Smith-Njigba explains the play',''))
        inputs[self.feed]=b'<!DOCTYPE rss [<!ENTITY A "test">]><rss/>'
        with self.assertRaises(ValueError):
            features.publisher_news(get,self.now,{'northstar'},self.feed,'BBC News')

    def test_offsite_spotlight_confirms_the_same_announcement_before_speech(self):
        from urllib.error import HTTPError
        url='https://news.xbox.com/en-us/2026/12/07/event/'
        feed=features.NEWS_FEEDS['xbox_wire'][0]
        title='Blizzard Announces ExampleCon 2028'
        short='https://news.blizzard.com/article/1234'
        full='https://news.blizzard.com/en-us/article/1234/two-days-in-anaheim'
        index='https://news.xbox.com/en-us/'
        page=lambda u,body:f'<link rel="canonical" href="{u}"><h1>{title}</h1>{body}'.encode()
        html=page(full,'<section class="blog"><p>ExampleCon will return to the Anaheim convention facility in November 2028.</p></section>')
        inputs={feed:self.rss((title,'',url)),url:page(url,''),index:f'<a href="/icon"><img src="/logo"></a><a href="{short}">Spotlight<br>{title}</a>'.encode(),full:html}
        def get(u):
            if u==short:
                raise HTTPError(u,307,'redirect',{'Location':target},None)
            return inputs[u]
        target=full
        story,=features.publisher_news(get,self.now,{'examplecon'},feed,'Xbox Wire')
        self.assertEqual(story.article.edition.references,(full,))
        inputs[full]=html.replace(b'November 2028',b'November 2025')
        self.assertFalse(features.publisher_news(get,self.now,{'examplecon'},feed,'Xbox Wire'))
        for target in ('https://outside.example/article/1234',full.replace('1234','4567')):
            self.assertFalse(features.publisher_news(get,self.now,{'examplecon'},feed,'Xbox Wire'))

    def test_ties_are_preserved_and_week_specific_polls_form_one_event(self):
        def table():
            return dict(type='ap',shortName='AP Poll',id='1',date='2026-12-07T08:00Z',lastUpdated='2026-12-07T17:00Z',
                        season={'type':{'type':2},'year':2027},occurrence={'number':6},
                        ranks=[dict(current=n if n!=17 else 16,previous=n,points=30-n,firstPlaceVotes=0,recordSummary='6-2',
                               team={'location':'School '+str(n),'id':str(n)}) for n in range(1,26)])
        women,men=table(),table()
        get=lambda u:json.dumps({'rankings':[women if '/womens-' in u else men]}).encode()
        event,=features.basketball_polls(get,self.now,{'ap poll'})
        self.assertIn('/week/6/year/2027/seasontype/2/poll/1',event.article.edition.url)
        self.assertIn('School 17: rank 16',str(event.article.source_sections))
        women['date']='2026-12-06T08:00Z'
        self.assertFalse(features.basketball_polls(get,self.now,{'ap poll'}))

    def test_two_reports_of_a_transfer_require_agreement_on_player_team_stage_and_date(self):
        news=features.event('Quarterback transfer plan','2026-12-07','https://example.org/news','ESPN',
             [('Report','Alabama quarterback Austin Mack plans to enter the transfer portal.')],('Austin Mack',),self.now+1000).article
        portal=features.event('Reported transfer','2026-12-07','https://example.org/transfer','On3',
             [('Plan','On3 reports that Austin Mack, a QB for Alabama, plans to enter the NCAA transfer portal.')],('Austin Mack',),self.now+1000).article
        choices={a.edition.url:a for a in (news,portal)}
        joined=features.transfer_consensus('austin mack',choices)
        self.assertEqual(list(joined),[portal.edition.url])
        self.assertIn(news.edition.url,joined[portal.edition.url].edition.references)
        self.assertIs(choices,features.transfer_consensus('other player',choices))
        choices[news.edition.url]=replace(news,source_sections=(('Report','Austin Mack has signed with another school.',news.edition.url,'ESPN'),))
        self.assertIs(choices,features.transfer_consensus('austin mack',choices))

    def test_capitalized_common_word_or_same_day_personnel_report_is_not_a_game_identity(self):
        body=features.StoryBody(b'<p>Winter is here again.</p>')
        self.assertFalse(features.confirmed_anchor('winter','Winter News',['Winter is here again.'],body))
        def record(url,heading,sections):
            return features.event(heading,'2026-12-07',url,'ESPN',sections,('Name',),self.now+2000).article
        game=record('https://www.espn.com/nfl/game/_/gameId/1','First City at Second Town',
                    [('First City score','First City (away), final score 24.'),
                     ('Second Town score','Second Town (home), final score 17.')])
        story=record('https://www.espn.com/nfl/story/_/id/2/foo','Runner leads win',
                     [('Report','First City defeated Second Town 24-17 on Sunday afternoon.')])
        self.assertIs(features.reported_game(story,[game]),game)
        other=replace(story,source_sections=(('Report','First City changed its coaching staff after a 24-17 result against Second Town.',story.edition.url,'ESPN'),))
        self.assertIs(features.reported_game(other,[game]),other)

    def test_headline_update_or_bbc_domain_change_preserves_completion_identity(self):
        first=features.event('Northstar opens campus','2026-12-07',self.bbc,'BBC News',
                [('Opening','The manufacturer opened a campus this week.')],('Northstar',),self.now+2000).article
        updated=replace(first,edition=replace(first.edition,title='New campus opens',subject='New campus opens',
                                              url=self.bbc.replace('.co.uk/','.com/')))
        self.assertEqual(first.topic_key,updated.topic_key)
