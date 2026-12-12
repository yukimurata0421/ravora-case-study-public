"""Match a US trend observation locally against dated English publisher records."""
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from html.parser import HTMLParser
import json
import re
from xml.etree import ElementTree
from zoneinfo import ZoneInfo
from urllib.error import HTTPError
from urllib.parse import urljoin

from ravora.article_reading import Article, Edition, safe_text
from ravora.world_sources import SENSITIVE_EVENT, key

EASTERN = ZoneInfo('America/New_York')
DAY = 86400
GLOBES = 'https://goldenglobes.com/feed/'
FA = 'https://www.thefa.com/news'
TV = 'https://api.tvmaze.com'
ESPN = 'https://site.api.espn.com/apis/site/v2/sports'
LEAGUES = ('football/nfl', 'basketball/nba', 'hockey/nhl', 'baseball/mlb')


class Blocks(HTMLParser):
    """Read independent text blocks, including single nested list items and line breaks."""
    def __init__(self, markup, tags):
        super().__init__(convert_charrefs=True)
        self.tags, self.stack, self.rows = tags, [], []
        self.feed(markup)
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag in self.tags:
            self.stack.append((tag, dict(attrs), []))
        elif tag == 'br' and self.stack:
            self.stack[-1][2].append('\n')

    def handle_data(self, data):
        if self.stack:
            self.stack[-1][2].append(data)

    def handle_endtag(self, tag):
        if self.stack and self.stack[-1][0] == tag:
            tag, attrs, parts = self.stack.pop()
            value = '\n'.join(' '.join(s.split()) for s in ''.join(parts).splitlines() if s.strip())
            if value:
                self.rows.append((tag, attrs, value))


@dataclass(frozen=True)
class Event:
    article: Article
    anchors: tuple
    # Short team/player names need two distinct corroborating identities.
    qualifiers: tuple = ()


def event(title, date, url, publisher, sections, anchors, expires, qualifiers=(), terms=''):
    sections = tuple((h, s, *(credit or (url,publisher))) for h,s,*credit in sections
                     if safe_text(h) and safe_text(s) and not SENSITIVE_EVENT.search(s))
    if not safe_text(title) or SENSITIVE_EVENT.search(title) or not sections:
        return None
    ed = Edition('en', title, '', title, date, publisher, url, 'Original commentary on publisher records',
                 terms or url, (), references=tuple(dict.fromkeys(ref for _,_,ref,_ in sections if ref!=url)))
    article = Article(ed, (title,), '', (), expires, origin='x_event', source_sections=sections)
    return Event(article, tuple(key(n) for n in anchors if n), tuple((key(n), identity) for n, identity in qualifiers if n))


def awards(get, now, terms):
    if 'golden globes' not in terms:
        return ()
    rows = []
    for item in ElementTree.fromstring(get(GLOBES)).findall('./channel/item'):
        url = item.findtext('link') or ''
        match = re.fullmatch(r'https://goldenglobes\.com/articles/nominations-announced-for-(?:the-)?(\d+(?:st|nd|rd|th))-annual-golden-globes/', url)
        if not match:
            continue
        stamp = parsedate_to_datetime(item.findtext('pubDate')).timestamp()
        if not 0 <= now-stamp < 2*DAY:
            continue
        html = item.findtext('{http://purl.org/rss/1.0/modules/content/}encoded') or ''
        categories = {}
        heading = ''
        for tag, _, value in Blocks(html, {'h2','li'}).rows:
            if tag == 'h2':
                heading = value.title() if len(value) <= 130 else ''
            elif heading and len(value) < 160:
                categories.setdefault(heading, []).append(value)
        sections = [(h,'Nominees, not winners: '+', '.join(dict.fromkeys(v))) for h,v in categories.items() if len(v)>=2]
        if sections:
            rows.append(event(match[1]+' Golden Globes nominations', datetime.fromtimestamp(stamp,EASTERN).date().isoformat(),
                         url, 'Golden Globes', sections, ('Golden Globes',), stamp+2*DAY))
    return rows


