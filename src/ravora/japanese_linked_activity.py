"""Pages that contemporary posts linked directly, kept only when they are a primary source.

A linked page is considered when
  * at least two independent posts (distinct accounts and distinct texts) linked the same URL,
  * the page itself (its canonical URL, not a related article) was published within three days
    before the observation and not modified after it (a date without a time never proves a
    publication earlier on the observation day), and
  * the page names the trend term.
Only two kinds of page can be primary:
  * an issuer's own record -- decided by ravora.japanese_primary.record and written by that
    path, never here;
  * a project the site operator runs on that very URL (e.g. an interactive quiz), and then only
    about the project itself: one identifiable operator, controls on the page, concrete
    conditions stated on it and an explicit non-official notice.
News reports and portal relays are recorded as reached secondary reports and never scripted;
other third-party pages (introductions, link lists, personal posts) are rejected.  A link
count is never treated as the cause of a trend.  Pages fetched after the observation are
labelled as a retrospective reconstruction.
"""
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from difflib import SequenceMatcher
import json
import re
from urllib.parse import urlsplit

from ravora.article_reading import safe_text
from ravora.conversation_series import estimated_seconds
from ravora.japanese_announcements import JST, text
from ravora.japanese_primary import SENSITIVE, clean_url, normalize, parse, posts
from ravora.japanese_shared_links import linked_record

SCHEMA = 'ravora.ja.linked_activity.v2'
RELATION = timedelta(days=3)       # a page older than this is background, not "now"
MIN_WITNESSES = 2
ARTICLE = re.compile(r'Article$|BlogPosting$|Report$|^WebPage$')
NEWS = re.compile(r'NewsArticle$')
UNOFFICIAL = re.compile(r'非公式|公式(?:の[^。]{0,12})?(?:企画|診断|サイト|もの)?ではありません|権利者とは(?:一切)?関係')
QUOTED = re.compile(r'「[^「」]*」|『[^『』]*』|“[^”]*”')
CONDITION = re.compile(r'\d+\s*問')
# Links back to the post platform or to a search engine are not documents about anything.
IGNORED = re.compile(r'^https://(?:[\w-]+\.)?(?:x|twitter|t)\.(?:com|co)/|^https://search\.yahoo\.co\.jp/'
                     r'|^https://www\.(?:google|bing)\.[a-z.]+/(?:search|url)\b', re.I)


@dataclass
class Decision:
    url: str
    host: str
    witnesses: int
    accepted: bool
    reason: str
    kind: str = ''              # operator_project | secondary_report | issuer_record | third_party
    provider: str = ''
    distributor: str = ''
    published: str = ''
    modified: str = ''
    fetched_at: str = ''
    title: str = ''
    facts: list = field(default_factory=list)   # [{'sentence','source_text'}] new facts only
    entry_script: str = ''
    seconds: float = 0.0        # whole entry, including the source reading and the caveat
    fact_seconds: float = 0.0   # only the sentences that carry new facts


def witnesses(entries, observed):
    """Distinct accounts with distinct wording that linked each URL before the observation."""
    seen = {}
    for e in entries:
        if (not e.get('userId') or not str(e.get('createdAt', '')).isdigit()
                or not observed - 21600 <= int(e['createdAt']) <= observed):
            continue
        wording = normalize(re.sub(r'https?://\S+', '', e.get('displayTextBody', '')))[:120]
        if not wording:
            continue
        for u in e.get('urls') or []:
            url = clean_url(u.get('expandedUrl', '') if isinstance(u, dict) else '')
            if url and not IGNORED.match(url):
                users, texts = seen.setdefault(url, (set(), set()))
                if e.get('userId') not in users and wording not in texts:
                    users.add(e.get('userId')); texts.add(wording)
    return Counter({u: len(v[0]) for u, v in seen.items()})


def _when(raw):
    try:
        when = datetime.fromisoformat(str(raw).strip().replace('Z', '+00:00'))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=JST)


def _graph(doc):
    nodes = []
    def walk(item):
        if isinstance(item, list):
            for x in item: walk(x)
        elif isinstance(item, dict):
            nodes.append(item)
            for k in ('@graph', 'mainEntity', 'mainEntityOfPage'):
                walk(item.get(k))
    for script in doc.select('script[type="application/ld+json"]'):
        try:
            walk(json.loads(script.string or ''))
        except ValueError:
            continue
    return nodes


def _types(node):
    t = node.get('@type', [])
    return t if isinstance(t, list) else [t]




