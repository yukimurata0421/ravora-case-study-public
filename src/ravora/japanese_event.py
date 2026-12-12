"""Bind aliases and complementary primary documents to one observed Japanese event."""
from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime
import re
from urllib.parse import urljoin, urlsplit

from ravora.article_reading import safe_text
from ravora.japanese_primary import (DATE, JST, REDACT, SENSITIVE, clean_url, context_tag, metadata,
                                      normalize, parse, publication, text)

DOCUMENT = re.compile(r'規約|本人確認|入場|参加方法|公演概要|大会要項|商品詳細|商品情報|解説資料|観測方法|調査概要|利用方法|約款|'
                      r'/(?:terms|rules|products|results|method|schedule|guide|report|honnin)[/-]', re.I)
OMIT = re.compile(r'トップページ|お問い合わせ|プライバシー|クッキー|個人情報|ログイン|免責事項|著作権', re.I)


@dataclass(frozen=True)
class Context:
    tag: str
    posts: tuple
    links: frozenset
    titles: tuple = ()


def summarize(name, entries):
    posts = tuple((str(e['userId']),normalize(e['displayTextBody'])) for e in entries)
    counts = {}
    for e in entries:
        for link in e.get('urls') or ():
            url = clean_url(link.get('expandedUrl',''))
            if url and re.search(r'/(?:status/\d+|[^/?]{6,}\.html)(?:\?|$)',url):
                counts.setdefault(url.split('?')[0].lower(),set()).add(e['userId'])
    # User-written quoted titles can resolve a nickname that is absent from the encyclopaedia.
    # Require independent wording. A copied trend ranking or a giveaway template is one witness.
    titles = {}
    for e in entries:
        body = re.sub(r'\t(?:START|END)\t', '', e['displayTextBody'])
        if (normalize(name) not in normalize(body) or len(re.findall(r'[#＃]', body)) > 4
                or re.search(r'トレンド一覧|トレンドランキング', body)):
            continue
        for title in re.findall(r'[「『]([^「」『』\n]{3,45})[」』]', body):
            if not safe_text(title) or SENSITIVE.search(title):
                continue
            authors, wording = titles.setdefault(title,(set(),set()))
            authors.add(e['userId'])
            wording.add(normalize(re.sub(r'https?://\S+', '', body)))
    aliases = tuple(title for title,(authors,wording) in sorted(titles.items(),key=lambda kv:-len(kv[1][0]))
                    if len(authors) >= 3 and len(wording) >= 3)[:2]
    return Context(normalize(context_tag(name,entries)),posts,frozenset(u for u,v in counts.items() if len(v)>=2),aliases)


def co_mentions(ctx, term):
    return len({uid for uid,line in ctx.posts if term in line}) >= 2


def same_conversation(left, a, right, b):
    x,y=normalize(left),normalize(right)
    if min(len(x),len(y))<3:
        return False
    together = co_mentions(a,y) and co_mentions(b,x)
    shared = bool(a.links & b.links)
    tag = bool(a.tag and (a.tag==b.tag or a.tag==y) or b.tag and b.tag==x)
    return (shared and (together or tag)) or (tag and together)


def same_record(a,b):
    if a.edition.url==b.edition.url:
        return True
    if a.edition.url in b.links or b.edition.url in a.links:
        return True
    def anchors(story):
        value = story.edition.title
        names = {normalize(m) for m in re.findall(r'[「『【]([^」』】]{5,90})[」』】]',value)}
        body = value+' '+ ' '.join(s[1] for s in story.source_sections[:3])
        dates = {tuple(map(int,m)) for m in DATE.findall(body)}
        return names,dates
    an,ad=anchors(a);bn,bd=anchors(b)
    return bool(an & bn and ad & bd)


def combine(primary, others):
    dates=dict(primary.source_dates) or {primary.edition.url:primary.edition.date}
    sections=list(primary.source_sections)
    for article in others:
        dates.update(article.source_dates or ((article.edition.url, article.edition.date),))
        sections.extend(s for s in article.source_sections if s not in sections)
    return replace(primary,source_sections=tuple(sections),source_dates=tuple(dates.items()))


def primary_links(body, url):
    found = {}
    for a in body.select('a[href]'):
        child=clean_url(urljoin(url,a['href']))
        if not child or urlsplit(child).path in ('','/') or child==url:
            continue
        caption=text(a)
        if DOCUMENT.search(caption+' '+urlsplit(child).path) and not OMIT.search(caption):
            found.setdefault(child,caption)
    return tuple(found)[:6]


