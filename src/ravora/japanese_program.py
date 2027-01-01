"""Prewrite ten Japanese subjects from dated JP observations and reviewed chapters."""
from dataclasses import asdict, replace
from datetime import datetime
from difflib import SequenceMatcher
from hashlib import sha256
import json
import re
import unicodedata

from ravora.article_reading import Article, Edition, EditionHeld, Line, feature_sentences
from ravora.conversation_series import estimated_seconds
from ravora.japanese_announcements import JST
from ravora.japanese_manuscript import _draft, broadcast_copy, campaign_brief, quoted_definition
from ravora.news_followup import Library, feature_sources, passages

TARGETS = (20, 20, 20, 12, 12, 12, 12, 4, 4, 4)
LOOKBACK = 72 * 3600
RELATIVE = re.compile(r'本日|今日|きょう|今夜|昨日|あす|明日|今週|先週|来週|今月|先月|来月|今年|昨年|現在|トレンド入り')
SCHEMA = 'ravora.ja.prewritten.v1'


def day_at(timestamp):
    return datetime.fromtimestamp(timestamp, JST).date()


def article_from(raw):
    fields = dict(raw)
    fields['edition'] = Edition(**fields['edition'])
    return Article(**fields)


def select_topics(articles, slot, previous, held=()):
    chosen = {}
    for a in sorted(articles, key=lambda a: (a.x_observed, len(a.source_sections)), reverse=True):
        if (a.discovery != 'x_jp' or a.discovery_region != 'JP' or not a.event_terms
                or not a.x_ranks or not 0 <= slot-a.x_observed <= LOOKBACK or not a.source_sections
                or set(a.event_terms).intersection(held)):
            continue
        chosen.setdefault(a.topic_key, a)
    # The work's introduction and a dated announcement about it belong to one subject.
    events = [a for a in chosen.values() if a.origin != 'wiki_background']
    def rank(a):
        same_day = day_at(a.x_observed) == day_at(slot)
        size = sum(len(s[1]) for s in a.source_sections)
        return (a.topic_key not in previous, same_day, min(size, 8000), a.x_observed, -min(a.x_ranks))
    ordered = sorted(chosen.values(), key=rank, reverse=True)
    selected, terms = [], set()
    for a in ordered:
        if terms.intersection(a.event_terms) or (a.origin == 'wiki_background' and any(
                set(a.event_terms).intersection(e.event_terms) or e.wiki_url == a.wiki_url for e in events)):
            continue
        selected.append(a)
        terms.update(a.event_terms)
        if len(selected) == len(TARGETS):
            break
    return selected


def normal(text):
    return ''.join(c for c in unicodedata.normalize('NFKC', text).casefold() if c.isalnum())


def same_chapter(text, earlier):
    key = normal(text)
    return bool(key) and any(key in other or (min(len(key), len(other)) >= .8 * max(len(key), len(other))
                       and SequenceMatcher(None, key, other, autojunk=False).ratio() >= .86) for other in earlier)


def evidence_key(article, urls):
    records = [s for s in article.source_sections if s[2] in urls]
    return sha256(json.dumps(records, ensure_ascii=False).encode()).hexdigest()


def reusable(chapter, article):
    return (article.wiki_url and chapter['urls'] == [article.wiki_url] and
            not RELATIVE.search(chapter['text']) and chapter['source_hash'] == evidence_key(article, chapter['urls']))