def _same_page(value, url):
    if isinstance(value, dict):
        value = value.get('@id') or value.get('url') or ''
    return isinstance(value, str) and clean_url(value).rstrip('/') == url.rstrip('/')


def dates(doc, url):
    """Publication and latest modification of the page itself.

    Only nodes that identify this URL count; related-article entries embedded in the page do
    not.  Returns (published, modified, own_nodes, date_only)."""
    published, modified, date_only = [], [], False
    def claim(raw, bucket):
        nonlocal date_only
        when = _when(raw) if raw else None
        if when:
            bucket.append(when)
            if bucket is published and not re.search(r'\d[T ]\d', str(raw)):
                date_only = True
    for name, bucket in (('article:published_time', published), ('pubdate', published),
                         ('datePublished', published), ('article:modified_time', modified),
                         ('dateModified', modified)):
        for node in doc.find_all('meta', attrs={'property': name}) + doc.find_all('meta', attrs={'name': name}):
            claim(node.get('content', ''), bucket)
    own = [n for n in _graph(doc) if any(ARTICLE.search(str(t)) for t in _types(n))
           and any(_same_page(n.get(k), url) for k in ('@id', 'url', 'mainEntityOfPage'))]
    for n in own:
        claim(n.get('datePublished'), published)
        claim(n.get('dateModified'), modified)
    if not published:
        return None, None, own, date_only
    return max(published), max(modified + published), own, date_only


def _people(value, index):
    for item in value if isinstance(value, list) else [value]:
        if isinstance(item, dict) and set(item) <= {'@id'} and item.get('@id') in index:
            item = index[item['@id']]
        if isinstance(item, dict):
            yield str(item.get('name') or '').strip(), _types(item), str(item.get('url') or ''), item.get('@id')
        elif isinstance(item, str) and item.strip():
            yield item.strip(), [], '', None


def _title(doc, site):
    titles = [n.get('content', '').strip() for n in doc.find_all('meta', attrs={'property': 'og:title'})]
    title = min((t for t in titles if t), key=len, default=text(doc.title))
    for sep in (' - ', '｜', ' | '):
        if site and title.endswith(sep + site):
            title = title[:-len(sep + site)].strip()
    head = re.split(r'｜| \| ', title)[0].strip()
    return (head if len(head) >= 4 else title).strip('「」『』 ')


def _controls(body):
    """Labels of controls a visitor operates on the page (search/comment forms excluded)."""
    labels = []
    for node in body.select('button, input, select, textarea'):
        attrs = ' '.join([node.get('id') or '', *(node.get('class') or []), node.get('type') or '', node.get('name') or ''])
        form = node.find_parent('form')
        if re.search(r'search|comment|hidden|submit', attrs, re.I) or (
                form and re.search(r'search|comment', ' '.join([form.get('role') or '', form.get('id') or '',
                                                                *(form.get('class') or [])]), re.I)):
            continue
        labels.append(node.get_text(' ', strip=True) or node.get('value') or node.get('aria-label') or '')
    return labels


def _shares(term, sentence):
    a, b = normalize(term), normalize(sentence)
    return SequenceMatcher(None, a, b, autojunk=False).find_longest_match().size >= min(4, len(a))