def draws(get, now, terms):
    if 'fa cup' not in terms:
        return ()
    entries = Blocks(get(FA).decode(), {'a'}).rows
    rows = []
    for _, attrs, _ in entries:
        url = urljoin(FA,attrs.get('href','')).replace('http://www.thefa.com/', 'https://www.thefa.com/')
        m = re.fullmatch(r'https://www\.thefa\.com/news/(\d{4}/[a-z]{3}/\d{2})/(emirates-fa-cup-[a-z0-9-]+)',url)
        if not m or 'draw' not in m[2]:
            continue
        day = datetime.strptime(m[1],'%Y/%b/%d').date()
        today = datetime.fromtimestamp(now,ZoneInfo('Europe/London')).date()
        if not 0 <= (today-day).days <= 1:
            continue
        fields = Blocks(get(url).decode(), {'h1','p'}).rows
        title = next((v for tag,_,v in fields if tag=='h1'), '')
        ties = []
        for tag, _, value in fields:
            if tag=='p':
                ties.extend(re.findall(r"(?m)^\s*(\d{1,2})\s+([^\n]{2,95} v [^\n]{2,95})$",value))
        if not ties or [int(n) for n,_ in ties] != list(range(1,len(ties)+1)):
            continue
        sections = [('Draw positions '+n+' onward', 'Drawn fixtures (not results): '+
                     ' | '.join(k+'. '+v for k,v in ties[i:i+4])) for i,(n,_) in enumerate(ties) if i%4==0]
        statements = ' '.join(v for tag,_,v in fields if tag=='p')
        count = re.search(r'There will be (\d+) ties scheduled at this stage',statements,re.I)
        if count and int(count[1])==len(ties):
            sections.append(('Format of the round',f'The published draw contains {len(ties)} ties. '
                             'Fixture numbers identify the positions on the draw sheet. They are not scores or kickoff times.'))
        dates = re.search(r'across the weekend of (Friday \d{1,2} [A-Z][a-z]+) until (Monday \d{1,2} [A-Z][a-z]+ \d{4})',statements)
        if dates:
            sections.append(('Playing window',f'The ties are scheduled from {dates[1]} to {dates[2]}. '
                             'This is the window for the round, not a kickoff time for an individual tie.'))
        if 'clubs from the Premier League and EFL Championship enter the competition for the first time this season' in statements:
            sections.append(('Entry into the round','Premier League and EFL Championship clubs enter the competition at this stage.'))
        ceremony = re.search(r"The draw was made by ([A-Z][\w '.-]+?) and ([A-Z][\w '.-]+?) at the home of "
                             r"([A-Z][\w '.-]+?), ahead of their second-round tie against ([A-Z][\w '.-]+?) on ",statements)
        if ceremony:
            first, second, club, opponent = ceremony.groups()
            sections.append(('When the draw took place',f'{first} and {second} conducted the draw at the home of {club}. '
                             f'The second-round tie between {club} and {opponent} was still to be played.'))
        expires = datetime.combine(day+timedelta(days=2),datetime.min.time(),ZoneInfo('Europe/London')).timestamp()
        rows.append(event(title, day.isoformat(),url,'The Football Association',sections,('FA Cup',),expires))
    return rows


def television(get, now, terms):
    rows = []
    today = datetime.fromtimestamp(now,EASTERN).date()
    for day in (today-timedelta(days=1),today):
        for e in json.loads(get(f'{TV}/schedule?country=US&date={day}')):
            show = e['show']
            if (key(show['name']) not in terms or show.get('language') != 'English'
                    or show.get('type') not in ('Scripted','Animation') or not isinstance(show.get('id'),int)):
                continue
            stamp = datetime.fromisoformat(e['airstamp']).timestamp()
            if not 0 <= now-stamp < 2*DAY or not re.fullmatch(r'https://www\.tvmaze\.com/episodes/\d+/[\w-]+',e['url']):
                continue
            season = e['season']
            data = json.loads(get(f"{TV}/shows/{show['id']}/seasons"))
            selected = next((s for s in data if s['number']==season and type(s['id']) is int),None)
            if not selected:
                continue
            episodes = json.loads(get(f"{TV}/seasons/{selected['id']}/episodes"))
            sections = []
            for ep in episodes:
                if (not re.fullmatch(r'https://www\.tvmaze\.com/episodes/\d+/[\w-]+',ep.get('url',''))
                        or ep.get('season')!=season or type(ep.get('number')) is not int or type(e['number']) is not int
                        or not e['number']-5<=ep['number']<=e['number'] or not ep.get('summary') or not ep.get('airstamp')
                        or datetime.fromisoformat(ep['airstamp']).timestamp()>stamp):
                    continue
                summary = unescape(re.sub('<[^>]+>',' ',ep['summary'])).strip()
                sections.append((f"Season {season}, episode {ep['number']}: {ep['name']}",
                                 f"Air date {datetime.fromisoformat(ep['airdate']).strftime('%B %d, %Y')}. TVmaze episode synopsis (fiction): {summary}",
                                 ep['url'], 'TVmaze'))
            if sections and any(ep['id']==e['id'] for ep in episodes):
                rows.append(event(f"{show['name']}: {e['name']}",e['airdate'],e['url'],'TVmaze',sections,
                            (show['name'],),stamp+2*DAY,terms='https://creativecommons.org/licenses/by-sa/4.0/'))
    latest = {}
    for item in filter(None,rows):
        anchor = item.anchors[0]
        if anchor not in latest or item.article.expires>latest[anchor].article.expires:
            latest[anchor] = item
    return tuple(latest.values())