def dated_brief(article, slot):
    """One short, attributed, self-contained factual sentence from the identified issuer."""
    date = article.edition.date.replace('/','-')
    try:
        published = datetime.fromisoformat(date).date()
    except ValueError:
        return None
    if published > day_at(slot):
        return None
    url = article.edition.url
    for _, body, source, publisher in article.source_sections:
        if source != url or source == article.wiki_url or not publisher:
            continue
        for sentence in re.findall(r'[^。！？]+。',body):
            sentence = sentence.strip()
            if (not 25 <= len(sentence) <= 100 or RELATIVE.search(sentence)
                    or sentence.startswith(('また','なお','当','その','これ','同','※','・','「'))
                    or any(sentence.count(a)!=sentence.count(b) for a,b in [('「','」'),('（','）'),('『','』')])
                    or not re.search(r'「[^」]{2,35}」',sentence) or not re.search(r'第[0-9０-９]|[年月日時]|対象|開始|発売|放送|開催',sentence)
                    or re.search(r'同日|同社|台詞|歌詞|特典|おすすめ|お得|クーポン|割引|ぜひ|ください|！|https?://',sentence)):
                continue
            text = f'{published.year}年{published.month}月{published.day}日の{publisher}の発表から、一文を紹介します。「{sentence}」'
            return dict(heading='発表に記された事実',text=text,urls=[url],written_for=int(slot),
                        proof=sha256((url+date+sentence).encode()).hexdigest(),
                        source_hash=evidence_key(article,[url]),method='issuer_quote')
    return None


def fill_from_bank(topics, articles, prior_plans, slot, held):
    empty = [t for t in topics if not t['available']]
    if not empty and len(topics) >= len(TARGETS):
        return
    used = {t['key'] for t in topics}
    used_terms = {term for t in topics for term in t['article']['event_terms']}
    bank = {}
    sources = list(articles)
    for date, plan in sorted(prior_plans.items()):
        if 0 < slot-date <= 30*86400:
            for item in plan['topics']:
                bank.setdefault(item['key'],[]).extend(item['available'])
                if item['available']:
                    sources.append(article_from(item['article']))
    candidates = select_topics([a for a in sources if a.topic_key in bank and a.topic_key not in used],
                               slot,(),set(held)|used_terms)
    alternatives = []
    for a in candidates:
        standalone = [c for c in bank[a.topic_key] if reusable(c,a)
                      and normal(a.edition.subject) in normal(c['text'])]
        if standalone:
            # A returning topic contributes a standalone explanation, not yesterday's whole feature.
            chapter = max(standalone,key=lambda c:estimated_seconds([c['text']],'ja'))
            alternatives.append((a,chapter))
    alternatives.sort(key=lambda pair:estimated_seconds([pair[1]['text']],'ja'),reverse=True)
    for a,c in alternatives:
        if empty:
            item = empty.pop(0)
            item['replaced_title'] = item['title']
            item['replaced_key'] = item['key']
        elif len(topics) < len(TARGETS):
            item = dict(target_minutes=TARGETS[len(topics)])
            topics.append(item)
        else:
            break
        item.update(key=a.topic_key,title=a.edition.title,article=asdict(a),available=[c])


def source_batches(article):
    # Keep each document passage whole. Write several related paragraphs per request.
    batches, batch, size = [], [], 0
    for section in article.source_sections:
        if batch and size + len(section[1]) > 2400:
            batches.append(batch)
            batch, size = [], 0
        batch.append(section)
        size += len(section[1])
    if batch:
        batches.append(batch)
    return batches


def write_chapters(article, sections, ask, slot, existing, target):
    subset = replace(article, source_sections=sections)
    checks = feature_sources(subset, Library(None, lambda: article.x_observed))
    dated = day_at(article.x_observed) < day_at(slot)
    def request(purpose, prompt, data, schema, tokens, temp):
        if purpose == 'ja_manuscript_write':
            allowance = 2400 if target >= 12 else 1200
            prompt += (' 放送日は' + day_at(slot).isoformat() + '。出典の日付は絶対日付で伝える。'
                       '直近の話題の振り返りでは当時の発表として説明する。')
        else:
            allowance = 1000 if target >= 12 else 700
        return ask(purpose, prompt, data, schema, min(allowance,tokens), temp)
    previous = [c['text'] for c in existing]
    try:
        for draft in _draft(subset, checks, request, (), previous):
            lines = broadcast_copy(subset, draft)
            if not lines:
                continue
            body = ''.join(l.text for l in lines)
            if dated and RELATIVE.search(body):
                continue
            first = lines[0]
            urls = list(first.source_urls)
            if not urls or not set(urls) <= {s[2] for s in sections}:
                continue
            yield dict(heading=first.question, text=body, urls=urls, proof=first.evidence_sha256,
                       source_hash=evidence_key(article,urls), written_for=int(slot))
    except EditionHeld:
        return


