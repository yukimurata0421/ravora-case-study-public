"""Find dated issuer records for a Japanese X observation, using public search as discovery."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime
from difflib import SequenceMatcher
from http.client import HTTPSConnection, HTTPException
from ipaddress import ip_address
from itertools import zip_longest
from functools import lru_cache
import json
import re
import socket
import ssl
import time
import unicodedata
import xml.etree.ElementTree as ET
from urllib.parse import urlencode, urljoin, urlsplit

from bs4 import BeautifulSoup

from ravora.article_reading import Article, safe_text
from ravora.japanese_announcements import DAY, JST, article, text
from ravora import world_sources

SEARCH = 'https://search.yahoo.co.jp/'
PRESS = re.compile(r'/main/html/rd/p/\d+\.\d+\.html$')
RECORD = re.compile(r'press|release|/news|/topics|/houdou|/joho|/oshirase|/data/|/information|/report', re.I)
DATE = re.compile(r'(20\d\d)[年./-](\d\d?)[月./-](\d\d?)日?')
REDACT = re.compile(r'プライバシー|個人情報|お問い合わせ|フォロー|Cookie|ログイン|https?://|©', re.I)
SENSITIVE = re.compile(world_sources.SENSITIVE_EVENT.pattern + r'|訃報|逝去|ご冥福|ご逝去|ご永眠', re.I)


def normalize(value):
    return re.sub(r'[^a-z0-9ぁ-ゖァ-ヺー一-龯]', '', unicodedata.normalize('NFKC', re.sub(r'\t(?:START|END)\t', '', value)).casefold())


def clean_url(url):
    try:
        parts = urlsplit(url)
        if (parts.scheme == 'https' and not parts.username and not parts.password and not parts.port
                and len(url) <= 1000 and url.isascii() and not re.search(r'[\s\\\x00-\x1f]', url)
                and re.fullmatch(r'(?:[a-z0-9-]+\.)+[a-z]{2,}', parts.hostname or '')):
            return parts._replace(fragment='').geturl()
    except ValueError:
        pass
    return ''


def fetch_public(url):
    """Pin the public address to the TLS connection. Never send credentials or follow redirects."""
    if not clean_url(url):
        raise ValueError('source_url')
    parts = urlsplit(url)
    host = parts.hostname
    addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    if not addresses or any(not addr.is_global or addr.is_multicast
                            for addr in (ip_address(row[4][0]) for row in addresses)):
        raise ValueError('source_address')
    family, kind, proto, _, address = addresses[0]
    deadline = time.monotonic() + 5
    connection = HTTPSConnection(host, timeout=5)
    try:
        with socket.socket(family, kind, proto) as raw:
            raw.settimeout(5)
            raw.connect(address)
            connection.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
            connection.request('GET', parts.path + ('?' + parts.query if parts.query else ''),
                               headers={'User-Agent': world_sources.AGENT, 'Accept-Encoding': 'identity'})
            response = connection.getresponse()
            if response.status != 200 or 'html' not in response.getheader('Content-Type', '').lower():
                raise OSError('source_response')
            data = bytearray()
            while len(data) <= 2_000_000 and time.monotonic() < deadline:
                block = response.read1(65536)
                if not block:
                    if response.length:
                        raise OSError('source_incomplete')
                    return bytes(data)
                data.extend(block)
            raise OSError('source_limit')
    except HTTPException as exc:
        raise OSError('source_response') from exc
    finally:
        connection.close()


def parse(data):
    return BeautifulSoup(data, 'html.parser', from_encoding='utf-8')


def posts(get, name, observed):
    tick = int(observed)
    query = urlencode(dict(p=name, since=tick-21600, until=tick))
    doc = parse(get(SEARCH+'realtime/search?'+query))
    script = doc.select_one('script#__NEXT_DATA__')
    if not script:
        raise ValueError('context_response')
    timeline = json.loads(script.string)['props']['pageProps']['pageData']['timeline']
    entries = timeline.get('entry') or []
    if not isinstance(entries,list):
        raise ValueError('context_response')
    return [e for e in entries if isinstance(e,dict) and e.get('userId')
            and isinstance(e.get('displayTextBody'),str)
            and str(e.get('createdAt','')).isdigit() and tick-21600<=int(e['createdAt'])<=tick]


def search(get, query):
    doc = parse(get(SEARCH+'search?'+urlencode({'p':query})))
    if not doc.select_one('#web'):
        raise ValueError('search_response')
    return [a['href'] for a in doc.select('#web ol > li > a[href]')]


def bing(get, query):
    params = urlencode(dict(format='rss', setlang='ja', cc='JP', q=query+' 公式'))
    data = get('https://www.bing.com/search?'+params)
    if re.search(b'<!\\s*(DOCTYPE|ENTITY)', data, re.I):
        raise ValueError('search_response')
    channel = ET.fromstring(data).find('channel')
    if channel is None:
        raise ValueError('search_response')
    return [item.text or '' for item in channel.findall('item/link')]


def releases(get, query):
    # Use a distinctive fragment when the trend is a campaign slogan or a compound hashtag.
    parts = re.split(r'[_＃#]|(?<=[ァ-ヺー])(?=[一-龯])|(?<=[一-龯ァ-ヺー])[はでのが]|(?:さん|ちゃん)$', query)
    term = max((p for p in parts if p), key=len, default=query)
    params = urlencode(dict(run='html',page='searchkey',search_word=term))
    doc = parse(get('https://prtimes.jp/main/action.php?'+params))
    if not doc.select_one('main') or 'リリース' not in text(doc.title):
        raise ValueError('search_response')
    urls = []
    for a in doc.select('a[href*="/main/html/rd/p/"]'):
        headline = normalize(text(a))
        overlap = SequenceMatcher(None,normalize(query),headline,autojunk=False).find_longest_match().size
        if overlap >= min(4,len(normalize(term))):
            urls.append(urljoin('https://prtimes.jp/',a['href']))
    return urls


def public_record(url):
    if not clean_url(url):
        return False
    parts = urlsplit(url)
    host = parts.hostname
    if host == 'prtimes.jp':
        return bool(PRESS.fullmatch(parts.path))
    return host.endswith(('.go.jp', '.lg.jp', '.ac.jp')) or bool(RECORD.search(parts.path))


def metadata(doc, field):
    node = doc.find('meta', property=field) or doc.find('meta', attrs={'name':field})
    return node.get('content', '').strip() if node else ''


def publication(doc, body, exact_link):
    raw = metadata(doc, 'article:published_time') or metadata(doc, 'datePublished')
    node = doc.select_one('[itemprop=datePublished], time[datetime]')
    if not raw and node:
        raw = node.get('datetime') or node.get('content') or text(node)
    if raw:
        try:
            when = datetime.fromisoformat(raw.replace('Z', '+00:00'))
            when = when if when.tzinfo else when.replace(tzinfo=JST)
            if len(raw.strip()) == 10 and not exact_link:
                when = when.replace(hour=23, minute=59, second=59)
            return when
        except ValueError:
            pass
    node = doc.select_one('.date, .news-date, .newsDate, .release-date, .post_date')
    byline = doc.select_one('.publisherInf, [class*=publishDate]')
    date_text = raw or text(node) or text(byline)
    date_text = re.sub(r'令和(元|[0-9]+)年',lambda m:str(2018+(1 if m[1]=='元' else int(m[1])))+'年',date_text)
    match = DATE.search(date_text)
    if match:
        y, m, d = map(int, match.groups())
        return datetime(y,m,d,0 if exact_link else 23,0 if exact_link else 59,tzinfo=JST)
    return None


PRESS_DAYS = 7
UNTIL = re.compile(r'(?:(20\d\d)年)?(\d{1,2})月(\d{1,2})日(?:[（(][^）)]{1,4}[）)])?の?\s*(?:\d{1,2}[:：時]\d{0,2}分?)?\s*(?:まで|迄)')


def campaign_over(plain, published, observed):
    """Whether every 'until <date>' in the release is already past when the trend was seen."""
    seen = datetime.fromtimestamp(observed, JST).date()
    ends = []
    for year, month, day in UNTIL.findall(plain[:3000]):
        y = int(year) if year else published.year + (int(month) < published.month)
        try:
            ends.append(datetime(y, int(month), int(day), tzinfo=JST).date())
        except ValueError:
            continue
    return bool(ends) and max(ends) < seen


def context_tag(name, entries):
    # If most people use the same second tag, it often names the specific event.
    voters = {}
    for e in entries:
        for item in e.get('hashtags') or []:
            tag = item.get('text','') if isinstance(item,dict) else str(item)
            if normalize(tag)!=normalize(name) and 4<=len(normalize(tag))<=80:
                voters.setdefault(tag,set()).add(e['userId'])
    if voters:
        top = max(voters,key=lambda tag:len(voters[tag]))
        if len(voters[top]) >= max(3,len({e['userId'] for e in entries})*.4):
            return top
    return ''


def record(url, get, name, entries, observed, *, follow=True, audit=None):
    def reject(reason):
        if audit is not None:
            audit[reason] += 1

    doc = parse(get(url))
    parts = urlsplit(url)
    title = metadata(doc,'og:title') or text(doc.select_one('h1')) or text(doc.title)
    issuer = metadata(doc,'og:site_name')
    canonical = clean_url(metadata(doc,'og:url')) or url
    if urlsplit(canonical).hostname != parts.hostname or not title or SENSITIVE.search(title):
        return reject('書名・掲載先不一致または保留')
    if parts.hostname == 'prtimes.jp' and PRESS.fullmatch(parts.path):
        match = re.match(r'(.{2,90}?)のプレスリリース[（(]', metadata(doc,'description'))
        if not match:
            return reject('発行元不明')
        issuer = match[1]
        body = doc.select_one('#press-release-body, .rich-text, [class*=releaseBody], [class*=release_body]')
    else:
        public = parts.hostname.endswith(('.go.jp','.lg.jp','.ac.jp'))
        official = bool(re.search(r'ニュースリリース|プレスリリース|報道発表|公式サイト|OFFICIAL SITE', text(doc.title)+' '+issuer, re.I))
        body = doc.select_one('.main-editor-content, article, main, #main, #contents, #contents_area2')
        own_statement = bool(re.search(r'当社|弊社|当企画|ご声援をいただ|当番組|を(?:発表|発売|公表|開催)いたします',
                                       text(body)[:10000]))
        corporate = parts.hostname.endswith('.co.jp') and RECORD.search(parts.path) and (
            doc.select_one('a[href*=company], a[href*=corporate]') or official)
        # The site links to an account which itself posted the issuer's domain.
        accounts = {e['screenName'].casefold() for e in entries if e.get('screenName') and
                    any(urlsplit(clean_url(u.get('expandedUrl',''))).hostname == parts.hostname
                        for u in e.get('urls') or [])}
        reciprocal = any((m := re.fullmatch(r'https://(?:www\.)?(?:x|twitter)\.com/([\w]+)/?(?:\?.*)?',
                                             a['href'],re.I)) and m[1].casefold() in accounts
                         for a in doc.select('a[href]'))
        if not (public or own_statement and (corporate or official and reciprocal)):
            return reject('一次資料の発行元を確定できず')
        if not issuer and public:
            issuer = text(doc.title).split('｜')[0].split('|')[0].strip()
        if not issuer:
            return reject('発行元不明')
    if not safe_text(issuer) or len(issuer)>150:
        return reject('発行元不明')
    if body is None:
        body = doc.select_one('article, main')
    if not body:
        return reject('本文なし')
    linked = {e['userId'] for e in entries if any(clean_url(u.get('expandedUrl','')) in (url,canonical)
              for u in e.get('urls') or [])}
    modified = metadata(doc,'article:modified_time')
    if modified:
        updated = datetime.fromisoformat(modified.replace('Z','+00:00'))
        if (updated if updated.tzinfo else updated.replace(tzinfo=JST)).timestamp() > observed:
            return reject('観測後の更新')
    date = publication(doc, body, bool(linked))
    if not date and follow and parts.hostname.endswith(('.go.jp','.lg.jp','.ac.jp')):
        # Government indexes often publish each bulletin on a dated child page.
        for link in body.select('a[href]'):
            if re.search(r'最新号|最新の(?:速報|発表|報告)|最新の観測',text(link)):
                child = clean_url(urljoin(url,link['href']))
                if child and urlsplit(child).hostname == parts.hostname and child!=url:
                    return record(child,get,name,entries,observed,follow=False,audit=audit)
    # A press release is news for about a week; an official record stays current longer.
    window = PRESS_DAYS if parts.hostname == 'prtimes.jp' else 45
    if not date or not 0 <= observed-date.timestamp() < window*DAY:
        return reject('対象期間外または資料日不明')
    for node in body.select('aside, nav, footer, script, style, form, [role=navigation]'):
        node.decompose()
    plain = text(body)
    if parts.hostname == 'prtimes.jp' and campaign_over(plain, date, observed):
        return reject('期間終了')
    if SENSITIVE.search(title+' '+plain[:700]):
        return reject('本文内容を保留')
    tag = normalize(context_tag(name,entries))
    if tag and len(linked)<2:
        context = normalize(title+' '+plain[:360])
        coverage = sum(m.size for m in SequenceMatcher(None,tag,context,autojunk=False).get_matching_blocks()
                       if m.size>=3)
        if coverage < .65*len(tag):
            return reject('投稿の共通タグ不一致')
    label = normalize(name)
    headline = normalize(title)
    # A hashtag can surround the actual name with campaign copy. Retain the matching span.
    blocks = SequenceMatcher(None,label,headline,autojunk=False).get_matching_blocks()
    anchors = [label[m.a:m.a+m.size] for m in blocks if m.size >= 3]
    overlap = sum(map(len, anchors))
    if len(linked) < 2 and (not anchors or overlap < len(label)*.45):
        return reject('語と見出し不一致')
    # A compound tag can name both the issuer and a particular release. For a name
    # alone the accompanying posts must also identify the occasion in the headline.
    explicit = len(anchors)>=2 and overlap>=len(label)*.66 and len(label)>=9
    headings = ' '.join(text(h) for h in doc.select('h1,h2')[:3])
    corroborated = set()
    detail = normalize(title+' '+headings)
    headline_details = headline
    for word in [label,*anchors]:
        detail = detail.replace(word,' ')
        headline_details = headline_details.replace(word,' ')
    headline_witnesses = {}
    for e in entries:
        line = normalize(e.get('displayTextBody',''))
        if explicit and label in line:
            headline_witnesses.setdefault(label,set()).add(e['userId'])
            corroborated.add(e['userId'])
            continue
        for word in [label,*anchors]:
            line = line.replace(word,' ')
        for block in SequenceMatcher(None,line,headline_details,autojunk=False).get_matching_blocks():
            for fragment in line[block.a:block.a+block.size].split():
                for i in range(len(fragment)-3):
                    clue = fragment[i:i+4]
                    if not re.fullmatch(r'[0-9年月日]+',clue):
                        headline_witnesses.setdefault(clue,set()).add(e['userId'])
        common = SequenceMatcher(None,line,detail,autojunk=False).find_longest_match()
        clue = line[common.a:common.a+common.size].strip()
        if len(clue)>=4 and ' ' not in clue and not re.fullmatch(r'[0-9年月日]+',clue):
            corroborated.add(e['userId'])
    headline_confirmed = any(len(authors)>=2 for authors in headline_witnesses.values())
    if len(linked | corroborated)<2 or not (headline_confirmed or len(linked)>=2):
        return reject('異なる投稿者が同じ出来事を裏付けず')
    sections = []
    heading = title[:120]
    for node in body.select('h2,h3,h4,p,dd,li,td'):
        value = text(node)
        if node.name.startswith('h'):
            if value in ('会社概要','コメント','関連リンク','関連情報'):
                break
            heading = value[:120] or heading
        elif (16 <= len(value) <= 1000 and not node.select_one('p, li, dd')
              and not REDACT.search(value) and value not in (v for _,v in sections)):
            sections.append((heading, value))
            if len(sections) == 18:
                break
    story = article(title, issuer, canonical, date, title, sections, observed+7200)
    if story:
        from ravora.japanese_event import primary_links
        return replace(story, trend=name, source_revision='jp_primary:'+canonical, links=primary_links(body,canonical))
    return reject('本文の有効な段落不足')


def quoted_announcement(name, entries, urls, get, observed):
    """Bind the quoted status to the public account named in an issuer's dated release."""
    quoted = {}
    for entry in entries:
        item = entry.get('quotedTweet')
        if not isinstance(item,dict) or not isinstance(item.get('screenName'),str) or not isinstance(item.get('url'),str):
            continue
        handle, status = item.get('screenName', ''), str(item.get('id', ''))
        body = item.get('displayTextBody', '')
        if not re.fullmatch(r'[A-Za-z0-9_]{1,15}', handle) or not re.fullmatch(r'\d{15,22}', status):
            continue
        canonical = f'https://x.com/{handle.lower()}/status/{status}'
        if (not isinstance(body,str) or not safe_text(body) or SENSITIVE.search(body)
                or normalize(name) not in normalize(body)
                or not re.fullmatch(r'https://(?:x|twitter)\.com/'+re.escape(handle)+'/status/'+status,
                                    item.get('url','').partition('?')[0],re.I)):
            continue
        stamp = int(item['createdAt']) if str(item.get('createdAt','')).isdigit() else 0
        if not observed-7*DAY <= stamp <= min(observed,int(entry['createdAt'])):
            continue
        quoted.setdefault((handle.lower(),canonical,body,stamp),set()).add(entry['userId'])
    candidates = [k for k, witnesses in quoted.items() if len(witnesses) >= 2]
    if len(candidates) != 1:
        return
    handle, url, body, stamp = candidates[0]
    for release in urls:
        parts = urlsplit(release)
        if parts.hostname != 'prtimes.jp' or not PRESS.fullmatch(parts.path):
            continue
        try:
            doc = parse(get(release))
            release_body = doc.select_one('#press-release-body, .rich-text, [class*=releaseBody], [class*=release_body]')
            issuer = re.match(r'(.{2,90}?)のプレスリリース[（(]', metadata(doc,'description'))
            issued = publication(doc, release_body, False) if release_body else None
        except (ValueError, OSError):
            continue
        if not issuer or not issued or issued.timestamp() > stamp:
            continue
        modified = metadata(doc,'article:modified_time')
        if modified:
            try:
                updated = datetime.fromisoformat(modified.replace('Z','+00:00'))
            except ValueError:
                continue
            if (updated if updated.tzinfo else updated.replace(tzinfo=JST)).timestamp() > observed:
                continue
        for anchor in release_body.select('a[href]'):
            if not re.fullmatch(r'https://(?:twitter|x)\.com/'+re.escape(handle)+'/?',anchor['href'],re.I):
                continue
            caption = text(anchor.parent)
            if len(caption)>220 or not re.search(r'公式.{0,8}(?:X|Twitter)|(?:X|Twitter).{0,8}公式',caption,re.I):
                continue
            spoken = re.sub(r'https?://\S+|\t(?:START|END)\t','',body).strip()
            if not safe_text(spoken) or len(spoken) < 35:
                continue
            publisher = issuer[1]
            edition = article(name.lstrip('#＃')+'についての公式投稿',publisher,url,
                              datetime.fromtimestamp(stamp,JST),name,
                              [('公式投稿',spoken),('発信元',f'{publisher}の発表に掲載された公式アカウントからの投稿です。')],
                              observed+7200)
            if edition:
                return replace(edition,trend=name,source_revision='jp_primary:'+url,
                               source_dates=((url,edition.edition.date),(release,issued.strftime('%Y/%m/%d'))),
                               source_sections=(edition.source_sections[0],('発信元の照合',caption[:220],release,publisher)))


