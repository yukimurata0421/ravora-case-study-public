"""Find separate, issuer-owned material that can answer one Japanese on-air question."""
from dataclasses import replace
from datetime import datetime
from hashlib import sha256
from http.client import HTTPException
import json
import re
import time
import xml.etree.ElementTree as ET
from urllib.parse import parse_qs, urljoin, urlsplit

from ravora.article_reading import safe_text
from ravora.japanese_announcements import JST, text
from ravora.japanese_event import OMIT
from ravora.japanese_wikipedia import query as wiki_query
from ravora.japanese_primary import (PRESS, REDACT, SENSITIVE, bing, clean_url, metadata, normalize,
                                     parse, search)
def write_json(path, data):
    from pathlib import Path
    import json
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('x', encoding='utf-8') as out:
        json.dump(data, out, ensure_ascii=False)


BODY = ('#press-release-body', '.rich-text', '[class*=releaseBody]', 'article', 'main', '#contents', '#main')
FAILURES = (OSError, ValueError, HTTPException, ET.ParseError)
SHARED = {'prtimes.jp','www.prtimes.jp','x.com','twitter.com','note.com','www.youtube.com','youtu.be'}


def keywords_score(value, terms):
    haystack = normalize(value)
    return sum(1 for word in terms if normalize(word) in haystack)


def brand(value):
    return normalize(re.sub(r'株式会社|有限会社|一般社団法人|公益財団法人','',value))


def press_account(url):
    parts=urlsplit(url)
    if parts.hostname=='prtimes.jp' and PRESS.fullmatch(parts.path):
        return parts.path.rsplit('.',2)[-2]
    return ''


def main_body(doc):
    for selector in BODY:
        body=doc.select_one(selector)
        if body is not None:
            return body
    return None


def version_time(doc, attribute, field, *, press_release=False):
    raw=metadata(doc,attribute) or metadata(doc,field)
    if not raw:
        node=doc.select_one(f'[itemprop="{field}"]')
        if node:
            raw=node.get('datetime') or node.get('content') or text(node)
    if not raw and press_release and field=='datePublished':
        dates=doc.select('time[datetime]')
        if len(dates)==1:
            raw=dates[0].get('datetime')
    if not raw:
        return None
    stamp=datetime.fromisoformat(raw.strip().replace('Z','+00:00'))
    if not stamp.tzinfo:
        stamp=stamp.replace(tzinfo=JST)
    if len(raw.strip())==10:
        stamp=stamp.replace(hour=23,minute=59,second=59)
    return stamp.timestamp()


def document(url, payload, a, linked_hosts, captured, cutoff, terms):
    doc=parse(payload)
    canonical=clean_url(metadata(doc,'og:url')) or url
    host=urlsplit(url).hostname
    if host!=urlsplit(canonical).hostname or canonical in (a.edition.url,a.wiki_url):
        return None
    owner=brand(a.edition.publisher)
    if host=='prtimes.jp':
        prefix,marker,_=metadata(doc,'description').partition('のプレスリリース')
        byline=prefix if marker else ''
        if not press_account(canonical) or (press_account(canonical)!=press_account(a.edition.url) and brand(byline)!=owner):
            return None
    elif host in SHARED or not (host==urlsplit(a.edition.url).hostname or (
            host in linked_hosts and len(owner)>=2 and owner in brand(metadata(doc,'og:site_name')+' '+text(doc.title)))):
        return None
    body=main_body(doc)
    title=metadata(doc,'og:title') or text(doc.title)
    if not body or not safe_text(title) or OMIT.search(title) or SENSITIVE.search(title):
        return None
    dates=[v for v in (version_time(doc,'article:published_time','datePublished',press_release=bool(press_account(canonical))),
                       version_time(doc,'article:modified_time','dateModified')) if v is not None]
    if any(v>cutoff for v in dates) or (not dates and captured>cutoff):
        return None
    for node in body.select('nav,footer,aside,script,style,form,header'):
        node.decompose()
    rows=[]
    for node in body.select('p,li,dd,td'):
        line=text(node)
        if (not node.select_one('p,li,dd,td') and 20<=len(line)<=950 and safe_text(line)
                and not (REDACT.search(line) or SENSITIVE.search(line)) and line not in rows):
            rows.append(line)
    scored=sorted(enumerate(rows),key=lambda row:(-keywords_score(row[1],terms),row[0]))
    if not rows or not keywords_score(title+' '+ ' '.join(rows),terms):
        return None
    return dict(url=canonical,requested_url=url,title=title,publisher=a.edition.publisher,captured=captured,
                seed_url=a.edition.url,body_sha256=sha256(payload).hexdigest(),
                version=max(dates) if dates else None,passages=[line for _,line in scored[:6]])


