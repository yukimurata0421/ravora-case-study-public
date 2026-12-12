"""Opt-in second route for a Japanese X term after ``japanese_primary.resolve`` found nothing.

Links shared in the contemporaneous public posts are tried as candidate issuer records even
when their path does not look like a press page. Every candidate still passes the unchanged
``japanese_primary.record`` gates (issuer identity, dated before the observation, not updated
after it, two different posters corroborating the headline). A link is evidence of what was
shared, never by itself a reason for the trend. ``diagnose`` explains, per term, why no record
was accepted, without fetching anything beyond the frozen inputs the caller provides.
"""
from collections import Counter
from dataclasses import dataclass
import re
from urllib.parse import urlsplit

from ravora.japanese_primary import (Match, clean_url, parse, text, posts, public_record, record, resolve, search, bing,
                                      releases)

LIMIT = 8


VOICE = re.compile(r'当社|弊社|当企画|ご声援をいただ|当番組|を(?:発表|発売|公表|開催)いたします')
QUOTATION = re.compile(r'「[^「」]*」|『[^『』]*』|“[^”]*”')


def linked_record(url, get, name, entries, observed, *, audit=None):
    """A quotation from another organisation cannot establish the identity of the issuer."""
    data = get(url)
    host = urlsplit(url).hostname or ''
    if host != 'prtimes.jp' and not host.endswith(('.go.jp', '.lg.jp', '.ac.jp')):
        doc = parse(data)
        body = doc.select_one('.main-editor-content, article, main, #main, #contents, #contents_area2')
        if body and VOICE.search(text(body)[:10000]):
            for node in body.select('blockquote, q'):
                node.decompose()
            if not VOICE.search(QUOTATION.sub('', text(body)[:10000])):
                if audit is not None:
                    audit['一次資料の発行元を確定できず'] += 1
                return None
    return record(url, lambda target: data if target == url else get(target),
                  name, entries, observed, audit=audit)


def shared_links(entries):
    """Distinct https links from posts, most widely shared first (by distinct posters)."""
    posters = {}
    for e in entries:
        for item in e.get('urls') or ():
            url = clean_url(item.get('expandedUrl', '')) if isinstance(item, dict) else ''
            host = urlsplit(url).hostname or ''
            if url and host not in ('x.com', 'twitter.com', 'mobile.twitter.com'):
                posters.setdefault(url, set()).add(e['userId'])
    return sorted(posters, key=lambda u: (-len(posters[u]), u)), {u: len(v) for u, v in posters.items()}


def resolve_shared(name, observed, get, *, audit=None, base=None):
    """Run the original route first; only when it has no story, try shared non-record links."""
    base = base or resolve(name, observed, get, audit=audit)
    if base.story or base.reason in ('sensitive_event', 'context_unavailable', 'no_contemporary_posts', 'stopped'):
        return base, []
    entries = posts(get, name, observed)
    ordered, _ = shared_links(entries)
    tried = []
    for url in [u for u in ordered if not public_record(u)][:LIMIT]:
        try:
            story = linked_record(url, get, name, entries, observed, audit=audit)
        except (ValueError, OSError) as exc:
            tried.append((url, 'unavailable:' + str(exc)))
            continue
        tried.append((url, 'accepted' if story else 'rejected'))
        if story:
            return Match('matched_shared_link', story, base.unavailable_indexes, base.context), tried
    return base, tried


@dataclass(frozen=True)
class Diagnosis:
    term: str
    reason: str
    posts: int
    posters: int
    indexes_failed: tuple
    shared: int
    shared_saved: int
    shared_record_like: int
    detail: dict


def diagnose(name, observed, get, saved):
    """``saved(url) -> bool`` tells whether a frozen copy exists; nothing is fetched to decide it."""
    audit = Counter()
    base = resolve(name, observed, get, audit=audit)
    try:
        entries = posts(get, name, observed)
    except (ValueError, OSError, KeyError, TypeError):
        entries = []
    result, tried = resolve_shared(name, observed, get, audit=audit, base=base)
    ordered, counts = shared_links(entries)
    failed = []
    for provider in (search, bing, releases):
        try:
            provider(get, name.lstrip('#＃'))
        except Exception:
            failed.append(provider.__name__)
    return Diagnosis(name, result.reason, len(entries), len({e['userId'] for e in entries}), tuple(failed),
                     len(ordered), sum(1 for u in ordered if saved(u)), sum(1 for u in ordered if public_record(u)),
                     dict(audit=dict(audit), shared_tried=[(urlsplit(u).hostname, s) for u, s in tried],
                          shared_hosts=[(urlsplit(u).hostname, counts[u], saved(u)) for u in ordered[:8]]))