def assess(url, data, *, term, observed, witness_count, fetched_at=None, entries=(), get=None):
    """Judge one linked page.  Only an operator's own project on the page may yield a script."""
    host = urlsplit(url).hostname or ''
    base = dict(url=url, host=host, witnesses=witness_count,
                fetched_at=datetime.fromtimestamp(fetched_at, JST).isoformat() if fetched_at else '')
    def reject(reason, **more):
        return Decision(accepted=False, reason=reason, **base, **more)
    if witness_count < MIN_WITNESSES:
        return reject('同一URLを参照した独立投稿が2件未満')
    doc = parse(data)
    stated = [n.get('content', '') for n in doc.find_all('meta', attrs={'property': 'og:url'})]
    stated += [n.get('href', '') for n in doc.select('link[rel~=canonical]')]
    if any(not _same_page(u, url) for u in stated if u):
        return reject('正規URLが別のページ')
    published, modified, own, date_only = dates(doc, url)
    observed_day = datetime.fromtimestamp(observed, JST).date()
    if not published:
        return reject('掲載日時不明')
    if modified.timestamp() > observed:
        return reject('観測後に掲載・更新')
    if date_only and published.astimezone(JST).date() >= observed_day:
        return reject('日付のみで観測当日の公開が観測前と確定できない')
    if published.timestamp() < observed - RELATION.total_seconds():
        return reject('観測より3日超前の資料（当日の出来事と結び付けられない）')
    sites = [n.get('content', '').strip() for n in doc.find_all('meta', attrs={'property': 'og:site_name'}) if n.get('content')]
    site = min(sites, key=len, default='')
    title = _title(doc, site)
    if not title or SENSITIVE.search(title):
        return reject('題名なしまたは慎重に扱う出来事')
    index = {n['@id']: n for n in _graph(doc) if isinstance(n.get('@id'), str)}
    authors = [p for n in own for p in _people(n.get('author'), index)]
    publishers = [p for n in own for p in _people(n.get('publisher'), index)]
    dated = dict(published=published.astimezone(JST).isoformat(), modified=modified.astimezone(JST).isoformat())
    # A news item (or a portal relaying one) reports someone else's statement: reached, never scripted.
    org = next((a[0] for a in authors if 'Organization' in a[1] and a[0]), '')
    if any(NEWS.search(str(t)) for n in own for t in _types(n)) or (org and normalize(org) != normalize(site)):
        relay = next((p[0] for p in publishers if p[0] and normalize(p[0]) != normalize(org)), '')
        return reject('二次報道（到達のみ記録・放送原稿に不採用）', kind='secondary_report',
                      provider=org or site, distributor=relay, **dated)
    if get is not None:
        audit = Counter()
        story = linked_record(url, lambda u: data if u == url else get(u), term, list(entries), observed, audit=audit)
        if story:
            return reject('発行元の資料（原稿化は japanese_primary の発行元経路に委ねる）',
                          kind='issuer_record', provider=story.edition.publisher, **dated)
    website = [n for n in _graph(doc) if 'WebSite' in _types(n) and urlsplit(str(n.get('url') or '')).hostname == host]
    for node in doc.select('script, style, nav, footer, aside, header, [role=navigation]'):
        node.decompose()
    body = doc.select_one('[itemprop=articleBody], .entry-content, article, main')
    if body is None or not _shares(term, title):
        return reject('第三者のページ（ページ名が当該語の企画ではない）', kind='third_party')
    # Operator: the site's own WebSite entry, and exactly one author/publisher identity that is it.
    operator = str(website[0].get('name') or '').strip() if website else ''
    operator = operator or site
    owners = {p[3] for n in website for p in _people(n.get('publisher'), index) if p[3]}
    # Several staff/reporter profile pages mean several voices, not one operator's own project.
    profiles = {p[2].rstrip('/') for p in authors + publishers if p[2] and p[2].rstrip('/') != f'https://{host}'}
    def runs(p):
        return (p[3] in owners or (normalize(p[0]).startswith(normalize(operator)) and normalize(operator))) \
            and (not p[2] or urlsplit(p[2]).hostname == host)
    if not operator or not authors or len(profiles) > 1 or not all(p[0] and runs(p) for p in authors + publishers):
        return reject('運営主体が一つに定まらない（第三者・個人・複数記者のページ）', kind='third_party')
    plain = body.get_text('\n', strip=True)
    own_text = QUOTED.sub('', plain)
    lines = [l.strip() for l in plain.split('\n')]
    condition = next((l for l in lines if len(l) <= 60 and CONDITION.search(l) and not l.endswith('。')), '')
    tokens = [t.strip() for t in re.split(r'[・･｜|／/、,]', condition) if t.strip()]
    controls = [c for c in _controls(body) if c]
    if not controls or not tokens or not UNOFFICIAL.search(own_text):
        return reject('第三者のページ（同じページ上の操作・具体的な条件・非公式の明示が揃わない）', kind='third_party')
    if not safe_text(operator) or len(operator) > 80 or not all(safe_text(t) for t in tokens + controls):
        return reject('提供主体または条件の表記を安全に読めない', kind='third_party')
    subject = term.lstrip('#＃')
    day = published.astimezone(JST)
    source = f'{subject}について、{operator}が{day.month}月{day.day}日に自分のサイトで公開した「{title}」というページがあります。'
    facts = [dict(sentence=f'質問に答える形式で、「{"・".join(tokens)}」と書かれています。', source_text=condition)]
    keep = [c for c in controls if re.search(r'保存|シェア|共有', c)]
    if keep:
        facts.append(dict(sentence=''.join(f'「{c}」' for c in keep[:2]) + 'のボタンもあります。',
                          source_text=' / '.join(keep[:2])))
    caveat = 'ページ自身が非公式と明記しており、トレンド入りの原因かどうかは確認できていません。'
    script = source + ''.join(f['sentence'] for f in facts) + caveat
    return Decision(accepted=True, kind='operator_project', provider=operator, title=title, facts=facts,
                    reason='採用（観測後に取得した本文による事後復元）' if fetched_at and fetched_at > observed else '採用',
                    entry_script=script, seconds=round(estimated_seconds([script], 'ja'), 1),
                    fact_seconds=round(estimated_seconds([f['sentence'] for f in facts], 'ja'), 1),
                    **dated, **base)


