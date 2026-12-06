"""Independent factual indexes and a bounded regional X shortlist for conversation."""
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo
import xml.etree.ElementTree as ET
from html import unescape
import json
import re
from urllib.error import URLError

from ravora.news_evidence import Record, form, valid_name
from ravora.world_sources import Fact, safe_title, SENSITIVE_EVENT

NTV = 'https://www.ntv.co.jp/program/json/program_list.json'


def shortlist(grouped, size):
    observed = {term:signals['x'] for term,signals in grouped.items() if 'x' in signals}
    latest = max((row[-1] for row in observed.values()), default=None)
    rows = sorted(((row[1],term,row) for term,row in observed.items() if row[-1] == latest))
    return {term:{'x':row} for _,term,row in rows[:size]}, {form(term) for _,term,_ in rows}


def listing(title, station, day, times, url, anchors, now, *, schedule_url=''):
    if not safe_title(title) or SENSITIVE_EVENT.search(title):
        return None
    stamp = day.isoformat()
    fact = Fact(station+'/'+title,title,'learning',stamp,url,'broadcast_listing',(station,),station,
                schedule_times=tuple(sorted(set(times))),upstream=schedule_url)
    return Record(fact,tuple(anchors),(),now+1200)


def ntv(get, day, terms, now):
    grouped = {}
    rows = json.loads(get(NTV))
    if not isinstance(rows,list):
        raise ValueError('ntv_schedule_shape')
    for r in rows:
        if not isinstance(r,dict) or r.get('broadcast_date') != day.strftime('%Y%m%d'):
            continue
        title, url = r.get('program_abbreviation'), r.get('program_site_url')
        if not isinstance(title,str) or form(title) not in terms or not re.fullmatch(
                r'https://www\.ntv\.co\.jp/[a-zA-Z0-9_/-]+/', str(url)):
            continue
        start,end = r.get('start_time'),r.get('end_time')
        if all(isinstance(t,str) and re.fullmatch(r'[0-2]\d[0-5]\d',t) for t in (start,end)):
            grouped.setdefault((title,url),[]).append(f'{start[:2]}:{start[2:]}–{end[:2]}:{end[2:]}')
    return [r for (title,url),times in grouped.items()
            if (r:=listing(title,'日本テレビ',day,times,url,(form(title),),now,schedule_url=NTV))]


def radio(get, day, terms, now):
    url = 'https://www.1242.com/timetable/?target_date='+day.strftime('%Y%m%d')
    page = get(url).decode('utf-8')
    if day.strftime('%Y年%m月%d日') not in page.partition('</head>')[0]:
        return []
    records = []
    for block in page.split('class="program-row">')[1:]:
        header = block.partition('class="program-flex"')[0]
        title = re.search(r'<h2 class="topic">\s*<a [^>]*>\s*([^<>]+?)\s*</a>',header)
        time = re.search(r'<p class="time">\s*(\d\d:[0-5]\d)-(\d\d:[0-5]\d)\s*</p>',header)
        if not title or not time:
            continue
        name = unescape(title[1]).strip()
        labels = {form(name)} | {form(t) for t in re.findall(r'ハッシュタグ[ 　]+[#＃]([\wー]+)',block.split('<!--End Row-->')[0])}
        if labels & terms:
            row = listing(name,'ニッポン放送',day,[time[1]+'–'+time[2]],url,labels,now)
            if row:
                records.append(row)
    return records


def club_directory(get):
    repo = 'openfootball/clubs'
    sha = json.loads(get(f'https://api.github.com/repos/{repo}/commits/HEAD'))['sha']
    if not re.fullmatch('[0-9a-f]{40}',sha):
        raise ValueError('club_directory_revision')
    path = 'europe/england/eng.clubs.txt'
    rows = get(f'https://raw.githubusercontent.com/{repo}/{sha}/{path}').decode('utf-8')
    clubs = {}
    current = None
    for line in rows.splitlines():
        if line.startswith(' ') and line.lstrip().startswith('|') and current:
            current[1].update(form(a.strip()) for a in line.strip(' |').split('|') if safe_title(a.strip()))
        elif line and not line.startswith((' ','#')):
            m = re.match(r'^([^,]+),[^@]*@\s*([^,]+),',line)
            current = None
            if m and safe_title(m[1].strip()) and safe_title(m[2].strip()):
                name,ground = m[1].strip(),m[2].strip()
                current = clubs[name] = (ground,{form(name)})
    return clubs, f'https://github.com/{repo}/blob/{sha}/{path}'


