"""Editorial arrangement for a prewritten Japanese plan (opt-in, outside the pinned modules).

* ``arrange_plan`` reorders verified chapters of an original-publisher subject so the dated
  announcement is introduced before encyclopaedic background.  No chapter text, proof or
  source is changed; a topic is only reordered when the pinned ``readings`` still accepts it.
* ``entry_lines`` derives short spoken signposts from fields already in the plan (subject,
  X observation time and rank, issuer and announcement date).  They are labelled ``案内``,
  carry no source, are never counted as facts, and say plainly when the reason a subject was
  discussed on X has not been confirmed by a public record.
* ``readings_with_entries`` returns the same structure as ``japanese_program.readings`` with
  those signposts prepended to chapters.  The live loader does not call it.
"""
from copy import deepcopy
from datetime import datetime
import re
from urllib.parse import urlsplit

from ravora.article_reading import Line
from ravora.japanese_announcements import JST

VERSION = 'ja-entry-1'
SIGNPOST = '案内'
UNKNOWN = '経緯は公式の資料で確認できていません。'


def _background(chapter):
    return bool(chapter.get('urls')) and all(urlsplit(u).hostname == 'ja.wikipedia.org' for u in chapter['urls'])


def _units(chapters):
    """Group each take with the chapter it rests on (and an issuer detail between them),
    and each follow-up with the chapter it answers. Return None when the layout is unknown."""
    takes = [i for i, c in enumerate(chapters) if c.get('kind') == 'perspective']
    if len(takes) != 1 or takes[0] == 0:
        return None
    t = takes[0]
    start = t - 1
    if chapters[start].get('kind') == 'issuer_detail':
        start -= 1
    if start < 0 or chapters[start].get('kind') != 'explanation':
        return None
    units, i = [], 0
    while i < len(chapters):
        if i == start:
            units.append(list(range(start, t + 1)))
            i = t + 1
        elif i + 1 < len(chapters) and chapters[i + 1].get('kind') == 'followup':
            units.append([i, i + 1])
            i += 2
        elif chapters[i].get('kind') in ('explanation',):
            units.append([i])
            i += 1
        else:
            return None
    return units


def announcement_first(topic):
    """Return the chapter order with original-publisher units before background units."""
    if topic['article'].get('origin') == 'wiki_background':
        return None
    units = _units(topic['chapters'])
    if not units:
        return None
    ordered = sorted(units, key=lambda u: _background(topic['chapters'][u[0]]))
    order = [i for u in ordered for i in u]
    return order if order != list(range(len(order))) else None


def repair_framing(topic, slot):
    """Replace an unsupported take with a source-bound angle on its publisher's own introduction."""
    from ravora.conversation_series import estimated_seconds
    from ravora.japanese_editorial_angles import editorial_angle
    from ravora.japanese_perspective import read_take
    old = next((c for c in topic['chapters'] if c.get('kind') == 'perspective'), None)
    if (not old or old.get('repeated') or not unsupported_framing(topic)
            or any(c.get('kind') == 'followup' for c in topic['chapters'])):
        return None
    for parent in topic['chapters']:
        if parent.get('kind') != 'explanation' or _background(parent):
            continue
        angle = editorial_angle(parent)
        if not angle:
            # The source explicitly describes two separate activities on opposite sides of a performance.
            match = re.search(r'開演前[^。]{1,75}?[と、][^。]{0,7}終演後[^。]{1,60}', parent['text'])
            if not match:
                continue
            angle = (match.group(), '私が気になったのは、開演前と終演後の両方に集まる機会があることです。'
                     '|始まる前なら何を楽しみにしているか、終わった後ならどの場面が心に残ったか。'
                     '同じ公演でも、話したくなることが変わりそうです。')
        take = read_take(angle[1], angle[0], parent, set())
        if not take:
            continue
        take.update(written_for=slot, method='source_relation', repeated=False,
                    seconds=estimated_seconds([take['text']], 'ja'))
        detail = [c for c in topic['chapters'] if c.get('kind') == 'issuer_detail']
        remaining = [c for c in topic['chapters'] if c is not old and c.get('kind') != 'issuer_detail']
        idx = remaining.index(parent) + 1
        topic['chapters'] = remaining[:idx] + detail + [take] + remaining[idx:]
        delta = take['seconds'] - old['seconds']
        topic['seconds'] += delta
        topic['perspective_seconds'] += delta
        return delta
    return None


def arrange_plan(plan, slot):
    """Deep-copied plan with reordered chapters where valid; report per topic."""
    from ravora.japanese_program import readings
    readings(plan, slot)
    out = deepcopy(plan)
    report = []
    for topic in out['topics']:
        order = announcement_first(topic)
        row = dict(key=topic['key'], status='unchanged')
        if order:
            before = topic['chapters']
            topic['chapters'] = [before[i] for i in order]
            try:
                readings(out, slot)
                row.update(status='announcement_first', order=order)
            except ValueError as exc:
                topic['chapters'] = before
                row.update(status='kept_invalid_order', reason=str(exc))
        delta = repair_framing(topic, slot)
        if delta is not None:
            out['seconds'] += delta
            out['perspective_seconds'] += delta
            row['framing_repaired'] = True
        report.append(row)
    readings(out, slot)
    out['editorial'] = dict(version=VERSION, arranged=report)
    return out, report


def spoken_name(article):
    ed = article['edition']
    if ed['title'].endswith('についての公式投稿'):
        return ed['title'][:-len('についての公式投稿')].lstrip('#＃')
    if article.get('origin') == 'wiki_background':
        return re.sub(r'\s*[（(][^）)]*[）)]\s*$', '', ed['subject']).strip()
    for pattern in (r'『([^』]{3,40})』', r'「([^」]{3,40})」'):
        m = re.search(pattern, ed['title'])
        if m:
            return m[1].strip()
    head = re.split(r'[！!？?\s　【】]', re.sub(r'^【[^】]*】', '', ed['title']).strip())[0]
    return head[:40] or ed['title'][:40]