def fit_chapters(topics, prior_text):
    """Use complete chapters. Allocate unused minutes to the leads after the first pass."""
    seen, seconds = set(), 0.
    for item in topics:
        item['chapters'] = []
    def fit(item, limit):
        nonlocal seconds
        elapsed = sum(c['seconds'] for c in item['chapters'])
        for chapter in item['available']:
            text = chapter['text']
            facts = set(feature_sentences(text,'ja'))
            duration = estimated_seconds([text],'ja')
            if (not facts or seen & facts or not duration or elapsed + duration > limit
                    or seconds + duration > 7200 + 15):
                continue
            copy = dict(chapter, seconds=duration, repeated=same_chapter(text,prior_text))
            item['chapters'].append(copy)
            elapsed += duration
            seconds += duration
            seen.update(facts)
    for item in topics:
        fit(item, item['target_minutes']*60 + 15)
    for item in topics[:3]:
        if seconds < 7200:
            fit(item, min(1800, sum(c['seconds'] for c in item['chapters']) + 7200-seconds+15))
    for item in topics:
        item['seconds'] = sum(c['seconds'] for c in item['chapters'])
        item['overlap_seconds'] = sum(c['seconds'] for c in item['chapters'] if c['repeated'])


def prepare(slot, articles, prior_plans, previous_text, ask_for, held=()):
    articles = list(articles)
    prior = prior_plans.get(int(slot)-86400, {})
    prev_keys = {t['key'] for t in prior.get('topics',[]) if t['chapters']}
    selected = select_topics(articles,slot,prev_keys,held)
    topics, batches = [], []
    for a, target in zip(selected,TARGETS):
        cached = {}
        for day, plan in sorted(prior_plans.items()):
            if not 0 < slot-day <= 30*86400:
                continue
            for topic in plan['topics']:
                if topic['key'] == a.topic_key:
                    for c in topic['available']:
                        if reusable(c,a):
                            cached[normal(c['text'])] = c
        topics.append(dict(key=a.topic_key, title=a.edition.title, target_minutes=target,
                           article=asdict(a), available=list(cached.values())))
        batches.append(source_batches(a))
    from ravora.adapters.errors import ProviderError
    for n in range(max(map(len,batches),default=0)):
        for idx,(item,a) in enumerate(zip(topics,selected)):
            if n >= len(batches[idx]):
                continue
            known = item['available']
            if estimated_seconds([c['text'] for c in known],'ja') >= item['target_minutes']*60:
                continue
            try:
                known.extend(write_chapters(a, batches[idx][n], ask_for(a,n),slot,known,item['target_minutes']))
            except ProviderError as exc:
                item.setdefault('stops',[]).append(str(exc))
        # Prefer fresh chapters on the same subject. Retain older chapters that add distinct facts.
    for item in topics:
        article = article_from(item['article'])
        if not item['available']:
            checks = feature_sources(article,Library(None,lambda: article.x_observed))
            lines = campaign_brief(article,checks)
            if not lines and article.origin == 'wiki_background':
                for section,check in zip(article.source_sections,checks):
                    if section[0].startswith('背景・'):
                        lines = quoted_definition(article,section,check)
                        if lines:
                            break
            if lines:
                first = lines[0]
                urls = list(first.source_urls)
                item['available'].append(dict(heading=first.question,text=''.join(l.text for l in lines),
                                              urls=urls,proof=first.evidence_sha256,written_for=int(slot),
                                              source_hash=evidence_key(article,urls)))
            else:
                brief = dated_brief(article, slot)
                if brief:
                    item['available'].append(brief)
        item['available'].sort(key=lambda c: c['written_for'] != slot)
    fill_from_bank(topics, articles, prior_plans, slot, held)
    fit_chapters(topics, previous_text)
    return dict(schema=SCHEMA, slot=int(slot), topics=topics, goal_seconds=7200,
                seconds=sum(t['seconds'] for t in topics), overlap_seconds=sum(t['overlap_seconds'] for t in topics))