def previous_league_season(get, fixture):
    match = re.fullmatch(r'https://github\.com/openfootball/football\.json/blob/([a-f0-9]{40})/(\d{4})-\d{2}/en\.1\.json',fixture.citation)
    if not match:
        return None
    sha, start = match.groups()
    year = int(start)-1
    season = f'{year}/{(year+1)%100:02d}'
    path = season.replace('/','-')+'/en.1.json'
    data = json.loads(get(f'https://raw.githubusercontent.com/openfootball/football.json/{sha}/{path}'))
    if not isinstance(data,dict) or data.get('name') != 'English Premier League '+season:
        return None
    rows = data.get('matches')
    if not isinstance(rows,list) or len(rows)!=380:
        return None
    games = {}
    for r in rows:
        if not isinstance(r,dict):
            return None
        home,away = r.get('team1'),r.get('team2')
        if not all(isinstance(t,str) and safe_title(t.replace(' & ',' and ')) for t in (home,away)) or home==away or (home,away) in games:
            return None
        day = date.fromisoformat(r['date'])
        if not date(year,7,1)<=day<date(year+1,7,1):
            return None
        ft = r['score'].get('ft') if isinstance(r.get('score'),dict) else None
        games[home,away] = ((day.isoformat(),home,away,*ft) if isinstance(ft,list) and len(ft)==2
                            and all(type(v) is int and 0<=v<50 for v in ft) else None)
    clubs = {h for h,a in games} | {a for h,a in games}
    if len(clubs)!=20:
        return None
    return season,games,f'https://github.com/openfootball/football.json/blob/{sha}/{path}'


def football(get, fixtures, terms, context, now):
    clubs, source = club_directory(get)
    records = []
    try:
        previous = previous_league_season(get,fixtures[0]) if fixtures else None
    except (OSError, URLError, ValueError, TypeError, KeyError):
        previous = None
    for fixture in fixtures:
        home,away = fixture.participants
        if home not in clubs or away not in clubs:
            continue
        ground, h = clubs[home]
        _, a = clubs[away]
        match_tag = form(home)[:3]+form(away)[:3]
        # A city can match only with independent match context in this same poll.
        markers = {form(ground),match_tag}
        anchors = (h if context & (a|markers) else set()) | (a if context & (h|markers) else set())
        if context & (h|a):
            anchors |= markers
        if terms & anchors:
            history = {}
            if previous:
                season,games,citation = previous
                meetings = [games[pair] for pair in ((home,away),(away,home)) if pair in games]
                if all(meetings):
                    history = dict(past_season=season,past_results=tuple(sorted(meetings)),history_source=citation)
            fact = Fact(fixture.entity,fixture.title,'games', fixture.detail,fixture.citation,'club_fixture',
                        (home,away),fixture.publisher,upstream=source,home_ground=ground,**history)
            records.append(Record(fact,tuple(anchors),(),now+1200))
    return records


def title_labels(title):
    if not valid_name(title):
        return set()
    labels = {form(title)}
    # A separately printed subtitle can stand for the work. Never match an arbitrary substring.
    words = title.split()
    if len(words) > 1 and len(words[-1]) >= 5 and not words[-1].isascii():
        labels.add(form(words[-1]))
    return labels


def station_listings(get, day, terms, now):
    stamp = day.strftime('%Y%m%d')
    feed = f'https://radiko.jp/v3/program/station/date/{stamp}/QRR.xml'
    station = ET.fromstring(get(feed)).find("./stations/station[@id='QRR']")
    if station is None or station.findtext('name') != '文化放送' or station.findtext('progs/date') != stamp:
        return []
    result = []
    for item in station.findall('progs/prog')[:180]:
        name = item.findtext('title') or ''
        labels = title_labels(name)
        url = item.findtext('url') or ''
        if not labels & terms or not re.fullmatch(r'https://www\.joqr\.co\.jp/qr/program/[a-z0-9_-]+/',url):
            continue
        try:
            start,end = (datetime.strptime(item.attrib[k],'%Y%m%d%H%M%S') for k in ('ft','to'))
        except (KeyError,ValueError):
            continue
        if start.date()==day and timedelta(0)<end-start<=timedelta(hours=6):
            end_hour = end.hour + 24*(end.date()-day).days
            row = listing(name,'文化放送',day,[f'{start:%H:%M}–{end_hour:02}:{end:%M}'],url,labels,now,schedule_url=feed)
            if row:
                result.append(row)
    return result