def official_seed(a, get, cutoff):
    # A cited, frozen encyclopedia edition identifies the subject; its prose cannot answer the question.
    wiki=urlsplit(a.wiki_url)
    ident=parse_qs(wiki.query).get('oldid',[])
    if wiki.hostname!='ja.wikipedia.org' or len(ident)!=1 or not ident[0].isdigit():
        return None
    page=wiki_query(get,action='parse',oldid=int(ident[0]),section=0,prop='text|properties')['parse']
    if page['revid']!=int(ident[0]) or normalize(page['title'])!=normalize(a.edition.subject):
        return None
    info=parse(page['text'].encode())
    for row in info.select('table.infobox tr'):
        label=row.find('th',recursive=False)
        if not label or normalize(text(label)) not in ('公式サイト','公式ウェブサイト','ウェブサイト','公式ホームページ'):
            continue
        for anchor in row.select('td a.external[href]')[:3]:
            url=clean_url(anchor['href'])
            if not url or urlsplit(url).hostname in SHARED:
                continue
            try:
                homepage=parse(get(url))
                name=metadata(homepage,'og:site_name') or text(homepage.title)
                if not safe_text(name) or normalize(page['title']) not in normalize(name):
                    continue
                if time.time()>cutoff:
                    version=version_time(homepage,'article:modified_time','dateModified') or version_time(homepage,'article:published_time','datePublished')
                    if version is None or version>cutoff:
                        continue
                return replace(a,edition=replace(a.edition,url=url,publisher=name))
            except FAILURES:
                continue
    return None


def discover(a, question, terms, cutoff, get, directory, *, offline=False, deadline=None):
    key=sha256(json.dumps([a.edition.url,question,terms,cutoff],ensure_ascii=False).encode()).hexdigest()
    path=directory/(key+'.json')
    if path.is_file():
        return json.loads(path.read_text())
    if offline:
        raise ValueError('missing archived follow-up search')
    # A legacy HTTP cache has no attested acquisition time. Timestamp the body when seen here.
    directory.mkdir(parents=True,exist_ok=True)
    from_background=a.origin=='wiki_background'
    if from_background:
        try:
            a=official_seed(a,get,cutoff)
        except (*FAILURES, KeyError, TypeError):
            a=None
        if a is None:
            result=dict(documents=[],attempted_urls=0,index_failures=0,reason='no_verified_issuer')
            write_json(path,result)
            return result
    url=a.edition.url
    seed_host=urlsplit(url).hostname
    by_url={}
    try:
        root=parse(get(url))
        body=main_body(root)
    except FAILURES:
        body=None
    direct=set()
    if body:
        for link in body.select('a[href]'):
            child=clean_url(urljoin(url,link['href']))
            if child:
                direct.add(urlsplit(child).hostname)
                if urlsplit(child).path not in ('','/') and not OMIT.search(text(link)):
                    by_url.setdefault(child,text(link)[:160])
    # A search index is only a locator. Each result must still prove authorship and date.
    query=' '.join([a.edition.publisher,*terms])
    failed=0
    for engine in (bing,search):
        if deadline and time.time()>=deadline:
            break
        try:
            for child in engine(get,query)[:12]:
                if clean_url(child):
                    by_url.setdefault(child,'')
        except FAILURES:
            failed+=1
    excluded={url,a.wiki_url,*(s[2] for s in a.source_sections)}
    ordered=sorted(by_url,key=lambda u:(-keywords_score(by_url[u],terms),not bool(press_account(u) and
                        press_account(u)==press_account(url)),not bool(by_url[u])))
    docs=[]; tried=0
    for child in ordered:
        host=urlsplit(child).hostname
        if (child in excluded or host not in {seed_host,'prtimes.jp',*direct} or
                host in SHARED and host!='prtimes.jp' or host=='prtimes.jp' and not press_account(child)):
            continue
        if from_background and (host!=seed_host or not urlsplit(child).path.startswith(urlsplit(url).path.rstrip('/')+'/')):
            continue
        if tried>=10 or len(docs)>=4 or (deadline and time.time()>=deadline):
            break
        tried+=1
        try:
            payload=get(child)
            doc=document(child,payload,a,direct,time.time(),cutoff,terms)
        except FAILURES:
            continue
        if doc and doc['url'] not in excluded and not any(d['passages']==doc['passages'] for d in docs):
            docs.append(doc)
            excluded.add(doc['url'])
    result=dict(documents=docs,attempted_urls=tried,index_failures=failed,issuer_url=url)
    write_json(path,result)
    return result
