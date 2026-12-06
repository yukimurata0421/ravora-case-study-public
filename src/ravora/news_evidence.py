"""Locally match independent, dated publisher records. Discovery words never form requests."""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from html import unescape
import json
import re
from zoneinfo import ZoneInfo

from .world_sources import Fact, SENSITIVE_EVENT, key, safe_title

TTL = 1200
DIGEST = 'https://collegefootballdigest.com'
TEAMS = DIGEST + '/api/v1/teams'
TAKES = DIGEST + '/api/v1/takes'
KINDS = {'race_card','series_announcement','championship_listing','rematch_preview','broadcast_listing','club_fixture','race_result', 'reported_preview', 'tv_listing', 'moon_phase', 'film_theme', 'draft_pick', 'basketball_box'}


def form(text):
    text = key(text).replace('ステークス', 's')
    return re.sub(r'[\s_・-]+', '', text)


@dataclass(frozen=True)
class Record:
    fact: Fact
    # Pairs bind a subject to a second, independently named sports context.
    # A place or school on its own cannot establish a sports story.
    anchors: tuple
    pairs: tuple
    valid_until: float

    def matches(self, subject, context=()):
        token = form(subject)
        if token in self.anchors:
            return True
        return any(token == name and qualifier in context for name, qualifier in self.pairs)

    def mentions(self, subject):
        token = form(subject)
        if token in self.anchors or any(token in pair for pair in self.pairs):
            return True
        # A held headline can contain the subject along with the sensitive event.
        words = key(subject)
        for name in (self.fact.title, *self.fact.participants):
            word = key(name)
            if word.isascii():
                if re.search(r'(?<![a-z0-9])'+re.escape(word)+r'(?![a-z0-9])',words):
                    return True
            elif len(form(word)) >= 3 and form(word) in token:
                return True
        return False


def valid_name(text):
    return isinstance(text, str) and safe_title(text) and not SENSITIVE_EVENT.search(text)


def races(get, day):
    url = f'https://www.jra.go.jp/datafile/seiseki/replay/{day.year}/jyusyo.html'
    raw = get(url)
    charset = re.search(br'<meta\s+charset=["\']?([\w-]+)', raw[:2048], re.I)
    codec = charset[1].lower() if charset else b''
    if codec not in (b'shift_jis', b'utf-8'):
        raise ValueError('race_calendar_encoding')
    page = raw.decode('cp932' if codec == b'shift_jis' else 'utf-8')
    if f'{day.year}年' not in page or '重賞レース一覧' not in page:
        raise ValueError('race_calendar_identity')
    records = []
    for row in re.findall(r'<tr\b[^>]*>(.*?)</tr>', page, re.S | re.I):
        def cell(name):
            found = re.findall(r'<td class="'+name+r'">(.*?)</td>', row, re.S)
            return found[0].strip() if len(found) == 1 else ''
        stamp = re.fullmatch(r'(\d{1,2})月(\d{1,2})日<span[^>]*>[月火水木金土日]曜</span>', cell('date'))
        race = re.fullmatch(r'<span class="grade_icon [^"]+">[^<]*</span>\s*<a href="/keiba/race/(\d{2,3})\.html">([^<>]+)</a>', cell('race'))
        if not stamp or not race:
            continue
        try:
            event = date(day.year, int(stamp[1]), int(stamp[2]))
        except ValueError:
            continue
        if not day-timedelta(days=1) <= event <= day:
            continue
        location, winner, title = cell('place'), cell('winner'), unescape(race[2])
        link = f'/datafile/seiseki/replay/{day.year}/{race[1]}.html'
        if (f'href="{link}"' not in cell('result') or not all(valid_name(n) for n in (title, location, winner))
                or not re.fullmatch(r'[ァ-ヺー]{2,20}', winner)):
            continue
        fact = Fact('jra'+link, title, 'learning', event.isoformat(), 'https://www.jra.go.jp'+link,
                    'race_result', (winner, location), 'JRA')
        valid_until = datetime.combine(event+timedelta(days=2),time.min,ZoneInfo('Asia/Tokyo')).timestamp()
        records.append(Record(fact, (form(title),form(winner+'の競馬')),
                              ((form(winner),form(title)), (form(winner),form(location))), valid_until))
    return records