def series_announcements(get, day, terms, now):
    feed = 'https://post.tv-asahi.co.jp/feed/'
    records = []
    for item in ET.fromstring(get(feed)).findall('./channel/item')[:40]:
        link = item.findtext('link') or ''
        headline = item.findtext('title') or ''
        if not re.fullmatch(r'https://post\.tv-asahi\.co\.jp/post-\d+/',link):
            continue
        try:
            at = parsedate_to_datetime(item.findtext('pubDate') or '')
        except (ValueError,TypeError):
            continue
        if at.tzinfo is None or not 0 <= now-at.timestamp() < 48*3600:
            continue
        announcement = re.fullmatch(r'(20\d\d)年スタート[！! ]+「[^「」]{1,28}」第([1-9]\d?)弾『([^『』]{2,38})』情報解禁',headline)
        if not announcement:
            continue
        year,number,title = announcement.groups()
        if not day.year <= int(year) <= day.year+2 or not valid_name(title):
            continue
        body = unescape(re.sub('<[^>]+>',' ',item.findtext('{http://purl.org/rss/1.0/modules/content/}encoded') or ''))
        if SENSITIVE_EVENT.search(headline):
            continue
        labels = title_labels(title)
        observations = [('launch_year',int(year)),('installment',int(number))]
        themes = re.search(r'本作のテーマは“([^”]{1,14})”と“([^”]{1,14})”[。.]',body)
        if themes and all(valid_name(t) for t in themes.groups()):
            observations.insert(0,('series_themes',themes.groups()))
        previous = re.search(r'現在放送中の『([^『』]{2,60})』に続く、第'+number+r'弾',body)
        if previous:
            name = re.sub(r'（[ぁ-ゖー]{1,16}）','',previous[1])
            if valid_name(name):
                observations.append(('announced_successor_to',name))
                labels |= title_labels(name)
        if terms & labels:
            fact = Fact(link,title,'learning',at.astimezone(ZoneInfo('Asia/Tokyo')).date().isoformat(),link,
                        'series_announcement',publisher='テレビ朝日',upstream=feed,observations=tuple(observations))
            records.append(Record(fact,tuple(labels),(),min(now+1200,at.timestamp()+48*3600)))
    return records


def championship_details(get, url, event, home, away, city, seed_a, seed_b):
    """Read only the conference release already linked to both schools in the dated feed."""
    try:
        raw = get(url).decode('utf-8')
    except (OSError, URLError, ValueError):
        return []
    article = re.search(r'<article\b[^>]*>(.*?)</article>',raw,re.S|re.I)
    if not article:
        return []
    body = ' '.join(unescape(re.sub('<[^>]+>',' ',article[1])).split())
    stamp = rf'{event:%b}\.? {event.day}'
    matchup = (r'will be played on '+event.strftime('%A')+r', '+stamp+r', at [A-Za-z .-]{2,70} in '
               +re.escape(city)+r' and will feature the top two teams in the conference standings: No\. '
               +str(seed_a)+' '+re.escape(home)+r' vs\. No\. '+str(seed_b)+' '+re.escape(away)+r'\.')
    if not re.search(matchup,body):
        return []
    observations = []
    award = re.search(r'The winner will earn the ([A-Za-z ]{2,38} Trophy) and an automatic berth into the ([A-Za-z ]{2,38})\.',body)
    if award and all(valid_name(name) for name in award.groups()):
        observations.append(('winner_awards',{'trophy':award[1],'automatic_entry':award[2]}))
    media = re.search(r'televised nationally on ([A-Za-z0-9 ]{2,24}), with ([A-Za-z ]{2,38}) providing national radio coverage\.',body)
    if media and all(valid_name(name) for name in media.groups()):
        observations.append(('announced_coverage',{'national_tv':media[1],'national_radio':media[2]}))
    if re.search(r'all fans will receive free admission into Big Ten Fan Fest\b',body):
        observations.append(('fan_event_admission',{'event':'Big Ten Fan Fest','admission':'free',
                                                     'scope':'fan festival only'}))
    return observations