def sports(get, now, terms, league):
    today = datetime.fromtimestamp(now,EASTERN).date()
    events = {}
    failures = []
    for day in (today-timedelta(days=1),today):
        try:
            data = json.loads(get(f"{ESPN}/{league}/scoreboard?dates={day:%Y%m%d}"))
            events.update((e['id'],e) for e in data['events'] if isinstance(e,dict) and e.get('id'))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            failures.append(exc)
    if len(failures)==2:
        raise failures[0]
    rows = []
    for entry in events.values():
        try:
            result = sports_event(get, now, terms, league, entry)
        except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
            failures.append(exc)
            continue
        if result:
            rows.append(result)
    if not rows and failures:
        raise failures[0]
    return rows


def sports_event(get, now, terms, league, entry):
    if not entry['status']['type'].get('completed') or not str(entry['id']).isdecimal():
        return None
    stamp = datetime.fromisoformat(entry['date'].replace('Z','+00:00')).timestamp()
    if not 0 <= now-stamp < 2*DAY:
        return None
    comp = entry['competitions'][0]
    teams = comp['competitors']
    full = [t['team']['displayName'] for t in teams]
    leaders = [p['athlete']['displayName'] for g in comp.get('leaders',()) for p in g.get('leaders',()) if p.get('athlete')]
    aliases = [(t['team']['name'],t['team']['displayName']) for t in teams if t['team'].get('name')]
    if not terms.intersection(key(n) for n in (*full,*leaders,*(n for n,_ in aliases))):
        return None
    url = next((l['href'] for l in entry['links'] if 'summary' in l['rel'] and
                re.fullmatch(r'https://www\.espn\.com/[\w/-]+/gameId/'+entry['id']+r'(?:/[\w-]+)?',l['href'])),None)
    if not url:
        return None
    summary = json.loads(get(f"{ESPN}/{league}/summary?event={entry['id']}"))
    if str((summary.get('header') or {}).get('id')) != str(entry['id']):
        return None
    box = summary.get('boxscore') or {}
    sections = []
    for t in teams:
        periods = ', '.join(p['displayValue'] for p in t.get('linescores',()) if 'displayValue' in p)
        sections.append((t['team']['displayName']+' score',
            f"{t['team']['displayName']} ({t['homeAway']}), final score {t['score']}. Period scores in order: {periods}."))
    for team in box.get('teams',()):
        stats = [(s.get('label') or s['name'])+' '+str(s['displayValue']) for s in team.get('statistics',()) if s.get('name') and 'displayValue' in s]
        if stats:
            sections.append((team['team']['displayName']+' team statistics',', '.join(stats)))
    for team in box.get('players',()):
        for group in team.get('statistics',()):
            players = []
            for p in group.get('athletes',()):
                name = p['athlete']['displayName']
                labels, values = group.get('labels',()),p.get('stats',())
                if not values or len(values)!=len(labels):
                    continue
                leaders.append(name)
                aliases.append((name.split()[-1],name))
                if len(players)<3:
                    players.append(name+' ('+', '.join(f'{k}: {v}' for k,v in zip(labels,values))+')')
            if players:
                sections.append((team['team']['displayName']+' '+group.get('name','player statistics'), ' | '.join(players)))
    date = datetime.fromtimestamp(stamp,EASTERN).date()
    return event(entry['name']+' on '+date.strftime('%B %d, %Y'),date.isoformat(),url,'ESPN',sections,(*full,*leaders),stamp+2*DAY,aliases)