def collect(name, observed, get, entries=None, *, limit=4, retrieved_at=lambda url: None):
    """Normal path: contemporary posts -> directly linked URLs -> provider judgement.

    retrieved_at(url) returns the fetch time of a body obtained after the observation
    (a retrospective store); such decisions are labelled as reconstructions.
    """
    if entries is None:
        try:
            entries = posts(get, name, observed)
        except (OSError, ValueError, KeyError, TypeError):
            return [Decision(url='', host='', witnesses=0, accepted=False, reason='観測時の投稿資料なし・取得不可')]
    counts = witnesses(entries, observed)
    out, fetched = [], 0
    for url, count in counts.most_common():
        host = urlsplit(url).hostname or ''
        if count < MIN_WITNESSES:
            out.append(Decision(url=url, host=host, witnesses=count, accepted=False,
                                reason='同一URLを参照した独立投稿が2件未満'))
            continue
        if fetched >= limit:
            break
        fetched += 1
        try:
            data = get(url)
        except (OSError, ValueError):
            out.append(Decision(url=url, host=host, witnesses=count, accepted=False, reason='本文の保存なし・取得不可'))
            continue
        out.append(assess(url, data, term=name, observed=observed, witness_count=count,
                          fetched_at=retrieved_at(url), entries=entries, get=get))
    return out


def public_view(decision):
    """What may leave the process: no page text for rejected pages, only who and why."""
    row = asdict(decision)
    if not decision.accepted:
        keep = ('host', 'witnesses', 'accepted', 'reason', 'fetched_at', 'kind', 'provider', 'distributor', 'published')
        row = {k: row[k] for k in keep if row[k] or k in ('accepted', 'witnesses')}
    return row


def slot_report(plan, judge, *, earlier=None, retrospective=True):
    """Apply a judge(term, observed) to the encyclopedia-only topics of one saved programme.

    The plan is read only; the tally is separate.  body_seconds is the whole entry (source
    reading and caveat included); fact_seconds only the sentences with new facts.  A URL used
    for an earlier slot counts as a repeat and adds no new seconds.
    """
    earlier = earlier if earlier is not None else {}
    rows = []
    for t in plan['topics']:
        a = t['article']
        if a.get('origin') != 'wiki_background':
            continue
        observed = a['x_observed']
        decisions = judge(a['trend'], observed)
        row = dict(slot=plan['slot'], topic=t['title'], trend=a['trend'],
                   observed=datetime.fromtimestamp(observed, JST).isoformat(), retrospective=retrospective,
                   candidates=[], body_seconds=0.0, fact_seconds=0.0, repeat_seconds=0.0)
        for d in decisions:
            view = public_view(d)
            if d.accepted:
                first = earlier.setdefault(d.url, plan['slot'])
                view['repeat_of_slot'] = first if first != plan['slot'] else None
                if view['repeat_of_slot']:
                    row['repeat_seconds'] += d.seconds
                else:
                    row['body_seconds'] += d.seconds
                    row['fact_seconds'] += d.fact_seconds
            row['candidates'].append(view)
        fresh = [c for c in row['candidates'] if c['accepted'] and not c['repeat_of_slot']]
        row['status'] = ('adopted' if fresh else 'repeat_only' if any(d.accepted for d in decisions)
                         else 'secondary_report_only' if any(d.kind == 'secondary_report' for d in decisions)
                         else 'no_candidate' if not decisions else 'all_rejected')
        rows.append(row)
    total = lambda k: round(sum(r[k] for r in rows), 1)
    return dict(schema=SCHEMA, slot=plan['slot'], retrospective=retrospective, topics=rows,
                background_topics=len(rows), adopted_topics=sum(r['status'] == 'adopted' for r in rows),
                secondary_reports=sum(c.get('kind') == 'secondary_report' for r in rows for c in r['candidates']),
                body_seconds=total('body_seconds'), fact_seconds=total('fact_seconds'),
                repeat_seconds=total('repeat_seconds'))
