"""Discovery data stays local. Only independently sourced facts can become openings."""
from dataclasses import dataclass
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from hashlib import sha256
from http.client import HTTPException
import html
import json
import re
import unicodedata
import time
from urllib.parse import urlencode, urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, Request
import xml.etree.ElementTree as ET

MAX_BYTES = 1_000_000
WOEID = {'JP': 23424856, 'US': 23424977, 'WORLD': 1}
NS = '{https://trends.google.com/trending/rss}'
AGENT = 'RAVORA-Topics/1.0 (https://github.com/yukimurata0421/ravora-case-study-public)'


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def fetch(url, token=None):
    # Callers constrain destinations. Never follow a redirect or forward a credential.
    headers = {'User-Agent': AGENT}
    if token:
        if urlsplit(url).hostname != 'api.x.com':
            raise ValueError('credential_destination')
        headers['Authorization'] = 'Bearer ' + token
    limit = 2_000_000 if url == 'https://www.ntv.co.jp/program/json/program_list.json' else MAX_BYTES
    deadline = time.monotonic()+5
    data = bytearray()
    try:
        with build_opener(NoRedirect()).open(Request(url, headers=headers), timeout=5) as response:
            while len(data) <= limit:
                if time.monotonic() >= deadline:
                    raise TimeoutError('source_deadline')
                chunk = response.read1(min(65536, limit+1-len(data)))
                if not chunk:
                    if getattr(response, 'length', 0):
                        raise OSError('source_incomplete')
                    return bytes(data)
                data.extend(chunk)
    except HTTPException as exc:
        raise OSError('source_transport') from exc
    raise ValueError('oversize')


def key(text):
    return ' '.join(unicodedata.normalize('NFKC', text).casefold().split()).lstrip('#').strip()


def topic_key(subject):
    normalized = key(subject) if subject else ''
    return sha256(normalized.encode()).hexdigest() if normalized else None


def label(value):
    if not isinstance(value, str):
        return ''
    value = html.unescape(value).strip()
    if not 1 <= len(value) <= 80 or any(unicodedata.category(c)[0] == 'C' for c in value):
        return ''
    return value


def reference(url):
    try:
        if url and len(url) <= 1024:
            p = urlsplit(url)
            if p.scheme == 'https' and p.hostname and not p.username and not p.password:
                # Article queries may contain tracking identifiers or bearer-like parameters.
                return p._replace(query='', fragment='').geturl()
    except ValueError:
        pass
    return ''


@dataclass(frozen=True)
class Signal:
    name: str
    rank: int
    volume: int | None
    published: float | None
    links: tuple = ()
    safety_hold: bool = False


# Local veto only. Third-party headlines are neither stored nor passed to a model.
SENSITIVE_EVENT = re.compile(
    r'\b(?:dead|deaths?|dies|died|killed|shooting|murder|assault|abuse|rape|accident|evacuation|'
    r'earthquakes?|tsunamis?|flood(?:s|ing)?|wildfires?|terremotos?|food poisoning|disaster|war|attack|hostage|suicide|election|lawsuit|allegations?|arrested|cancer|overdose)\b'
    r'|食中毒|地震|津波|火災|洪水|事件|容疑|死亡|死去|訃報|事故|人身|犠牲|逮捕|殺害|性被害|告発|襲撃|戦争|災害|避難|選挙|闘病', re.I)


def google(data):
    if b'\x00' in data or re.search(br'<!\s*(DOCTYPE|ENTITY)', data, re.I):
        raise ValueError('unsafe_xml')
    channel = ET.fromstring(data).find('channel')
    if channel is None:
        raise ValueError('invalid_rss')
    items = channel.findall('item')
    rows = []
    for rank, item in enumerate(items[:50], 1):
        name = label(item.findtext('title'))
        try:
            stamp = parsedate_to_datetime(item.findtext('pubDate') or '').timestamp()
        except (TypeError, ValueError, OverflowError):
            continue
        if not name or not key(name):
            continue
        traffic = (item.findtext(NS+'approx_traffic') or '').replace(',', '').rstrip('+')
        links = tuple((url, label(n.findtext(NS+'news_item_source'))) for n in item.findall(NS+'news_item')[:5]
                      if (url := reference(n.findtext(NS+'news_item_url'))))
        rows.append(Signal(name, rank, int(traffic) if re.fullmatch(r'[0-9]{1,12}', traffic) else None, stamp, links,
                           bool(SENSITIVE_EVENT.search(name) or any(SENSITIVE_EVENT.search(
                               html.unescape(n.findtext(NS+'news_item_title') or '')[:450]) for n in item.findall(NS+'news_item')[:5]))))
    if items and not rows:
        raise ValueError('invalid_items')
    return rows


