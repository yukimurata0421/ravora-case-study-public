"""Read the original, admitted issuer record, including its date and exact source passages."""
from hashlib import sha256
from http.client import HTTPException
import re
import time
from urllib.parse import urljoin, urlsplit

from japanese_followup_sources import keywords_score, main_body, press_account, version_time
from ravora.article_reading import safe_text
from ravora.japanese_announcements import text
from ravora.japanese_primary import clean_url, metadata, parse, SENSITIVE, REDACT
from ravora.japanese_program import normal

URL_OR_EMAIL = re.compile(r'https?://[^\s<>　]+|[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}')


def lines_from(body):
    # Use the whole visible article. Short lines next to numbered conditions and headings
    # are evidence too; a model cites the saved line numbers rather than retyping quotes.
    out = []
    for line in re.split(r'(?<=[。！？])\s*|[\r\n]+', body):
        stripped = ' '.join(URL_OR_EMAIL.sub('', line).split())
        for i in range(0, len(stripped), 400):
            part = stripped[i:i+400]
            if part and safe_text(part) and not SENSITIVE.search(part):
                out.append(part)
    return out


def original_document(topic, slot, get, *, replay=False):
    a = topic['article']
    ed = a['edition']
    if a['origin'] != 'publisher_event' or not safe_text(ed['publisher']):
        return None
    u = ed['url']
    sections = [s for s in a['source_sections'] if s[2]==u and s[3]==ed['publisher']]
    if not clean_url(u) or not sections or slot < a['x_observed']:
        return None
    captured = time.time()
    if not replay and captured >= slot:
        return None
    dated_sections = []
    old_post = [s[1] for s in sections if s[0]=='公式投稿']
    if urlsplit(u).hostname in ('x.com','twitter.com'):
        if len(old_post)!=1 or not re.fullmatch(r'/\w+/status/\d+', urlsplit(u).path):
            return None
        body = old_post[0]
        rows = [body]
        as_of = a['x_observed']
        raw_hash = sha256(body.encode()).hexdigest()
        note = 'observed_post'
    else:
        try:
            payload = get(u)
            page = parse(payload)
            if urljoin(u, metadata(page,'og:url')) != u:
                return None
            title_node = page.select_one('h1, title')
            title = metadata(page, 'og:title') or (text(title_node) if title_node else '')
            if not normal(ed['title']) or normal(ed['title']) not in normal(title):
                return None
            body_node = main_body(page)
            if body_node is None:
                return None
            published = version_time(page,'article:published_time','datePublished',press_release=bool(press_account(u)))
            modified = version_time(page,'article:modified_time','dateModified')
            if any(d > slot for d in (published, modified) if d):
                return None
            for node in body_node.select('footer,header,nav,aside,script,style,form,template,noscript,svg,[hidden],[aria-hidden="true"]'):
                node.decompose()
            body = text(body_node)
            rows = []
            for node in body_node.select('p,li,dd,td'):
                line = text(node)
                if (not node.select_one('p,li,dd,td') and 20<=len(line)<=950 and safe_text(line)
                        and not (REDACT.search(line) or SENSITIVE.search(line)) and line not in rows):
                    rows.append(line)
            raw_hash = sha256(payload).hexdigest()
            as_of = max((v for v in (published,modified) if v), default=None)
            note = 'dated_article'
            if as_of is None:
                if captured <= slot:
                    as_of, note = captured, 'captured_before_slot'
                else:
                    # Older collections admitted an exact URL but sometimes only a day-level date.
                    # Do not backdate newly read full HTML; only the old edition's bound text is usable.
                    dated_sections = [s[1] for s in sections]
                    as_of, note = a['x_observed'], 'dated_sections_in_full_article'
        except (OSError, HTTPException, ValueError):
            return None
    lines = lines_from(body)
    if not lines:
        return None
    allowed = None
    if dated_sections:
        evidence = normal(' '.join(dated_sections))
        allowed = [i for i,line in enumerate(lines,1) if len(normal(line))>=5 and normal(line) in evidence]
    doc = dict(eligible_lines=allowed,url=u,title=ed['title'],lines=lines,captured=captured,as_of=as_of,
               source_kind=note,raw_hash=raw_hash)
    return doc, rows


def excerpt_rows(rows, terms):
    ranked = sorted(enumerate(rows), key=lambda item:(-keywords_score(item[1], terms), item[0]))
    return [s[:650] for _,s in ranked[:4]]
