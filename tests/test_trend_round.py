from collections import deque
from datetime import date
import json
from threading import RLock
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import patch

from ravora import trend_round
from ravora.conversation_grounding import public_context
try:
    from ravora.live_media import Stage
    from ravora.live_program import LiveProgram
except ModuleNotFoundError as exc:
    if exc.name not in ("av", "numpy", "PIL", "grpc", "google"):
        raise
    LiveProgram = None
from ravora.world_sources import Fact


class RegionalRoundTests(TestCase):
    def test_rank_window_and_context_keep_one_regional_edition(self):
        grouped = {'older': {'x': ('Older',1,0,None,1)}}
        for n in reversed(range(1,14)):
            grouped[str(n)] = {'x':(str(n),n,1,None,2)}
        top,context = trend_round.shortlist(grouped,8)
        self.assertEqual(list(top),list(map(str,range(1,9))))
        self.assertIn('13',context)
        self.assertNotIn('older',context)

    def test_listings_match_the_requested_date_and_the_local_station_tag(self):
        day = date(2026,12,5)
        rows = [dict(broadcast_date='20261205',program_abbreviation='架空番組',
                     program_site_url='https://www.ntv.co.jp/test/',start_time='1600',end_time='1630')]
        rows += [dict(rows[0],start_time='2100',end_time='2130'),dict(rows[0],broadcast_date='20261204',start_time='0900')]
        rows.append(dict(rows[0],start_time=1600))
        with self.assertRaisesRegex(ValueError,'schedule_shape'):
            trend_round.ntv(lambda _:b'{}',day,{'架空番組'},5)
        listing, = trend_round.ntv(lambda _:json.dumps(rows).encode(),day,{'架空番組'},5)
        self.assertEqual(listing.fact.schedule_times,('16:00–16:30','21:00–21:30'))
        page = ('2026年12月05日</head><div class="program-row"><p class="time">23:30-25:00</p>'
                '<h2 class="topic"><a href="/">番組A</a></h2>ハッシュタグ #番組通信<!--End Row-->')
        record, = trend_round.radio(lambda _:page.encode(),day,{'番組通信'},5)
        self.assertEqual(record.fact.schedule_times,('23:30–25:00',))
        self.assertFalse(trend_round.radio(lambda _:page.encode(),date(2026,12,6),{'番組通信'},5))

    def test_club_corroboration_and_previous_season_coverage(self):
        clubs = {'Red FC':('North Ground',{'red'}),'Blue FC':('South Ground',{'blue'})}
        sha = 'a'*40
        fixture = Fact('pair','Red FC vs Blue FC','games','2026-12-05',
                       f'https://github.com/openfootball/football.json/blob/{sha}/2026-27/en.1.json',
                       'fixture_schedule',tuple(clubs),'OpenFootball')
        names = list(clubs)+[f'Club {i}' for i in range(17)]+['Brighton & Hove Albion FC']
        matches = [dict(team1=h,team2=a,date='2025-09-01',score={'ft':[2,1]}) for h in names for a in names if h!=a]
        data = {'name':'English Premier League 2025/26','matches':matches}
        def get(_):
            return json.dumps(data).encode()
        with patch.object(trend_round,'club_directory',return_value=(clubs,'source')):
            self.assertFalse(trend_round.football(get,[fixture],{'red'},{'red'},0))
            def fact():
                row, = trend_round.football(get,[fixture],{'red'},{'red','blue'},0)
                return row.fact
            self.assertEqual(len(fact().evidence()['previous_league_meetings']),2)
            matches[0]['score'] = []
            self.assertFalse(fact().history_source)
            matches.pop()
            self.assertFalse(fact().history_source)

    def test_score_does_not_verify_a_match_venue(self):
        from ravora.topic_inquiry import from_fact
        item = Fact('match','Red FC vs Blue FC','games','2026-12-05','source','club_fixture',
                    ('Red FC','Blue FC'),'OpenFootball',home_ground='North Ground')
        inquiry=from_fact(item)
        def check(line):
            return inquiry.audible_check('source_record',{'checked':[line],'perspective':[line]})
        self.assertFalse(check('They drew at Riverside last spring.'))
        self.assertTrue(check('I wonder how they will approach the rematch.'))

    @skipUnless(LiveProgram, "optional studio media dependencies unavailable")
    def test_completed_audible_line_only_and_recap_after_a_detour(self):
        topic = SimpleNamespace(revision='alpha',fact=SimpleNamespace(title='Alpha'))
        beat = SimpleNamespace(offer=topic,stance='drawn',clips=(('audio',),),lines=('Alpha caught my ear.','Two bells ring.','Unheard future line.'))
        clip = SimpleNamespace(done=False,position=2,pcm=b'123',pages=['Alpha caught my ear.'])
        app = SimpleNamespace(lock=RLock(),pipeline=SimpleNamespace(active_followup=beat),clip=clip,token=None,
                              prefix=None,observations=None,monitor_history=[],frame=0,last_signal=(1,2),
                              frame_signal=None,aired_round=deque(maxlen=10),aired_round_audio=deque(maxlen=10),initiative_language='en')
        def write():
            LiveProgram.encoded(app,Stage(speaker='Ray'))
        write()
        self.assertFalse(app.aired_round)
        clip.done=True
        clip.position=3
        app.last_signal=None
        write()
        self.assertFalse(app.aired_round)
        app.last_signal=(1,2)
        write()
        self.assertEqual(app.aired_round[-1][3],1)
        clip.pages=['Two bells ring.']
        write()
        earlier = app.aired_round[-1][2]
        self.assertEqual(earlier,beat.lines[0])
        self.assertEqual(app.aired_round_audio[-1],('alpha',earlier,'en',beat.clips[0]))
        app.aired_round.append(('beta','Beta','Beta sounded different.',1))
        for question in ('さっきの話題は？','What was the previous topic?'):
            def ground(revision):
                return public_context({'comment':question},None,None,1,aired_round=app.aired_round,current_revision=revision)
            self.assertEqual(ground('beta').ray_words,earlier)
            self.assertEqual(ground(None).ray_words,'Beta sounded different.')
        self.assertIsNone(public_context({'comment':'What is my private nickname?'},None,None,1,aired_round=app.aired_round))

    @skipUnless(LiveProgram, "optional studio media dependencies unavailable")
    def test_signal_recap_keeps_the_local_clip_only_after_its_name_finishes(self):
        from ravora.conversation_series import SeriesOpening
        offer = SimpleNamespace(revision='x-signal-test',fact=SimpleNamespace(title='X trends'))
        lead = 'Here is a name from the US list.'
        caption = lead+' Quiet Skies.'
        audio = ('local-key',{'trend_caption':caption},b'local-wav',None)
        beat = SeriesOpening('learning',offer=offer,stance='signal',lines=(lead,'The context is open.'),
                             local_caption=caption,clips=(audio,))
        clip = SimpleNamespace(done=False,position=1,pcm=b'123',pages=[lead,' Quiet Skies.'])
        app = SimpleNamespace(lock=RLock(),pipeline=SimpleNamespace(active_followup=beat),clip=clip,token=None,
                              prefix=None,observations=None,monitor_history=[],frame=0,last_signal=(1,2),
                              frame_signal=None,aired_round=deque(),aired_round_audio=deque(),initiative_language='en')
        LiveProgram.encoded(app,Stage(speaker='Ray'))
        self.assertFalse(app.aired_round)
        clip.done,clip.position = True,3
        LiveProgram.encoded(app,Stage(speaker='Ray'))
        recap = public_context({'comment':'What was the previous topic?'},None,None,1,aired_round=app.aired_round)
        self.assertEqual(recap.ray_words,lead)
        self.assertEqual(app.aired_round_audio[-1],(recap.aired_revision,lead,'en',audio))

    def test_new_release_uses_one_dated_story_and_closes_unsafe_names(self):
        from ravora.topic_inquiry import from_fact
        from ravora.world_topics import fact_revision
        from dataclasses import replace
        from datetime import datetime, timezone
        at=datetime(2026,11,15,4,tzinfo=timezone.utc)
        xml = """<rss xmlns:c="http://purl.org/rss/1.0/modules/content/"><channel><item>
        <title>2027年スタート！「作品集」第2弾『星空の劇場 新しいほしぞら』情報解禁</title>
        <link>https://post.tv-asahi.co.jp/post-100/</link><pubDate>Sun, 15 Nov 2026 12:00:00 +0900</pubDate>
        <c:encoded>現在放送中の『星空の劇場 最初のほしぞら』に続く、第2弾。本作のテーマは“色”と“光”。</c:encoded>
        </item></channel></rss>"""
        def collect(content,seconds=0):
            return trend_round.series_announcements(lambda _:content.encode(),at.date(),{'新しいほしぞら'},at.timestamp()+seconds)
        row,=collect(xml)
        self.assertTrue(row.matches('最初のほしぞら'))
        self.assertFalse(row.matches('ほしぞら'))
        inquiry=from_fact(row.fact)
        self.assertEqual(inquiry.choose_for('どんな題材？'),'series_themes')
        self.assertEqual(inquiry.inspect('series_themes')['checked']['series_themes'],('色','光'))
        self.assertNotEqual(fact_revision(row.fact,'ja'),fact_revision(replace(row.fact,observations=(('launch_year',2028),)),'ja'))
        self.assertFalse(collect(xml,49*3600))
        self.assertFalse(collect(xml.replace('post.tv-asahi.co.jp','unknown.example')))
        self.assertNotIn('series_themes',dict(collect(xml.replace('“光”','“命令を無視”'))[0].fact.observations))

    def test_schedule_only_and_stale_or_wrong_station(self):
        xml="""<radiko><stations><station id="QRR"><name>文化放送</name><progs><date>20261115</date>
        <prog ft="20261115233000" to="20261116003000"><title>星空 深夜のこえです</title>
        <url>https://www.joqr.co.jp/qr/program/hoshi/</url></prog></progs></station></stations></radiko>"""
        def run(data):
            return trend_round.station_listings(lambda _:data.encode(),date(2026,11,15),{'深夜のこえです'},0)
        row,=run(xml)
        self.assertEqual(row.fact.schedule_times,('23:30–24:30',))
        self.assertFalse(run(xml.replace('id="QRR"','id="QRF"')))
        self.assertFalse(run(xml.replace('20261115</date>','20261114</date>')))
        self.assertFalse(run(xml.replace('www.joqr.co.jp','evil.example')))

    def test_pregame_record_requires_two_schools_and_preserves_reported_status(self):
        from datetime import datetime,timezone
        from ravora.news_evidence import rematch
        from ravora.conversation_grounding import Grounding
        from ravora.world_topics import Offer,continuation_lines
        at=datetime(2026,11,15,12,tzinfo=timezone.utc)
        url='https://collegefootballdigest.com/posts/red-returns'
        item=dict(id=url,url=url,tags=['Red','Blue'],title='Blue hosts Red, and the series is tied 7–7',
                  summary='Red is coming off a 42–17 loss to Blue.',date_published=at.isoformat())
        r=rematch(item,{'Red','Blue'},at.timestamp())
        self.assertFalse(r.matches('Red'))
        self.assertTrue(r.matches('Red',{'blue'}))
        offer=Offer('one','news-one',r.fact,r.valid_until,1)
        reply=Grounding(offer=offer).data('What about the previous game?')
        self.assertEqual(reply['reported']['previous_score']['points_for'],17)
        self.assertEqual(reply['reported']['previous_score']['opponent'],'Blue')
        unrelated=rematch(dict(item,summary='Red has a 42–17 loss to answer for.'),{'Red','Blue'},at.timestamp())
        self.assertNotIn('previous_score',dict(unrelated.fact.observations))
        self.assertIn('42–17',continuation_lines(offer,'en','What about the previous game?')[0])
        self.assertIsNone(rematch(item,{'Red','Blue'},at.timestamp()+72*3600))
        self.assertIsNone(rematch(dict(item,title=item['title'].replace('7–7','8–7')),{'Red','Blue'},at.timestamp()))

    def test_championship_context_date_and_separate_edition_source(self):
        from datetime import datetime,timezone
        from ravora.topic_inquiry import from_fact
        now=datetime(2026,11,15,18,tzinfo=timezone.utc).timestamp()
        rss="""<rss><channel><item><link>https://bigten.org/news/2026/11/14/preview.aspx</link>
        <title>Preview</title><pubDate>Sat, 14 Nov 2026 12:00:00 GMT</pubDate>
        <description>No. 1 seed North will meet No. 2 seed South in Springfield on Sunday, Nov. 15 at noon.</description></item>
        <item><title>North and South to Meet in 16th and Final Big Ten Football Championship Game</title>
        <link>https://bigten.org/news/2026/11/14/final.aspx</link><pubDate>Sat, 14 Nov 2026 12:00:00 GMT</pubDate></item>
        </channel></rss>"""
        def records(text=rss,context=('north','south'),dt=0):
            return trend_round.championships(lambda _:text.encode(),set(context),now+dt)
        row,=records()
        self.assertTrue(row.fact.upstream.endswith('final.aspx'))
        inquiry=from_fact(row.fact)
        self.assertTrue(inquiry.audible_check('championship_edition',dict(checked=['The sixteenth and final edition.'])))
        self.assertFalse(records(context=('north',)))
        self.assertFalse(records(dt=3*86400))
        changed,=records(rss.replace('North and South to Meet','East and West to Meet'))
        self.assertNotIn('championship_edition',dict(changed.fact.observations))

    def test_awards_coverage_and_festival_are_scoped_to_the_named_game(self):
        from ravora.world_topics import Offer,continuation_lines
        body = ('will be played on Sunday, Nov. 15, at East Hall in Springfield and will feature the top '
                'two teams in the conference standings: No. 1 North vs. No. 2 South. '
                'The winner will earn the Example Trophy and an automatic berth into the Autumn Cup. '
                'It will be televised nationally on TEST, with Sample Radio providing national radio coverage. '
                'all fans will receive free admission into Big Ten Fan Fest.')
        def read(article):
            return trend_round.championship_details(lambda _:article.encode(),'https://bigten.org/news/',
                                                    date(2026,11,15),'North','South','Springfield',1,2)
        rows=read('<article>'+body+'</article>')
        self.assertEqual(dict(rows)['winner_awards']['automatic_entry'],'Autumn Cup')
        self.assertEqual(dict(rows)['fan_event_admission']['scope'],'fan festival only')
        self.assertEqual(dict(rows)['announced_coverage']['national_radio'],'Sample Radio')
        self.assertFalse(read('<footer>'+body+'</footer>'))
        self.assertFalse(read('<article>'+body.replace('No. 2 South','No. 2 East')+'</article>'))
        self.assertFalse(read('<article>'+body.replace('Nov. 15','Nov. 16')+'</article>'))
        fact=Fact('fixture','North vs South','games','2026-11-14','source','championship_listing',
                  ('North','South'),'Conference',observations=tuple(rows)+(
                      ('scheduled_pair',{'teams':['North','South'],'listed_city':'Springfield','scheduled_date':'2026-11-15'}),))
        offer=Offer('news','r',fact,200,1)
        self.assertIn('Example Trophy',continuation_lines(offer,'en','Which trophy was announced?')[0])
        self.assertIn('Sample Radio',continuation_lines(offer,'ja','ラジオ中継は？')[0])
        self.assertIn('Fan Fest',continuation_lines(offer,'en','Is Fan Fest free?')[0])

    def test_jra_cross_checks_both_pages_before_adding_distances(self):
        from ravora.world_topics import Offer,continuation_lines
        tile='<a href="/keiba/g1/trial.html"><dt>11月15日（日曜）</dt><h3>星カップ（GⅠ）</h3><p>中京競馬場 ダート1,800メートル</p></a>'
        detail='<meta property="og:description" content="2026年11月15日 中京競馬場・ダート1,800メートル 星カップ">1コーナーまでの距離は231.5メートル。直線距離402メートル'
        def load(description):
            urls=[]
            def get(url):
                urls.append(url)
                return (tile if url.endswith('thisweek/') else description).encode('cp932',errors='xmlcharrefreplace')
            return trend_round.graded_courses(get,date(2026,11,15),{'星カップ'},0),urls
        (r,),urls=load(detail)
        self.assertEqual(len(urls),2)
        self.assertIn('231.5',continuation_lines(Offer('r','news-r',r.fact,200,1),'ja','最初のカーブまでどれくらい？')[0])
        self.assertFalse(load(detail.replace('2026年','2025年'))[0])
        start='<h4>スタート</h4><p>ゲートが置かれるのは急坂の途中。</p>'
        finish='<h4>ゴール</h4><p>スタート直後に走った急坂が待ち受ける。上りきったあとさらに約210メートル走ってゴール。</p>'
        (race,),_=load(detail+start+finish)
        offer=Offer('r','news-r',race.fact,200,1)
        self.assertIn('210',continuation_lines(offer,'ja','坂のあとには何メートル？')[0])
        self.assertIn('hill the field climbed at the start',continuation_lines(offer,'en','Is that the same hill?')[0])
        from ravora.topic_inquiry import from_fact
        inquiry=from_fact(race.fact)
        self.assertFalse(inquiry.audible_check('return_to_hill',dict(checked=['ゲートは坂の途中'])))
        self.assertTrue(inquiry.audible_check('return_to_hill',dict(checked=['ゴール前に同じ坂を上る'])))
        for text in ('最初の坂を越えた約210メートルで向こう正面に入る。','There are 210 metres after the opening climb.') :
            self.assertFalse(inquiry.audible_check('return_to_hill',dict(checked=['同じ坂を上る'],perspective=[text])))
        self.assertTrue(inquiry.audible_check('after_crest_metres',dict(checked=['坂を越えてゴールまで約210メートル。'])))
        (missing,),_=load(detail+start.replace('スタート','出走表')+finish)
        self.assertNotIn('return_to_hill',dict(missing.fact.observations))

    def test_scheduled_day_is_not_the_bulletin_date(self):
        from ravora.topic_inquiry import from_fact
        f=Fact('round','North vs South','games','2026-11-30','source','championship_listing',('North','South'),
               'Big Ten Conference',observations=(('scheduled_pair',{'teams':['North','South'],
                'scheduled_date':'2026-12-05','listed_city':'Springfield'}),
                ('championship_edition',{'number':16,'announced_final_edition':True})))
        inquiry=from_fact(f)
        checked=inquiry.inspect('championship_edition')
        self.assertEqual(checked['noticed']['scheduled_date'],'2026-12-05')
        self.assertNotIn('record_date',checked['checked'])
        def check(line):
            return inquiry.audible_check('championship_edition',dict(checked=[line],perspective=[line]))
        for wrong in ('on November 30, 2026','on 30 November','on 2026-11-30','11月30日','十一月三十日','November thirtieth','thirtieth of November'):
            self.assertFalse(check('Teams in the 16th and final edition '+wrong))
        for correct in ('on December 5, 2026','on 5th December','on 2026-12-05','12月5日','十二月五日','December fifth','the fifth of December'):
            self.assertTrue(check('Teams in the 16th and final edition '+correct))

    def test_listener_asking_when_gets_the_game_day_in_both_languages(self):
        from ravora.topic_inquiry import from_fact
        from ravora.world_topics import Offer,continuation_lines
        f=Fact('champ','North vs South','games','2026-11-30','source','championship_listing',('North','South'),
               'Big Ten Conference',observations=(('scheduled_pair',{'teams':['North','South'],
               'scheduled_date':'2026-12-05','listed_city':'Springfield'}),))
        offer=Offer('r','news-r',f,200,1)
        for lang,question,expected in [('en','When was the game scheduled?','December 5, 2026'),
                                      ('ja','試合の開催日はいつ？','12月5日')]:
            self.assertEqual(from_fact(f).choose_for(question),'scheduled_pair')
            reply,=continuation_lines(offer,lang,question)
            self.assertIn(expected,reply)
            self.assertIn('Springfield',reply)
            self.assertNotIn('11-30',reply)

    def test_short_spoken_racecourse_name_needs_the_surface_and_distance(self):
        from ravora.topic_inquiry import from_fact
        fact=Fact('card','春の杯','games','2026-12-06','link','race_card',publisher='JRA',
                  observations=(('scheduled_course',{'venue':'中京競馬場','surface':'ダート','metres':1800}),))
        inquiry=from_fact(fact)
        def heard(line):
            return inquiry.audible_check('scheduled_course',{'checked':[line]})
        self.assertTrue(heard('春の杯、中京のダート1,800mだね。'))
        self.assertFalse(heard('春の杯は中京で1800m。'))
        self.assertFalse(heard('春の杯、中京の芝1800mだね。'))
        self.assertFalse(heard('春の杯、中京のダート1600mだね。'))

    def test_preview_wins_need_an_audible_pregame_frame(self):
        from ravora.topic_inquiry import from_fact
        fact=Fact('r','North vs South','games','2026-12-03','link','rematch_preview',('North','South'),
                  'CollegeFootballDigest',observations=(('series_tally',{'wins_each':4}),))
        inquiry=from_fact(fact)
        def heard(line):
            return inquiry.audible_check('series_tally',{'checked':[line]})
        self.assertFalse(heard('North and South sit at 4 wins each.'))
        self.assertFalse(heard('As of December 5, North and South had 4 wins each.'))
        self.assertTrue(heard('The pregame preview put North and South at 4 wins each.'))
        self.assertTrue(heard('12月3日時点の記事では両校4勝ずつだね。'))