def transfers(get, now, terms):
    """Report a stated transfer plan and separately attribute the public playing record."""
    feed = 'https://www.on3.com/transfer-portal/'
    page = get(feed).decode()
    script = re.search(r'<script\b[^>]*\bid="__NEXT_DATA__"[^>]*>([^<]*)</script>',page)
    if not script:
        raise ValueError('transfer_index_shape')
    items = json.loads(script[1])['props']['pageProps']['tpArticles']
    records = []
    for item in items:
        if item.get('status')!='publish' or item.get('isPremium') is not False:
            continue
        stamp = datetime.fromisoformat(item['postDateGMT']).replace(tzinfo=timezone.utc).timestamp()
        path = item.get('fullUrl','')
        if not 0<=now-stamp<2*DAY or not re.fullmatch(r'/news/[a-z0-9-]+/?',path):
            continue
        for tag in item.get('tags') or ():
            name = tag['name'].partition(' (')[0]
            if len(name.split())<2 or key(name) not in terms:
                continue
            m = re.fullmatch(r"([A-Za-z][A-Za-z .&'-]{1,48}) (QB|WR|TE|RB|LB|DB|DL|EDGE|quarterback|linebacker|running back) "+
                             re.escape(name)+r' plans to enter (?:the )?NCAA transfer portal',item['title'],re.I)
            if not m:
                continue
            school,position = m.groups()
            url = 'https://www.on3.com'+path.rstrip('/')+'/'
            sections = [('Reported plan',f'On3 reports that {name}, a {position} for {school}, plans to enter the NCAA transfer portal. '
                         'The report establishes an intention. It does not announce a new team or a completed move.')]
            slug = re.sub(r'[^a-z0-9]+','-',school.casefold()).strip('-')
            roster = json.loads(get(f'{ESPN}/football/college-football/teams/{slug}/roster'))
            if key(roster.get('team',{}).get('location','')) != key(school):
                continue
            players = [p for group in roster.get('athletes',()) for p in group.get('items',())
                       if key(p['displayName'])==key(name) and str(p.get('id','')).isdigit()]
            if len(players)!=1:
                continue
            ident = str(players[0]['id'])
            stat_url = 'https://www.espn.com/college-football/player/stats/_/id/'+ident
            data = json.loads(get('https://site.web.api.espn.com/apis/common/v3/sports/football/college-football/athletes/'+ident+'/stats'))
            for group in data.get('categories',()):
                for season in group.get('statistics',()):
                    if str(season.get('teamId'))!=str(roster['team']['id']):
                        continue
                    labels, values = group.get('displayNames',()),season.get('stats',())
                    if not values or len(values)!=len(labels):
                        continue
                    year = season['season']['year']
                    sections.append((str(year)+' '+group['displayName'],name+' for '+school+', '+
                        ', '.join(f'{k}: {v}' for k,v in zip(labels,values)),stat_url,'ESPN'))
            date = datetime.fromtimestamp(stamp,EASTERN).date().isoformat()
            records.append(event(name+' and the reported transfer plan',date,url,'On3',sections,(name,),stamp+2*DAY))
    return records


def public_notices(get, now, terms):
    """Match the issuing agency of a recent rule in the latest fifty Federal Register entries."""
    url = 'https://www.federalregister.gov/api/v1/documents.json?per_page=50&order=newest'
    today = datetime.fromtimestamp(now,EASTERN).date()
    records = []
    for item in json.loads(get(url))['results']:
        title = item.get('title') or ''
        day = datetime.fromisoformat(item['publication_date']).date()
        if not 0 <= (today-day).days < 2 or SENSITIVE_EVENT.search(title):
            continue
        if item.get('type') not in ('Rule','Proposed Rule'):
            continue
        agencies = [a['name'] for a in item.get('agencies',()) if a and a.get('name')]
        names = [org for org in agencies if key(org) in terms]
        citation = item.get('html_url') or ''
        if not names or not re.fullmatch(r'https://www\.federalregister\.gov/documents/[\w/-]+',citation):
            continue
        abstract = item.get('abstract')
        if not abstract or not agencies or not safe_text(abstract) or SENSITIVE_EVENT.search(abstract):
            continue
        sections = [('Issuing agency and publication',', '.join(agencies)+'. Document type: '+item['type']),
                    ('Agency abstract',abstract)]
        records.append(event(title,day.isoformat(),citation,'Federal Register',sections,names,
                       datetime.combine(day+timedelta(days=2),datetime.min.time(),EASTERN).timestamp()))
    return records


# A feed item is a discovery pointer. Only a canonical page on that publisher can
# supply script evidence. Feeds are fixed, and X names never enter an HTTP request.
NEWS_FEEDS = {
    **{f'espn_{league}_news': (f'https://www.espn.com/espn/rss/{league}/news', 'ESPN')
       for league in ('nfl', 'nba', 'mlb', 'nhl', 'ncf', 'ncb', 'ncw')},
    'xbox_wire': ('https://news.xbox.com/en-us/feed/', 'Xbox Wire'),
    'bbc_us_canada': ('https://feeds.bbci.co.uk/news/world/us_and_canada/rss.xml', 'BBC News'),
}
STORY_URLS = {
    'ESPN': r'https://www\.espn\.com/[a-z-]+/story/_/id/[0-9]+/[a-z0-9-]+',
    'BBC News': r'https://www\.bbc\.(?:co\.uk|com)/news/articles/[a-z0-9]+',
    'Xbox Wire': r'https://news\.xbox\.com/en-us/\d{4}/\d{2}/\d{2}/[a-z0-9-]+/',
}