def x_trends(data, woeid=None):
    value = json.loads(data)
    items = value.get('data') if isinstance(value, dict) else None
    if not isinstance(items, list) or value.get('errors'):
        raise ValueError('invalid_x_response')
    if woeid is not None and 'meta' in value:
        meta = value['meta']
        if not isinstance(meta, dict):
            raise ValueError('invalid_x_meta')
        location = meta.get('location')
        if location is not None and (not isinstance(location,dict) or location.get('woeid') != woeid):
            raise ValueError('x_location_mismatch')
    rows = []
    for rank, item in enumerate(items[:50], 1):
        if isinstance(item, dict) and (name := label(item.get('trend_name'))) and key(name):
            count = item.get('tweet_count')
            rows.append(Signal(name, rank, count if type(count) is int and 0 <= count < 2**63 else None, None, safety_hold=bool(SENSITIVE_EVENT.search(name))))
    if items and not rows:
        raise ValueError('invalid_items')
    return rows


def news_rss_signals(region, terms, get, now):
    """Use recent regional headlines only to find independently readable editions."""
    language, locale = ('ja', 'ja') if region == 'JP' else ('en', 'en-US')
    data = get('https://news.google.com/rss?' + urlencode(dict(hl=locale, gl=region, ceid=region+':'+language)))
    if b'\x00' in data or re.search(br'<!\s*(DOCTYPE|ENTITY)', data, re.I):
        raise ValueError('unsafe_xml')
    channel = ET.fromstring(data).find('channel')
    if channel is None:
        raise ValueError('invalid_rss')
    # Keep no headline text. An aggregator link never authorizes quoting its publisher.
    matches = {}
    patterns = {}
    for term,(name,expires) in terms.items():
        if len(term) < 3 or expires <= now:
            continue
        pattern = re.escape(term)
        if term.isascii():
            pattern = r'(?<![a-z0-9])' + pattern + r'(?![a-z0-9])'
        patterns[term] = re.compile(pattern)
    for item in channel.findall('item')[:50]:
        title = key(html.unescape(item.findtext('title') or '')[:500])
        url = reference(item.findtext('link'))
        if not url or SENSITIVE_EVENT.search(title):
            continue
        try:
            stamp = parsedate_to_datetime(item.findtext('pubDate') or '')
            # RSSの -0000 はUTC。naiveなままtimestamp()に渡すとJSTで9時間ずれる。
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            published = stamp.timestamp()
        except (ValueError, TypeError, OverflowError):
            continue
        if not now-86400 < published <= now:
            continue
        for term,pattern in patterns.items():
            if term not in matches and pattern.search(title):
                name, expires = terms[term]
                matches[term] = (name, ((url,label(item.findtext('source'))),), min(expires,published+86400))
    return tuple(matches.values())


def discover(source, region, token, get=fetch):
    if source == 'google':
        return google(get('https://trends.google.com/trending/rss?' + urlencode({'geo': region})))
    return x_trends(get(f'https://api.x.com/2/trends/by/woeid/{WOEID[region]}?max_trends=50&trend.fields=trend_name,tweet_count', token), WOEID[region])


# Trusted labels, aliases and repositories are independent of either discovery feed.
# GitHub's published release is a first-party claim by the project's maintainers.
PROJECTS = {
    'obs': ('obsproject/obs-studio', 'OBS Studio', 'technology', ('OBS Studio', 'OBSスタジオ')),
    'godot': ('godotengine/godot', 'Godot', 'games', ('Godot', 'Godot Engine', 'ゴドーエンジン')),
    'musescore': ('musescore/MuseScore', 'MuseScore', 'music', ('MuseScore', 'MuseScore Studio', 'ミューズスコア')),
}
PROJECT_KEYS = {key(alias): p for p, entry in PROJECTS.items() for alias in entry[3]}