def supplement(parent, url, get, observed):
    """Only a document explicitly referenced by the verified issuer, versioned by its owner."""
    doc=parse(get(url))
    title=metadata(doc,'og:title') or text(doc.title)
    if not safe_text(title) or OMIT.search(title) or not DOCUMENT.search(title+' '+urlsplit(url).path):
        return
    body=doc.select_one('.main-editor-content') or doc.select_one('article, main, #main, #contents')
    if not body:
        return
    issuer=metadata(doc,'og:site_name')
    same_site=urlsplit(url).hostname==urlsplit(parent.edition.url).hostname
    line=text(body)
    if same_site:
        issuer=issuer or parent.edition.publisher
    else:
        # Require a named first-party site and an identification of its subject in the parent.
        brand=re.findall(r'[A-Za-z]{3,}|[ァ-ヺー]{3,}',title)
        evidence=normalize(' '.join(s[1] for s in parent.source_sections))
        if not issuer or not any(normalize(b) in evidence for b in brand):
            return
    if not safe_text(issuer):
        return
    canonical=clean_url(metadata(doc,'og:url')) or url
    if urlsplit(canonical).hostname != urlsplit(url).hostname:
        return
    version=metadata(doc,'article:modified_time')
    if version:
        date=datetime.fromisoformat(version.replace('Z','+00:00'))
        date=date if date.tzinfo else date.replace(tzinfo=JST)
    else:
        matches=re.findall(r'(?:最新改定日|最終更新日|改訂日|改定日|施行日)\s*[：:]?\s*'+DATE.pattern,line)
        date=max((datetime(*map(int,m),23,59,59,tzinfo=JST) for m in matches),default=None)
        if date is None:
            date=publication(doc,body,False)
    if not date or date.timestamp()>observed:
        return
    for elem in body.select('nav,footer,aside,script,style,form'):
        elem.decompose()
    heading=title[:100];facts=[]
    for node in body.select('h2,h3,h4,p,li,dd'):
        v=text(node)
        if node.name.startswith('h'):
            heading=v[:100]
        elif (18<=len(v)<=650 and not node.select_one('p,li,dd') and safe_text(v) and safe_text(heading)
              and not (OMIT.search(v) or REDACT.search(v) or SENSITIVE.search(v))):
            facts.append((heading,v,canonical,issuer))
        if len(facts)>=10:break
    if not facts:return
    return canonical,date.strftime('%Y/%m/%d'),tuple(dict.fromkeys(facts))


def group(rows, matches, contexts, stories):
    names=[r[0] for r in sorted(rows,key=lambda r:r[1])]
    groups=[]
    for name in names:
        ctx=contexts.get(name)
        if not ctx or matches.get(name)=='sensitive_event':continue
        compatible=[g for g in groups if all(same_conversation(name,ctx,n,contexts[n]) for n in g)]
        if len(compatible)==1:compatible[0].append(name)
        else:groups.append([name])
    by_name={n:g for g in groups for n in g}
    assigned={};records={};members={}
    for a in sorted(stories,key=lambda story:story.edition.url):
        if a.trend not in names or matches.get(a.trend)=='sensitive_event':continue
        group_names=by_name.get(a.trend,[a.trend])
        existing=[k for k in records if all(same_record(item,a) for item in members[k])]
        if len(existing)==1:
            k=existing[0];records[k]=combine(records[k],[a])
        else:
            k=a.edition.url;records[k]=a
        members.setdefault(k,[]).append(a)
        assigned.setdefault(k,set()).add(a.trend)
        assigned[k].update(group_names)
    # Cross-check otherwise unassigned terms against actual first-party body text and
    # contemporary posts. A term that fits two events cannot resolve either one.
    for n in names:
        ctx=contexts.get(n);token=normalize(n)
        if not ctx or len(token)<4 or matches.get(n) in ('sensitive_event','ambiguous_records'):continue
        hits=[]
        for k,a in records.items():
            evidence=normalize(' '.join(s[1] for s in a.source_sections if s[2]==a.edition.url))
            clues=(normalize(a.edition.publisher),normalize(a.edition.title),normalize(a.trend))
            if token in evidence and any(len(v)>=3 and v!=token and co_mentions(ctx,v) for v in clues):
                hits.append(k)
        if len(hits)==1:assigned[hits[0]].add(n)
    counts=Counter(n for values in assigned.values() for n in values)
    result=[]
    for k,a in records.items():
        if any(counts[n]>1 for n in by_name.get(a.trend,[a.trend])):
            continue
        aliases=tuple(n for n in names if n in assigned[k] and counts[n]==1)
        if aliases:
            result.append(replace(a,event_terms=aliases))
    return tuple(result),tuple(tuple(g) for g in groups)