class StoryBody(HTMLParser):
    """Read the article's own paragraphs and ignore embeds, navigation and recommendations."""
    void = set('area base br col embed hr img input link meta param source track wbr'.split())

    def __init__(self, data):
        super().__init__(convert_charrefs=True)
        self.stack, self.paragraphs, self.headings = [], [], []
        self.canonical = ''
        self.team_names = set()
        self.feed(data.decode('utf-8'))
        self.close()

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == 'link' and 'canonical' in (a.get('rel') or '').split():
            self.canonical = a.get('href') or ''
        parent = self.stack[-1] if self.stack else ('', False, False, None)
        classes = (a.get('class') or '').split()
        body = parent[1] or bool({'article-body', 'art-body', 'entry-content', 'blog'}.intersection(classes)) or a.get('data-block') == 'text' or a.get('data-component') == 'text-block'
        skip = parent[2] or tag in ('script', 'style', 'aside', 'nav', 'blockquote', 'footer', 'figure')
        if body and not skip and tag=='a':
            team = re.fullmatch(r'(?:https://www\.espn\.com)?/[a-z-]+/team/_/name/[a-z0-9-]+/([a-z0-9-]+)',a.get('href') or '')
            if team:
                self.team_names.add(team[1].replace('-',' '))
        parts = parent[3]
        if not skip and (tag == 'h1' or (body and tag == 'p')):
            parts = []
            (self.headings if tag == 'h1' else self.paragraphs).append(parts)
        if tag == 'br' and parts is not None:
            parts.append(' ')
        if tag not in self.void:
            self.stack.append((tag, body, skip, parts))

    def handle_endtag(self, tag):
        for i in range(len(self.stack)-1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        if self.stack and not self.stack[-1][2] and self.stack[-1][3] is not None:
            self.stack[-1][3].append(data)

    @staticmethod
    def lines(blocks):
        return list(dict.fromkeys(t for pieces in blocks if (t := ' '.join(''.join(pieces).split()))))


def name_in(name, text):
    return bool(re.search(r'(?<![\w-])'+re.escape(name)+r'(?![\w-])', key(text)))


def news_anchors(terms, title, description):
    # The lead identifies shortened surnames in sports headlines. A one-word term
    # needs to be a proper name in the headline as well; partial hyphenated names fail.
    out = []
    for name in terms:
        if len(name) < 4 or not name_in(name, title+' '+description):
            continue
        if ' ' not in name and not any(token.casefold()==name and token[0].isupper()
                                       for token in re.findall(r"[\w-]+", title)):
            continue
        out.append(name)
    return tuple(out)


def confirmed_anchor(name, heading, paragraphs, markup):
    lead = ' '.join((heading,*paragraphs[:2]))
    if not name_in(name, lead):
        return False
    if ' ' in name:
        return True
    # A distinctive internal capital (e.g. a game brand), a publisher's team
    # identifier, or explicit company identification supports a one-word match.
    if any(word.casefold()==name and re.search(r'[a-z][A-Z]',word)
           for word in re.findall(r'[\w-]+',heading)):
        return True
    if re.search(r"\b(?:automaker|carmaker|manufacturer|company|retailer|publisher|developer)\s+"
                 +re.escape(name)+r"\b|\b"+re.escape(name)+r"\s+(?:inc\.|corp\.)", ' '.join(paragraphs), re.I):
        return True
    if markup.canonical.startswith('https://www.espn.com/'):
        return any(team.endswith(' '+name) and name_in(team,lead) for team in markup.team_names)
    return False


def spotlight_sections(get, title, anchors):
    # Xbox's Spotlight cards link straight to the studio. The empty Wire post
    # and its front-page card must have exactly the same displayed headline.
    front = 'https://news.xbox.com/en-us/'
    cards = Blocks(get(front).decode('utf-8'), {'a'}).rows
    links = {a.get('href','') for _,a,label in cards
             if key(label.rpartition('\n')[-1]) == key(title)}
    if len(links)!=1:
        return ()
    link = links.pop()
    studio = 'https://news.blizzard.com'
    match = re.fullmatch(r'https://news\.blizzard\.com/(?:en-us/)?article/(\d+)(?:/[a-z0-9-]+)?',link)
    if not match:
        return ()
    prefix = f'{studio}/en-us/article/{match[1]}'
    for _ in range(3):
        try:
            page = StoryBody(get(link))
            break
        except HTTPError as exc:
            if exc.code in (404,410):
                exc.close()
                return ()
            if exc.code not in (301,302,307,308):
                raise
            target = urljoin(link,exc.headers.get('Location',''))
            exc.close()
            if not re.fullmatch(re.escape(prefix)+r'(?:/[a-z0-9-]+)?',target) or target==link:
                return ()
            link = target
    else:
        return ()
    paragraphs = page.lines(page.paragraphs)
    years = re.findall(r'\b20\d{2}\b', title)
    if (not safe_text(title) or any(SENSITIVE_EVENT.search(p) for p in paragraphs[:2])
            or page.canonical!=link or not any(any(name_in(n,p) for n in anchors)
                                       and all(y in p for y in years) for p in paragraphs)):
        return ()
    return [('Studio report '+str(i),p,link,'Blizzard Entertainment') for i,p in enumerate(paragraphs[:16],1)
            if 35<=len(p)<=1800 and safe_text(p) and not SENSITIVE_EVENT.search(p)]


def publisher_news(get, now, terms, feed, publisher, *, held=frozenset()):
    if not terms:
        return ()
    raw = get(feed)
    if b'\0' in raw or re.search(br'<!\s*(DOCTYPE|ENTITY)', raw, re.I):
        raise ValueError('unsafe_news_feed')
    channel = ElementTree.fromstring(raw).find('channel')
    if channel is None:
        raise ValueError('missing_news_channel')
    rows, failures = [], []
    for item in channel.findall('item')[:50]:
        title = item.findtext('title') or ''
        description = unescape(re.sub('<[^>]+>', ' ', item.findtext('description') or ''))
        anchors = news_anchors(terms | held, title, description)
        if not terms.intersection(anchors) or SENSITIVE_EVENT.search(title+' '+description):
            continue
        url = (item.findtext('link') or '').split('?',1)[0]
        if not re.fullmatch(STORY_URLS[publisher], url):
            continue
        try:
            stamp = parsedate_to_datetime(item.findtext('pubDate') or '').timestamp()
        except (ValueError, TypeError, OverflowError):
            continue
        if not 0 <= now-stamp < 2*DAY:
            continue
        try:
            page = StoryBody(get(url))
        except (OSError, ValueError) as exc:
            if not isinstance(exc, HTTPError) or exc.code not in (404,410):
                failures.append(exc)
            continue
        headings, paragraphs = page.lines(page.headings), page.lines(page.paragraphs)
        if publisher=='BBC News' and re.fullmatch(STORY_URLS[publisher],page.canonical):
            if url.rsplit('/',1)[1]==page.canonical.rsplit('/',1)[1]:
                url=page.canonical
        if page.canonical != url or not headings:
            continue
        heading = headings[0]
        # Use only the opening that actually identifies the subject. No incidental
        # mentions from footers, related stories, or the rest of a long article.
        lead = ' '.join((heading, *paragraphs[:2]))
        anchors = tuple(n for n in anchors if confirmed_anchor(n,heading,paragraphs,page))
        if not terms.intersection(anchors) or SENSITIVE_EVENT.search(lead):
            continue
        sections = [('Report '+str(i), p) for i,p in enumerate(paragraphs[:20],1)
                    if 35 <= len(p) <= 1800 and safe_text(p)]
        if not sections:
            # Some wire announcements expose only a dated title. Resolve the publisher’s
            # own Spotlight link before making a long-form feature eligible.
            if paragraphs or publisher != 'Xbox Wire' or key(heading) != key(title):
                continue
            try:
                sections = spotlight_sections(get,heading,anchors)
            except (OSError, ValueError) as exc:
                failures.append(exc)
                continue
            if not sections:
                continue
        rows.append(event(heading, datetime.fromtimestamp(stamp,EASTERN).date().isoformat(),
                          url, publisher, sections, anchors, stamp+2*DAY))
    if failures and not any(rows):
        raise failures[0]
    return rows


def basketball_polls(get, now, terms):
    if not {'ap poll','ap top 25'}.intersection(terms):
        return ()
    editions = []
    for competition in ('mens','womens'):
        url = f'{ESPN}/basketball/{competition}-college-basketball/rankings'
        data = json.loads(get(url))
        poll = next((r for r in data['rankings'] if r.get('type')=='ap' and r.get('shortName')=='AP Poll'), None)
        if not poll:
            return ()
        stamp = datetime.fromisoformat(poll['date']).timestamp()
        updated = datetime.fromisoformat(poll['lastUpdated']).timestamp()
        if not 0<=now-stamp<2*DAY or updated>now:
            return ()
        ranks = poll['ranks']
        positions = [r['current'] for r in ranks]
        if (len(ranks)<25 or positions[0]!=1 or positions[-1]>25 or any(pos!=positions[i-1] and pos!=i+1
                for i,pos in enumerate(positions) if i) or len({r['team']['id'] for r in ranks})!=len(ranks)):
            return ()
        year = poll['season']['year']
        week = poll['occurrence']['number']
        phase = poll['season']['type']['type']
        poll_id = str(poll['id'])
        if not all(type(v) is int and v>0 for v in (year, week, phase)) or not poll_id.isdecimal():
            return ()
        url = (f'https://www.espn.com/{competition}-college-basketball/rankings/_/week/{week}'
               f'/year/{year}/seasontype/{phase}/poll/{poll_id}')
        label = "Men's" if competition=='mens' else "Women's"
        section = [(label+' poll entries '+str(i+1)+' to '+str(min(i+5,len(ranks))),
                    ' | '.join(f"{r['team']['location']}: rank {r['current']}, previous {r['previous']}, "
                               f"{r['points']:g} points, {r['firstPlaceVotes']} first-place votes, record {r['recordSummary']}"
                               for r in ranks[i:i+5]),url,'ESPN') for i in range(0,len(ranks),5)]
        editions.append((stamp,section,url))
    (stamp,men,url),(other,women,_) = editions
    if stamp!=other:
        return ()
    day = datetime.fromtimestamp(stamp,EASTERN).date()
    return (event('College basketball AP Top 25 polls for '+day.strftime('%B %d, %Y'),day.isoformat(),url,'ESPN',
                  men+women,('AP Poll','AP Top 25'),stamp+2*DAY),)


def recent_offer(fact, now):
    if fact.kind not in ('reported_preview','rematch_preview','tv_listing','club_fixture',
                         'basketball_box','championship_listing','broadcast_listing'):
        return False
    try:
        day = datetime.fromisoformat(fact.detail).date()
    except (TypeError, ValueError):
        return False
    age = (datetime.fromtimestamp(now,EASTERN).date()-day).days
    return -1 <= age <= 2


def reported_game(report, games):
    """A game recap and its box score may arrive under different trend names."""
    if report.edition.publisher!='ESPN' or '/story/_/id/' not in report.edition.url:
        return report
    lead = report.source_sections[0][1]
    # Incidental mentions in a personnel/profile story do not turn it into a recap.
    result_title = re.search(r'\b(?:wins?|victory|loss|beats?|defeats?|edges?|routs?|outlasts?)\b',report.edition.title,re.I)
    if not result_title or not re.search(r'\b(?:beat|defeated|edged|routed|outlasted|prevailed over)\b',lead,re.I):
        return report
    for game in games:
        day = datetime.fromisoformat(game.edition.date)
        if not 0 <= (datetime.fromisoformat(report.edition.date)-day).days <= 1:
            continue
        teams, scores = [], []
        for heading, body, *_ in game.source_sections[:2]:
            outcome = re.search(r'final score (\d+)\.',body)
            if heading.endswith(' score') and outcome:
                teams.append(heading.removesuffix(' score'))
                scores.append(outcome[1])
        if len(scores)!=2 or not all(name_in(key(team),lead) for team in teams):
            continue
        pair = r'\s*(?:[-–—]|to)\s*'
        if any(re.search(r'\b'+a+pair+b+r'\b',lead) for a,b in (scores,scores[::-1])):
            return game
    return report


def transfer_consensus(name, choices):
    """Join two reports of the same player's plan at the same school."""
    if len(choices)!=2:
        return choices
    by_publisher = {a.edition.publisher:a for a in choices.values()}
    if set(by_publisher)!={'On3','ESPN'}:
        return choices
    transfer,report = by_publisher['On3'],by_publisher['ESPN']
    lead = transfer.source_sections[0][1]
    school = re.search(r' for (.+?), plans to enter the NCAA transfer portal',lead)
    news = report.source_sections[0][1]
    if (not school or not name_in(school[1].casefold(),news) or not re.search(
            re.escape(name)+r' plans to enter the (?:ncaa )?transfer portal',news,re.I)
            or transfer.edition.date!=report.edition.date):
        return choices
    edition = replace(transfer.edition,references=tuple(dict.fromkeys((*transfer.edition.references,report.edition.url))))
    combined = replace(transfer,edition=edition,source_sections=(*transfer.source_sections,report.source_sections[0]),
                       expires=min(transfer.expires,report.expires))
    return {edition.url:combined}


class Index:
    def __init__(self):
        self.cache = {}

    def select(self, observations, held, get, now, slot_end, research, *, discovery='x_us'):
        observations = [row for row in observations if 0 <= now-row[2] < 4*3600
                        and (discovery == 'x_us' or row[3] is not None and 0 <= now-row[3] < 4*3600)]
        if not observations or slot_end<=now:
            return (), {}, {}
        # Matching happens locally. Follow-up URLs use identifiers acquired from the publishers.
        poll = observations[0][4]
        indexed = {key(row[0]):row for row in observations}
        terms = set(indexed)-held
        providers = {'golden_globes':awards,'fa_draw':draws,'tvmaze':television,
                     'federal_register':public_notices, 'on3':transfers, 'espn_ap_polls':basketball_polls}
        providers.update({name: (lambda get, now, terms, f=feed, p=publisher: publisher_news(get,now,terms,f,p,held=held))
                          for name,(feed,publisher) in NEWS_FEEDS.items()})
        providers.update({s:(lambda get,now,terms,s=s:sports(get,now,terms,s)) for s in LEAGUES})
        matched = defaultdict(dict)
        games = []
        health = {}
        for source, loader in providers.items():
            cached = self.cache.get(source)
            if research and (not cached or cached[0]!=poll or now>=cached[1]):
                try:
                    records = tuple(r for r in loader(get,now,terms) if r)
                    cached = poll, now+1200,records,'ok',now+1380
                except Exception as exc:
                    # A failed fetch does not retract a published final result. Keep it for one retry
                    # window on the same poll. A successful empty response always withdraws it.
                    prior = cached if cached and cached[0]==poll and now<cached[4] else None
                    cached = poll, now+180,prior[2] if prior else (),type(exc).__name__,prior[4] if prior else now+180
                self.cache[source] = cached
            if not cached or cached[0]!=poll or now>=cached[4]:
                continue
            health[source] = {'outcome':cached[3],'next_due':cached[1]}
            for item in cached[2]:
                if item.article.expires<=now or held.intersection((*item.anchors,*(n for n,_ in item.qualifiers))):
                    continue
                if source in LEAGUES:
                    games.append(item.article)
                exact = terms.intersection(item.anchors)
                weak = [(name,entity) for name,entity in item.qualifiers if name in terms]
                if exact or len({n for n,_ in weak})>=2 and len({entity for _,entity in weak})>=2:
                    for name in exact.union(n for n,_ in weak):
                        matched[name][item.article.edition.url] = item.article
        articles, ranks, decisions = {}, defaultdict(list), {}
        for name, row in indexed.items():
            coverage = (reported_game(a,games) for a in matched[name].values())
            choices = transfer_consensus(name,{a.edition.url:a for a in coverage})
            decisions[row[1]] = 'safety_hold' if name in held else 'ambiguous' if len(choices)>1 else 'no_verified_event'
            if len(choices)==1:
                url,article = next(iter(choices.items()))
                ranks[url].append(row[1])
                articles[url] = article
                decisions[row[1]] = 'matched' if len(ranks[url])==1 else 'same_event'
        observed = observations[0][2]
        result = []
        for url, values in ranks.items():
            if discovery == 'x_us':
                provenance = dict(discovery=discovery, x_poll=poll, x_observed=observed, x_ranks=tuple(values))
                expires = observed + 4*3600
            else:
                rows = [r for r in observations if r[1] in values]
                provenance = dict(discovery=discovery, google_poll=poll, google_observed=observed,
                                  google_ranks=tuple(values), trend=rows[0][0])
                expires = min(r[3] for r in rows) + 4*3600
            result.append(replace(articles[url], **provenance, expires=min(articles[url].expires, expires, slot_end)))
        return tuple(result), decisions, health


def supported_copy(article, speech):
    """Reject specific false inferences from lists, before requesting editorial approval."""
    publisher = article.edition.publisher
    if publisher=='The Football Association':
        # The numbered pairings specify opponents. They do not specify a venue or an outcome.
        return not re.search(r'\b(?:will host|hosts|will welcome|beat|defeated|won against)\b',speech,re.I)
    if publisher!='Golden Globes':
        return True
    if re.search(r'\b(?:dominated ticket sales|box office receipts|won the award|took home the award)\b',speech,re.I):
        return False
    # The official work titles include articles. A word dropped from a multiword title
    # can change which work is being named, even if a language model approved the prose.
    work_titles = set()
    for _, evidence, *_ in article.source_sections:
        for name in evidence.removeprefix('Nominees, not winners: ').split(', '):
            title = name.partition(' (')[0].strip()
            if title:
                work_titles.add(title.casefold())
    for title in work_titles:
        words = title.split()
        for i,word in enumerate(words[1:-1],1):
            if word in ('a','an','the'):
                abbreviated = ' '.join(words[:i]+words[i+1:])
                if abbreviated not in work_titles and re.search(r'(?<!\w)'+re.escape(abbreviated)+r'(?!\w)',speech,re.I):
                    return False
    return True