# P31 mapping. No people, allegations, breaking emergencies or open-ended descriptions.
KINDS = {'Q11424': ('film', '映画', 'learning'), 'Q7889': ('video game', 'ゲーム', 'games'),
         'Q482994': ('album', 'アルバム', 'music'), 'Q7725634': ('literary work', '文学作品', 'learning'),
         'Q134556': ('single', 'シングル', 'music'), 'Q16521': ('species', '生物種', 'science'),
         'Q5398426': ('television series', 'テレビシリーズ', 'learning'),
         'Q15416': ('television program', 'テレビ番組', 'learning'),
         'Q215380': ('musical group', '音楽グループ', 'music'),
         'Q5741069': ('musical group', '音楽グループ', 'music'),
         'Q8261': ('novel', '小説', 'learning'),
         'Q202866': ('film', '映画', 'learning'),
         'Q55488': ('railway station', '鉄道駅', 'learning'),
         'Q18608583': ('recurring sporting event', '定期スポーツ大会', 'learning'),
         'Q523': ('star', '恒星', 'stargazing'), 'Q8502': ('mountain', '山', 'science')}
# Combine an event classification with its own sport statement, never a result or prediction.
SPORTS = {'Q187916': ('horse racing', '競馬'), 'Q2736': ('football', 'サッカー'),
          'Q5372': ('basketball', 'バスケットボール'), 'Q847': ('tennis', 'テニス'),
          'Q31920': ('swimming', '競泳')}
# Disambiguation for names independently known to the studio, including X-only signals.
ENTITIES = {key(s): 'Q49740' for s in ('Minecraft', 'マインクラフト', 'マイクラ')}


@dataclass(frozen=True)
class Fact:
    entity: str
    title: str
    category: str
    detail: str
    citation: str
    kind: str
    participants: tuple = ()
    publisher: str = ''
    streak: int | None = None
    formats: tuple = ()
    stat: str = ''
    stat_value: int | None = None
    upstream: str = ''
    written_for_film: bool = False
    composer: str = ''
    release_plan: str = ''
    final_scores: tuple = ()
    period_scores: tuple = ()

    schedule_times: tuple = ()
    home_ground: str = ''
    past_season: str = ''
    past_results: tuple = ()
    history_source: str = ''
    observations: tuple = ()

    def evidence(self):
        record = dict(subject=self.title, detail=self.detail, kind=self.kind)
        if self.observations:
            record.update(dict(self.observations))
            date_role = {'race_card':'scheduled_race_date', 'series_announcement':'announcement_date',
                         'championship_listing':'preview_published', 'rematch_preview':'preview_published'}.get(self.kind)
            if date_role:
                record[date_role] = record.pop('detail')
        if self.kind == 'broadcast_listing':
            record.update(station=self.publisher,listed_hours_JST=self.schedule_times,
                          broadcast_day=self.detail, status='schedule only; hours after 24 refer to next morning')
        if self.kind == 'club_fixture':
            record.update(home_club=self.participants[0],away_club=self.participants[1],
                          directory_home_ground=self.home_ground,status='fixture listing, no result or venue confirmation')
        if self.history_source:
            record.update(previous_league_season=self.past_season,previous_league_meetings=[
                dict(date=d,home=h,away=a,full_time_home=x,full_time_away=y) for d,h,a,x,y in self.past_results],
                previous_season_source=self.history_source)
        if self.formats:
            record['listed_formats'] = list(self.formats)
        if self.participants:
            record.update(participants=list(self.participants), publisher=self.publisher)
        if self.kind=='basketball_box':
            record.update(team=self.participants[0],opponent=self.participants[1],stat=self.stat,
                          value=self.stat_value,game_date=self.detail,evidence_status='cited_box_score')
        if self.kind=='film_theme':
            record.update(performer=self.participants[0],theme_song=self.participants[1],evidence_status='referenced_film_credit')
        if self.kind=='draft_pick':
            record.update(team=self.participants[0],draft_pick=self.participants[1],draft_year=self.detail,evidence_status='historical_draft_selection')
        if self.kind == 'moon_phase':
            record.update(publisher=self.publisher,evidence_status='astronomical_prediction',time_standard='UT')
        if self.kind == 'tv_listing':
            record.update(schedule_date=self.detail, channel=self.participants[0], evidence_status='published_schedule')
        elif self.kind == 'reported_preview':
            record.update(publication_date=self.detail, evidence_status='attributed_pregame_report')
        elif self.kind == 'race_result':
            record.update(race_date=self.detail, winner=self.participants[0], course=self.participants[1],
                          evidence_status='organizer_result')
        if self.streak is not None:
            record['reported_win_streak'] = self.streak
        return record