def _when(stamp, slot):
    t = datetime.fromtimestamp(stamp, JST)
    year = '' if t.year == datetime.fromtimestamp(slot, JST).year else f'{t.year}年'
    return f'{year}{t.month}月{t.day}日{t.hour}時{t.minute}分'


def _date(value, slot):
    m = re.match(r'(\d{4})[/-](\d{1,2})[/-](\d{1,2})', value or '')
    if not m:
        return ''
    y, mo, d = map(int, m.groups())
    return ('' if y == datetime.fromtimestamp(slot, JST).year else f'{y}年') + f'{mo}月{d}日'


def _trend(term):
    term = term.strip()
    return f'ハッシュタグ「{term[1:]}」' if term[:1] in '#＃' else f'「{term}」'


REENTRY_SECONDS = 60


def entry_lines(topic, slot, reentry=True):
    """[(chapter_index, text)] for the topic as currently ordered.

    The opening always names the subject. Later chapters get a short re-entry only when the
    subject has not been spoken in the preceding REENTRY_SECONDS of this subject's reading."""
    from ravora.conversation_series import estimated_seconds
    from ravora.japanese_program import normal
    a = topic['article']
    name = spoken_name(a)
    keys = {k for k in (normal(name), normal(a['trend'].lstrip('#＃'))) if len(k) >= 2}
    background_only = a.get('origin') == 'wiki_background'
    term = '' if normal(a['trend'].lstrip('#＃')) in normal(name) else _trend(a['trend']) + 'が'
    seen = f"{_when(a['x_observed'], slot)}に、Xの日本のトレンドに{term}入っていました。"
    out, clock, last = [], 0.0, None
    for i, c in enumerate(topic['chapters']):
        kind = c.get('kind')
        recent = last is not None and clock - last < REENTRY_SECONDS
        text = ''
        if i == 0:
            if background_only:
                text = f'{name}の話題です。{seen}{UNKNOWN}以下はWikipediaによる背景です。'
            else:
                issuer, day = a['edition']['publisher'], _date(a['edition']['date'], slot)
                text = f'{name}の話題です。{seen}' + (f'関連する{issuer}の{day}の発表です。' if day else '')
        elif kind == 'perspective':
            lead = '背景についてのRayの感想です。' if background_only else 'ここからはRayの感想です。'
            text = lead if recent else f'{name}について、' + lead
        elif kind == 'issuer_detail':
            text = ''
        elif not recent:
            text = f'{name}の背景の続きです。経緯は確認できていません。' if background_only else f'{name}の話の続きです。'
        elif not background_only and _background(c) and not _background(topic['chapters'][i - 1]):
            text = 'ここからは背景です。'
        if text and (reentry or i == 0):
            out.append((i, text))
            if any(k in normal(text) for k in keys):
                last = clock
            clock += estimated_seconds([text], 'ja')
        body = c['text']
        # Track where the subject was last spoken inside the chapter, approximately by position.
        positions = [normal(body).rfind(k) for k in keys if k in normal(body)]
        length = estimated_seconds([body], 'ja')
        if positions:
            last = clock + length * max(positions) / max(len(normal(body)), 1)
        clock += length
    return out


def readings_with_entries(plan, slot, reentry=True, *, activities=None):
    """Pinned readings plus unsourced signposts at chapter starts (text pipeline only)."""
    from ravora.japanese_program import readings
    from ravora.news_followup import passages
    base = readings(plan, slot)
    by_key = {t['key']: t for t in plan['topics']}
    result = {}
    for key, (article, chapters) in base.items():
        topic = by_key[key]
        activity = (activities or {}).get(key)
        visible = range(len(topic['chapters']))
        signs = dict(entry_lines(topic, slot, reentry))
        merged = []
        for i, lines in zip(visible, chapters):
            if i == 0 and activity:
                # This is the compiled decision just verified against the contemporaneous posts and dated page.
                from hashlib import sha256
                proof = sha256((activity['url'] + '\n' + activity['entry_script']).encode()).hexdigest()
                head = tuple(Line('discussion', 0, part, activity['url'], '当時の動き', key + '/当時の動き', proof,
                                  article.expires, source_urls=(activity['url'],))
                             for part in passages(activity['entry_script'], 'ja'))
                lines = head + tuple(lines)
            elif i in signs:
                head = tuple(Line('discussion', 0, part, '', SIGNPOST, key + '/' + SIGNPOST + str(i), '',
                                  article.expires) for part in passages(signs[i], 'ja'))
                lines = head + tuple(lines)
            merged.append(lines)
        result[key] = (article, tuple(merged))
    return result


FRAMING = re.compile(r'([^\s、。「」]{2,14})という(テーマ|コンセプト|狙い|意図|目的|メッセージ)')


def unsupported_framing(topic):
    """Report-only: a take that names a theme/intent whose category word is absent from every
    chapter of the subject (e.g. 'Xというテーマ' when no source calls anything a theme)."""
    sources = ''.join(c['text'] for c in topic['chapters'] if c.get('kind') != 'perspective')
    found = []
    for c in topic['chapters']:
        if c.get('kind') == 'perspective':
            for phrase, word in FRAMING.findall(c['text']):
                if word not in sources:
                    found.append(dict(phrase=phrase + 'という' + word, missing=word,
                                      phrase_in_sources=phrase in sources or phrase in topic['article'].get('trend', '')))
    return found