@dataclass(frozen=True)
class Match:
    reason: str
    story: Article | None = None
    unavailable_indexes: tuple = ()
    context: object = None


def resolve(name, observed, get, active=lambda:True, *, audit=None):
    try:
        entries = posts(get,name,observed)
    except (ValueError, OSError, KeyError, TypeError):
        return Match('context_unavailable')
    if not entries:
        return Match('no_contemporary_posts')
    if len({e['userId'] for e in entries if SENSITIVE.search(e.get('displayTextBody',''))}) >= 2:
        return Match('sensitive_event')
    from ravora.japanese_event import summarize, same_record, combine
    ctx = summarize(name,entries)
    links = Counter(u.get('expandedUrl','') for e in entries for u in e.get('urls') or [])
    routes = [[u for u,_ in links.most_common() if public_record(u)]]
    searches = 0
    unavailable = []
    query = name.lstrip('#＃')
    for provider in (search, bing, releases):
        if not active():
            return Match('stopped')
        try:
            routes.append([u for u in provider(get,query) if public_record(u)])
            searches += 1
        except (ValueError,OSError,ET.ParseError):
            unavailable.append(provider.__name__)
            continue
    tag = context_tag(name,entries)
    if tag and active():
        try:
            routes.append([u for u in bing(get,tag) if public_record(u)])
        except (ValueError,OSError,ET.ParseError):
            pass
    # Keep each independent index represented; a generic tag can return many
    # unrelated releases before a relevant result on the issuer's own domain.
    ordered = list(dict.fromkeys(u for group in zip_longest(*routes) for u in group if u))
    reader = lru_cache(maxsize=8)(fetch_public if get is world_sources.fetch else get)
    if audit is not None and not ordered:
        audit['候補URLなし'] += 1
    found = {}
    failures = 0
    for url in ordered[:8]:
        if not active():
            return Match('stopped')
        try:
            story = record(url, reader, name, entries, observed, audit=audit)
        except (ValueError, OSError):
            if audit is not None:
                audit['取得・解析不可'] += 1
            failures += 1
            continue
        if story:
            edition = story.edition
            identity = (normalize(edition.publisher), edition.date, normalize(edition.title))
            found.setdefault(identity,story)
    documents=sorted(found.values(),key=lambda a:a.edition.url)
    if documents and all(same_record(a,b) for i,a in enumerate(documents) for b in documents[i+1:]):
        return Match('matched',combine(documents[0],documents[1:]),tuple(unavailable),ctx)
    if found:
        return Match('ambiguous_records',unavailable_indexes=tuple(unavailable),context=ctx)
    verified = quoted_announcement(name, entries, ordered[:8], reader, observed)
    if verified:
        return Match('matched_issuer_post',verified,tuple(unavailable),ctx)
    if not searches or ordered and failures==len(ordered[:8]):
        return Match('source_unavailable',unavailable_indexes=tuple(unavailable),context=ctx)
    return Match('no_verified_record',unavailable_indexes=tuple(unavailable),context=ctx)