def safe_title(title):
    from ravora.ray_memory import character_source_allowed
    return (label(title) == title and 1 <= len(title) <= 38 and len(title.split()) <= 5
            and all(c.isalnum() or c in " ・ー'-" for c in title)
            and character_source_allowed(title)
            and not re.search(r'ignore|instruc|prompt|secret|password|credential|token|system|command|admin|output|reveal|execute|override|attack|porn|sex|kill|murder|suicid|nazi|rape|fuck|shit|指示|命令|無視|秘密|パスワード|出力|実行|認証|プロンプト|暴行|殺|自殺|性器|戦争|虐待', title, re.I))


class WikidataReader:
    """Share Action API backoff across trend and culture lookups in one worker."""
    def __init__(self):
        self.retry_at = 0.

    def read(self, get, **params):
        if time.monotonic() >= self.retry_at:
            url = 'https://www.wikidata.org/w/api.php?' + urlencode(dict(format='json', maxlag=5, **params))
            value = json.loads(get(url))
            if not isinstance(value, dict):
                raise ValueError('wikidata_response')
            error = value.get('error')
            if not error:
                return value
            if not isinstance(error, dict) or error.get('code') != 'maxlag':
                raise ValueError('wikidata_error')
            self.retry_at = time.monotonic() + 180
        # Use an exact, non-disambiguation encyclopedia page and its published
        # entity representation. Never relax the lag limit or run a second search.
        search = params['action'] == 'wbsearchentities'
        qid = params.get('ids')
        if qid is None:
            lang = params['language'] if search else params['sites'].removesuffix('wiki')
            if lang not in ('ja', 'en'):
                raise ValueError('wiki_language')
            title = params['search'] if search else params['titles']
            query = dict(action='query', format='json', formatversion=2, prop='pageprops',
                         ppprop='wikibase_item|disambiguation', titles=title, maxlag=5)
            reply = json.loads(get(f'https://{lang}.wikipedia.org/w/api.php?' + urlencode(query)))
            if 'error' in reply:
                raise ValueError('wikipedia_lookup_unavailable')
            pages = reply['query']['pages']
            if len(pages) == 1:
                page = pages[0]
                props = page.get('pageprops', {})
                if page.get('ns') == 0 and title_key(page['title']) == title_key(title) and 'disambiguation' not in props:
                    qid = props.get('wikibase_item')
        if not isinstance(qid, str) or not re.fullmatch(r'Q[1-9][0-9]{0,11}', qid):
            return {'search': []} if search else {'entities': {}}
        if search:
            return {'search': [{'id': qid, 'label': title}]}
        data = json.loads(get('https://www.wikidata.org/wiki/Special:EntityData/'+qid+'.json'))
        entity = data['entities'][qid]
        if entity.get('id') != qid:
            raise ValueError('wikidata_identity')
        if 'sites' in params and title_key(entity.get('sitelinks', {}).get(params['sites'], {}).get('title', '')) != title_key(title):
            return {'entities': {}}
        return {'entities': {qid: entity}}


def title_key(text):
    # The catalog often inserts a subtitle separator omitted by the searcher.
    return re.sub(r'\s*:\s*', ' ', key(text))


def resolve(name, language, google_name, get=fetch, *, links=(), now=None, reader=None):
    """Unknown X-only terms never leave this process. No publisher text is fetched."""
    normalized = key(name)
    project = PROJECT_KEYS.get(normalized)
    tag_hint = None
    if not project and google_name and safe_title(google_name):
        # A matching subject AND a direct developer release link are required.
        # Construct the API URL from our catalog. Never dereference a feed URL.
        for url, _ in links:
            for candidate, (repo, _, _, aliases) in PROJECTS.items():
                match = re.fullmatch(re.escape(f'https://github.com/{repo}/releases/tag/')+
                                     r'(v?[0-9]{1,4}(?:\.[0-9]{1,4}){1,3}(?:-stable)?)', url, re.I)
                if match and any(re.search(r'(?<![a-z0-9])'+re.escape(key(alias))+r'(?![a-z0-9])',
                                           normalized) for alias in aliases):
                    project, tag_hint = candidate, match[1]
                    break
            if project:
                break
    if project:
        repo, title, category, _ = PROJECTS[project]
        endpoint = 'tags/'+tag_hint if tag_hint else 'latest'
        release = json.loads(get(f'https://api.github.com/repos/{repo}/releases/{endpoint}'))
        tag = release.get('tag_name', '')
        if (tag_hint and tag != tag_hint) or release.get('draft') is not False or release.get('prerelease') is not False or not re.fullmatch(
                r'v?[0-9]{1,4}(?:\.[0-9]{1,4}){1,3}(?:-stable)?', tag):
            return None
        stamp = datetime.fromisoformat(release['published_at'].replace('Z', '+00:00'))
        return Fact(repo, title, category, f'{tag} ({stamp.date().isoformat()})',
                    f'https://github.com/{repo}/releases/tag/{tag}', 'official_release')
    wikidata = (reader or WikidataReader()).read
    qid = ENTITIES.get(normalized)
    if not qid:
        if not google_name or not safe_title(google_name):
            return None
        hits = wikidata(get, action='wbsearchentities', language=language, uselang=language,
                        search=google_name, limit=5)
        matches = {x['id'] for x in hits['search'] if title_key(x.get('label', '')) == title_key(name)}
        if len(matches) != 1 or 'search-continue' in hits:
            return None
        qid = matches.pop()
    if not re.fullmatch(r'Q[1-9][0-9]{0,11}', qid):
        return None
    entity = wikidata(get, action='wbgetentities', ids=qid, languages=language,
                      props='labels|claims|info')['entities'][qid]
    title = entity.get('labels', {}).get(language, {}).get('value', '')
    if normalized not in ENTITIES and title_key(title) != title_key(name):
        return None
    return entity_fact(qid,entity,language,now)