def readings(plan, slot):
    from ravora import japanese_trend_program
    if plan.get('schema') == japanese_trend_program.SCHEMA:
        return japanese_trend_program.readings(plan, slot)
    if plan.get('schema') not in (SCHEMA,'ravora.ja.prewritten.v2','ravora.ja.prewritten.v3','ravora.ja.prewritten.v4') or plan.get('slot') != slot:
        raise ValueError('Japanese program slot mismatch')
    if len(plan['topics']) > len(TARGETS) or len({t['key'] for t in plan['topics']}) != len(plan['topics']):
        raise ValueError('Japanese program requires distinct subjects')
    result = {}
    for topic, target in zip(plan['topics'],TARGETS):
        if topic['target_minutes'] != target:
            raise ValueError('invalid Japanese program duration')
        a = article_from(topic['article'])
        if not topic['chapters']:
            continue
        if (not 0 <= slot - a.x_observed <= LOOKBACK or a.topic_key != topic['key'] or not a.event_terms
                or a.discovery != 'x_jp' or a.discovery_region != 'JP' or a.edition.language != 'ja'):
            raise ValueError('invalid Japanese program provenance')
        a = replace(a, expires=slot+7200, planned_minutes=30 if topic['target_minutes']==20 else topic['target_minutes']+1)
        chapters = []
        if plan['schema'] != SCHEMA:
            from ravora.japanese_perspective import read_take
            if any(c.get('kind') not in ('explanation','perspective','followup','issuer_detail') for c in topic['chapters']):
                raise ValueError('unknown Japanese chapter kind')
            personal = [i for i,c in enumerate(topic['chapters']) if c.get('kind')=='perspective']
            if len(personal)!=1 or personal[0]==0:
                raise ValueError('Japanese subject requires its own grounded take')
            i = personal[0]
            parent_i = i-1
            if topic['chapters'][parent_i].get('kind')=='issuer_detail':
                parent_i -= 1
            if parent_i < 0:
                raise ValueError('Japanese take has no original explanation')
            c, parent = topic['chapters'][i], topic['chapters'][parent_i]
            checked = read_take(c['point']+'|'+c['reason'],c['basis'],parent,set())
            if (not checked or c['basis'] not in parent['text'] or parent.get('kind')!='explanation'
                    or any(c.get(k)!=v for k,v in checked.items())):
                raise ValueError('Japanese take does not match its premise')
        followups=[i for i,c in enumerate(topic['chapters']) if c.get('kind')=='followup']
        if followups:
            from ravora.japanese_followup import SCHEMA as FOLLOWUP_SCHEMA, validate
            if plan['schema'] not in (FOLLOWUP_SCHEMA, 'ravora.ja.prewritten.v4') or len(followups)!=1 or followups[0]==0:
                raise ValueError('invalid Japanese follow-up position')
            i=followups[0]
            validate(topic['chapters'][i],topic['chapters'][i-1],a,slot,plan.get('replay',False))
        issuer = [c for c in topic['chapters'] if c.get('kind')=='issuer_detail']
        if issuer:
            from ravora.japanese_issuer_details import SCHEMA as ISSUER_SCHEMA, validate as validate_issuer
            if plan['schema']!=ISSUER_SCHEMA or len(issuer)!=1 or personal[0] < 2 or issuer[0] is not topic['chapters'][personal[0]-1]:
                raise ValueError('invalid original publisher chapter position')
            validate_issuer(issuer[0],topic,slot,plan.get('replay',False))
        for c in topic['chapters']:
            if (not c['urls'] or not set(c['urls']) <= {s[2] for s in a.source_sections}
                    or c['source_hash'] != evidence_key(a,c['urls']) or not re.fullmatch('[a-f0-9]{64}',c['proof'])):
                raise ValueError('Japanese chapter evidence mismatch')
            heading = (a.edition.subject+'についてのRayの所感' if c.get('kind')=='perspective' else c['heading'])
            chapters.append(tuple(Line('discussion',0,part,c['urls'][0],heading,a.topic_key+'/'+heading,
                                       c['proof'],a.expires,source_urls=tuple(c['urls'])) for part in passages(c['text'],'ja')))
        result[a.topic_key] = (a, tuple(chapters))
    return result