class PrimaryIndex:
    def __init__(self):
        self.results = {}
        self.seen = set()
        self.retry_at = {}
        self.supplements = {}
        self.groups = ()
        from ravora.japanese_wikipedia import WikiIndex
        self.wikipedia = WikiIndex()

    def find(self, rows, get, active, official=()):
        ids = {(r[4],r[0]) for r in rows}
        self.results = {k:v for k,v in self.results.items() if k in ids}
        now = time.monotonic()
        self.retry_at = {k:v for k,v in self.retry_at.items() if k in ids}
        pending = sorted((r for r in rows if (r[4],r[0]) not in self.results or
                          self.retry_at.get((r[4],r[0]),float('inf')) <= now),
                         key=lambda r:(r[0] in self.seen, r[1]))[:6]
        def lookup(row):
            hit = resolve(row[0], row[2], get, active)
            if hit.story:
                hit = replace(hit, story=replace(hit.story, x_poll=row[4]))
            return (row[4],row[0]),hit
        if pending:
            with ThreadPoolExecutor(max_workers=3) as pool:
                for key, result in pool.map(lookup,pending):
                    self.results[key] = result
                    self.retry_at.pop(key,None)
                    if result.reason in ('source_unavailable','context_unavailable'):
                        self.retry_at[key] = now + 300
            self.seen.update(r[0] for r in pending)
        from ravora.japanese_event import group, primary_links, supplement
        dates = {r[0]:r for r in rows}
        hits = {n:h for (_,n),h in self.results.items()}
        stories = [h.story for h in hits.values() if h.story]
        stories.extend(replace(a,x_poll=dates[a.trend][4]) for a in official if a.trend in dates)
        events,self.groups = group(rows,{n:h.reason for n,h in hits.items()},
                                   {n:h.context for n,h in hits.items() if h.context},stories)
        enriched = []
        reader = fetch_public if get is world_sources.fetch else get
        for a in events:
            observed = dates[a.trend][2]
            key = (a.edition.url,observed)
            if key not in self.supplements and active():
                extra = []
                links = a.links
                if not links and not a.edition.url.startswith('https://x.com/'):
                    try:
                        page=parse(reader(a.edition.url))
                        body=page.select_one('#press-release-body') or page.select_one('.main-editor-content,article,main,#contents')
                        links=primary_links(body,a.edition.url) if body else ()
                    except (OSError,ValueError):
                        links=()
                for url in links[:4]:
                    if not active():break
                    try:
                        doc=supplement(a,url,reader,observed)
                    except (OSError,ValueError):
                        continue
                    if doc:extra.append(doc)
                self.supplements[key]=tuple(extra)
            facts=list(a.source_sections);versions=dict(a.source_dates or ((a.edition.url,a.edition.date),))
            for url,date,sections in self.supplements.get(key,()):
                versions[url]=date
                facts.extend(s for s in sections if s not in facts)
            enriched.append(replace(a,source_dates=tuple(versions.items()),source_sections=tuple(facts)))
        return self.wikipedia.attach(rows,hits,enriched,self.groups,get,active)