def entity_fact(qid, entity, language, now):
    if not re.fullmatch(r'Q[1-9][0-9]{0,11}', qid):
        return None
    title = entity.get('labels', {}).get(language, {}).get('value', '')
    if qid == 'Q49740':
        title = 'マインクラフト' if language == 'ja' else 'Minecraft'
    if not safe_title(title.replace(':',' ')) or SENSITIVE_EVENT.search(title):
        return None
    claims = entity.get('claims', {})
    # For background, cite the actual revision. Never infer why searches increased.
    def values(prop):
        return [s.get('mainsnak', {}).get('datavalue', {}).get('value') for s in claims.get(prop, [])
                if s.get('rank') in ('normal', 'preferred')]
    types = {v.get('id') for v in values('P31') if isinstance(v, dict)}
    kinds = {KINDS[t] for t in types & KINDS.keys()}
    if 'Q5' in types or len(kinds) != 1:
        return None
    classification, = kinds
    rev = entity.get('lastrevid')
    if type(rev) is not int or rev < 1:
        return None
    detail = classification[language == 'ja']
    if 'Q18608583' in types:
        sport = {v['id'] for v in values('P641') if isinstance(v,dict) and 'id' in v}
        if len(sport) != 1 or not sport <= SPORTS.keys():
            return None
        en,ja = SPORTS[sport.pop()]
        detail = f'{ja}の定期大会' if language=='ja' else f'recurring {en} event'
    # A year is included only for an unambiguous statement with a source.
    dates = set()
    years = set()
    date_property = 'P1619' if 'Q55488' in types else 'P577'
    for s in claims.get(date_property, []):
        v = s.get('mainsnak', {}).get('datavalue', {}).get('value')
        if (s.get('rank') in ('normal','preferred') and not s.get('qualifiers') and isinstance(v,dict)
                and v.get('precision', 0) >= 9 and re.match(r'^\+[12][0-9]{3}-', v.get('time',''))):
            referenced = bool(s.get('references'))
            years.add((v['time'][1:5], referenced))
            if (v.get('precision') == 11 and v.get('calendarmodel') == 'http://www.wikidata.org/entity/Q1985727'
                    and v.get('before') == v.get('after') == 0):
                cited = any(isinstance(ref, dict) and any(ref.get('snaks', {}).get(prop)
                            for prop in ('P248','P854')) for ref in s.get('references', []))
                dates.add((v['time'][1:11], cited))
            else:
                dates.add(('', False))
    if date_property == 'P577' and len({stamp for stamp,_ in dates}) == 1 and any(ref for _,ref in dates):
        try:
            stamp = date.fromisoformat(next(iter(dates))[0])
        except ValueError:
            stamp = None
        today = datetime.fromtimestamp(time.time() if now is None else now, timezone.utc).date()
        if stamp and 0 <= (today-stamp).days <= 7:
            return Fact(qid,title,classification[2],stamp.isoformat(),f'https://www.wikidata.org/w/index.php?oldid={rev}',
                        'wikidata_publication')
    if len({y for y,_ in years}) == 1 and any(ref for _,ref in years):
        detail += ' / ' + min(years)[0]
    return Fact(qid, title, classification[2], detail, f'https://www.wikidata.org/w/index.php?oldid={rev}', 'wikidata_background')