def rematch(item, teams, now):
    tags = item.get('tags')
    if not isinstance(tags,list) or len(tags)!=2 or not all(isinstance(t,str) and t in teams for t in tags) or tags[0]==tags[1]:
        return None
    link = item.get('url','')
    if link != item.get('id') or not re.fullmatch(re.escape(DIGEST)+r'/posts/[a-z0-9-]{1,180}',link):
        return None
    try:
        at = datetime.fromisoformat(item['date_published'].replace('Z','+00:00'))
    except (TypeError,KeyError,ValueError,AttributeError):
        return None
    if at.tzinfo is None or not 0 <= now-at.timestamp() < 72*3600:
        return None
    title,summary = item.get('title'),item.get('summary')
    if not all(isinstance(t,str) for t in (title,summary)) or SENSITIVE_EVENT.search(title+' '+summary):
        return None
    a,b = tags
    named_teams = all(re.search(r'(?<!\w)'+re.escape(name)+r'(?!\w)',title) for name in tags)
    tally = re.search(r'\bseries (?:is )?(?:tied|level) (\d{1,2})[–-](\d{1,2})(?:[., ]|$)',title,re.I)
    if (not named_teams or not tally or tally[1]!=tally[2] or '?' in title
            or not re.search(r'\b(?:rematch|meets|faces|visits|hosts)\b',title,re.I)):
        return None
    observations=[('series_tally',{'wins_each':int(tally[1]),'as_of_preview':at.date().isoformat()})]
    for team,opponent in ((a,b),(b,a)):
        score = re.search(re.escape(team)+r' (?:has a|is coming off a) (\d{1,2})[–-](\d{1,2}) loss to '
                          +re.escape(opponent)+r'(?=[., ]|$)',summary)
        if score and int(score[1])>int(score[2]):
            observations.append(('previous_score',{'losing_team':team,'opponent':opponent,
                'points_for':int(score[2]),'points_against':int(score[1])}))
            break
    fact=Fact(link,f'{a} vs {b}','games',at.date().isoformat(),link,'rematch_preview',(a,b),'CollegeFootballDigest',
              upstream=TAKES,observations=tuple(observations))
    return Record(fact,(),((form(a),form(b)),(form(b),form(a))),min(now+TTL,at.timestamp()+72*3600))


def previews(get, now):
    directory = json.loads(get(TEAMS))
    if not any(a.get('license') == 'CC BY 4.0' and 'teams' in a.get('fields', [])
               for a in directory.get('attribution', [])):
        raise ValueError('team_directory_license')
    teams = {t['school']: t for t in directory['data']['teams'] if isinstance(t, dict) and t.get('active') is True
             and all(valid_name(t.get(k)) for k in ('school','conference','mascot'))}
    feed = json.loads(get(TAKES))
    if feed.get('feed_url') != TAKES or not isinstance(feed.get('items'), list):
        raise ValueError('invalid_editorial_feed')
    records = []
    for item in feed['items'][:60]:
        if not isinstance(item, dict):
            continue
        separate = rematch(item, teams, now)
        if separate:
            records.append(separate)
            continue
        tags = item.get('tags')
        if not isinstance(tags, list) or len(tags) != 2 or any(not isinstance(t,str) or t not in teams for t in tags) or tags[0] == tags[1]:
            continue
        link, title, summary = (item.get(k) for k in ('url','title','summary'))
        if not all(isinstance(v,str) for v in (link, title, summary)) or len(title)>300 or len(summary)>900:
            continue
        if (not re.fullmatch(re.escape(DIGEST)+r'/posts/[a-z0-9-]{1,180}', link) or link != item.get('id')
                or SENSITIVE_EVENT.search(title+' '+summary)
                or re.search(r'\b(?:postpon\w*|cancel\w*|rumou?r\w*|if|might|may|possibly|injur\w*)\b',title+' '+summary,re.I)):
            continue
        try:
            at = datetime.fromisoformat(item['date_published'].replace('Z','+00:00'))
        except (TypeError, KeyError, AttributeError, ValueError):
            continue
        if at.tzinfo is None or not 0 <= now-at.timestamp() <= 48*3600:
            continue
        for home, away in (tags, tags[::-1]):
            prefix = r'(?:Unbeaten )?(?:No\. \d{1,2} )?'
            pattern = prefix+re.escape(home)+r' (?:meets|faces|hosts|visits) '+prefix+re.escape(away)+r'(?:,|$)'
            if not re.match(pattern, title, re.I) or '?' in title:
                continue
            streak = re.match(re.escape(home)+r' brings an? ([1-9]\d?)-game winning streak(?:[,.]|$)', summary)
            day = at.astimezone(ZoneInfo('America/New_York')).date()
            fact = Fact('digest/'+link.rsplit('/',1)[1], home+' vs '+away, 'learning', day.isoformat(),
                        link, 'reported_preview', (home,away), 'CollegeFootballDigest', int(streak[1]) if streak else None)
            anchors = {form(fact.title), form(away+' vs '+home)}
            pairs = []
            for name, other in ((home,away),(away,home)):
                school = teams[name]
                anchors.update(form(name+' '+s) for s in ('football',school['mascot'],school['conference']))
                anchors.add(form(school['conference']+' '+name))
                pairs += [(form(name), form(school['conference'])), (form(name),form(other))]
            records.append(Record(fact,tuple(sorted(anchors)),tuple(pairs),at.timestamp()+48*3600))
            break
    return records