def championships(get, context, now):
    feed = 'https://bigten.org/rss.aspx?path=football'
    today = datetime.fromtimestamp(now,ZoneInfo('America/New_York')).date()
    bulletins = []
    for item in ET.fromstring(get(feed)).findall('./channel/item')[:60]:
        link = item.findtext('link') or ''
        if not re.fullmatch(r'https?://bigten\.org/news/\d{4}/\d{1,2}/\d{1,2}/[a-z0-9-]+\.aspx',link):
            continue
        try:
            at = parsedate_to_datetime(item.findtext('pubDate') or '')
        except (ValueError,TypeError):
            continue
        if at.tzinfo and 0 <= now-at.timestamp() < 10*86400:
            bulletins.append((at,link.replace('http://','https://',1),item))
    records = []
    for at,link,item in bulletins:
        summary = unescape(re.sub('<[^>]+>',' ',item.findtext('description') or ''))
        match = re.search(r'No\. (\d{1,2}) seed ([A-Z][a-zA-Z ]{1,27}?) will meet No\. (\d{1,2}) seed ([A-Z][A-Za-z ]{1,27}?) in ([A-Za-z ]{2,30}) on (?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday), ([A-Za-z]{3})\.? (\d{1,2}) at',summary)
        if not match:
            continue
        seed_a,a,seed_b,b,city,month,day = match.groups()
        if not all(valid_name(t) for t in (a,b,city)) or a==b or not {form(a),form(b)}<=context:
            continue
        try:
            event = datetime.strptime(f'{at.year} {month} {day}','%Y %b %d').date()
        except ValueError:
            continue
        if abs((event-today).days)>1 or not at.date()<=event:
            continue
        observations = [('seeding',((a,int(seed_a)),(b,int(seed_b)))),
                        ('scheduled_pair',{'teams':[a,b],'scheduled_date':event.isoformat(),'listed_city':city})]
        related = {}
        for published,source,other in bulletins:
            if not 0 <= (event-published.date()).days <= 10:
                continue
            headline = (other.findtext('title') or '').strip()
            edition = re.fullmatch(re.escape(a)+r' and '+re.escape(b)+
                    r' to Meet in (\d{1,2})(?:st|nd|rd|th) and Final (?:[A-Za-z]+ )*Big Ten Football Championship Game',
                    headline,re.I)
            if edition and int(edition[1])>0:
                related[source] = int(edition[1])
        upstream = feed
        if len(related)==1:
            upstream,number = next(iter(related.items()))
            observations.append(('championship_edition',{'number':number,'announced_final_edition':True}))
            observations.extend(championship_details(get,upstream,event,a,b,city,int(seed_a),int(seed_b)))
        fact = Fact(link,f'{a} vs {b}','games',at.date().isoformat(),link,'championship_listing',(a,b),
                    'Big Ten Conference',upstream=upstream,observations=tuple(observations))
        records.append(Record(fact,(form(a),form(b)),(),now+1200))
    return records


def graded_courses(get, day, terms, now):
    index = 'https://www.jra.go.jp/keiba/thisweek/'
    html = unescape(get(index).decode('cp932'))
    records = []
    for link, tile in re.findall(r'<a href="(/keiba/g1/[a-z0-9_-]+\.html)">(.{0,1200}?)</a>',html,re.S):
        if f'<dt>{day.month}月{day.day}日（' not in tile:
            continue
        name = re.search(r'<h3>([^<（]{2,32})（G[ⅠⅡⅢ]+）</h3>',tile)
        course = re.search(r'<p>([^ <]{2,12}競馬場) (芝|ダート)([\d,]{3,5})メートル</p>',tile)
        if not name or not course or not valid_name(name[1]) or not valid_name(course[1]) or form(name[1]) not in terms:
            continue
        url = 'https://www.jra.go.jp'+link
        detail = unescape(get(url).decode('cp932'))
        description = re.search(r'<meta property="og:description" content="([^"]+)">',detail)
        if not description or not all(s in description[1] for s in (
                f'{day.year}年{day.month}月{day.day}日',name[1],course[1],course[2]+course[3]+'メートル')):
            continue
        meters = int(course[3].replace(',',''))
        if not 800<=meters<=5000:
            continue
        observations = [('scheduled_course',{'venue':course[1],'surface':course[2],'metres':meters})]
        for key,pattern in [('first_turn_metres',r'1コーナーまでの距離は(\d{2,3}(?:\.\d)?)メートル'),
                            ('home_straight_metres',r'直線距離(\d{2,3}(?:\.\d)?)メートル')]:
            distances=set(re.findall(pattern,detail))
            if len(distances)==1:
                observations.append((key,float(distances.pop())))
        start_section = re.search(r'<h4>スタート</h4>\s*<p>([^<]+)</p>',detail)
        finish_section = re.search(r'<h4>ゴール</h4>\s*<p>([^<]+)</p>',detail)
        if start_section and 'ゲートが置かれるのは急坂の途中' in start_section[1]:
            observations.append(('uphill_start',{'starting_gate':'on the uphill slope'}))
            if finish_section and 'スタート直後に走った急坂が待ち受ける' in finish_section[1]:
                observations.append(('return_to_hill',{'home_straight':'returns to the same uphill slope as the start'}))
        if finish_section:
            beyond = re.search(r'上りきったあとさらに約(\d{2,3})メートル走ってゴール',finish_section[1])
            if beyond:
                observations.append(('after_crest_metres',{'approximately':int(beyond[1])}))
        fact=Fact(url,name[1],'games',day.isoformat(),url,'race_card',publisher='JRA',upstream=index,
                  observations=tuple(observations))
        records.append(Record(fact,(form(name[1]),),(),now+1200))
    return records