def television(get, region, now):
    """Read a regional schedule, never search a provider with a viewer or X label."""
    day = datetime.fromtimestamp(now, ZoneInfo('Asia/Tokyo' if region == 'JP' else 'America/New_York')).date()
    payload = json.loads(get(f'https://api.tvmaze.com/schedule?country={region}&date={day}'))
    if not isinstance(payload, list):
        raise ValueError('tv_schedule_shape')
    records = {}
    for row in payload[:500]:
        if not isinstance(row, dict) or row.get('airdate') != day.isoformat():
            continue
        show = row.get('show')
        if not isinstance(show, dict) or show.get('type') not in ('Scripted','Animation','Game Show','Variety'):
            continue
        genres = show.get('genres')
        if not isinstance(genres, list) or any(g in ('Crime','Horror','War','Sports','Adult','Medical') for g in genres):
            continue
        channel = show.get('network') or show.get('webChannel')
        if not isinstance(channel, dict) or (channel.get('country') or {}).get('code') != region:
            continue
        title, station, identifier = show.get('name'), channel.get('name'), row.get('id')
        if type(identifier) is not int or identifier <= 0 or not all(valid_name(v) for v in (title,station)):
            continue
        if not re.fullmatch(r'https://www\.tvmaze\.com/episodes/'+str(identifier)+r'/[a-z0-9-]+', str(row.get('url'))):
            continue
        try:
            at = datetime.fromisoformat(row['airstamp'])
        except (KeyError, TypeError, ValueError):
            continue
        if at.tzinfo is None or not -24*3600 < now-at.timestamp() < 24*3600:
            continue
        # A schedule establishes a listing, never actual transmission or plot.
        show_id = show.get('id')
        if type(show_id) is not int or show_id<=0:
            continue
        fact = Fact(f'tvmaze/show/{show_id}', title, 'music' if 'Music' in genres else 'learning', day.isoformat(),
                    row['url'], 'tv_listing', (station,), 'TVmaze',
                    formats=(show['type'], *sorted(g for g in genres if g in
                             ('Family','Comedy','Drama','Fantasy','Adventure','Music','Science-Fiction'))))
        anchors = [form(title+'の番組'),form(title+' on '+station),form(title+' 放送')]
        if len(form(title)) >= 4 and (len(title.split()) > 1 or not title.isascii() or title.lower() != title):
            anchors.append(form(title))
        # Multiple episodes with the same day and channel establish the same claim.
        claim = (show_id,day,station)
        if claim not in records or row['url'] < records[claim].fact.citation:
            records[claim] = Record(fact,tuple(anchors),(),at.timestamp()+24*3600)
    return list(records.values())


def moon(get, region, now):
    today = datetime.fromtimestamp(now,ZoneInfo('UTC')).date()
    url = f'https://aa.usno.navy.mil/api/moon/phases/date?date={today}&nump=1'
    payload = json.loads(get(url))
    if ('error' in payload or payload.get('numphases')!=1 or len(payload['phasedata'])!=1
            or date(payload['year'],payload['month'],payload['day'])!=today):
        raise ValueError('moon_calendar_shape')
    row, = payload['phasedata']
    en = row['phase']
    ja = {'New Moon':'新月','Full Moon':'満月','First Quarter':'上弦の月','Last Quarter':'下弦の月'}[en]
    day = date(row['year'],row['month'],row['day'])
    if not re.fullmatch(r'[0-2][0-9]:[0-5][0-9]',row['time']):
        return ()
    at = datetime.fromisoformat(f'{day}T{row["time"]}:00+00:00')
    if not 0 <= at.timestamp()-now < 9*86400:
        return ()
    fact = Fact('usno/'+en.replace(' ','-')+'/'+str(day),ja if region=='JP' else en,'stargazing',
                at.isoformat(),url,'moon_phase',(), 'US Naval Observatory')
    return (Record(fact,(form(ja),form(en)),(),at.timestamp()),)


class NewsIndex:
    def __init__(self, get):
        self.get = get
        self.cache = {}
        self.extra = {}

    def refresh(self, region, now):
        if region not in ('JP','US'):
            return
        extra = [('tvmaze',television,TTL),('usno',moon,6*3600)]
        if region=='US':
            from .culture_evidence import draft_records, cup_results
            extra.append(('nba_cup',cup_results,TTL))
            extra.append(('nba_draft',draft_records,6*3600))
        for name, source, ttl in extra:
            key = (region,name)
            if now >= self.extra.get(key,(0,(),''))[0]:
                try:
                    update = (now+ttl,tuple(source(self.get,region,now)),'ok')
                except Exception as exc:
                    update = (now+180,(),type(exc).__name__)
                self.extra = {**self.extra,key:update}
        if now < self.cache.get(region,(0,(),''))[0]:
            return
        try:
            records = races(self.get, datetime.fromtimestamp(now,ZoneInfo('Asia/Tokyo')).date()) if region == 'JP' else previews(self.get,now)
            update = (now+TTL, tuple(records), 'ok')
        except Exception as exc:
            update = (now+180, (), type(exc).__name__)
        self.cache = {**self.cache, region:update}

    def records(self, region, now):
        expires, records, _ = self.cache.get(region,(0,(),''))
        return tuple(r for r in records if now < r.valid_until) if now < expires else ()
