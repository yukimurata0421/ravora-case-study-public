"""Match current JP trends to dated first-party programme, campaign and product records."""
from dataclasses import replace
from datetime import datetime, timedelta
import re
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from ravora.article_reading import Article, Edition, safe_text
from ravora.world_sources import SENSITIVE_EVENT, key

JST = ZoneInfo('Asia/Tokyo')
FNS = 'https://www.fujitv.co.jp/FNS/'
LAWSON = 'https://www.lawson.co.jp/lab/tsuushin/'
BANDAI = 'https://www.bandai.co.jp/candy/calendar/'
DAY = 86400


def text(node):
    return ' '.join(node.stripped_strings) if node else ''


def label(name):
    return key(name).replace(' ', '')


def article(title, publisher, url, day, subject, sections, expiry):
    if not safe_text(title) or SENSITIVE_EVENT.search(title):
        return None
    facts = tuple(dict.fromkeys((h, value, url, publisher) for h, value in sections
                  if safe_text(h) and safe_text(value) and not SENSITIVE_EVENT.search(h + value)))
    if len(facts) < 2:
        return None
    edition = Edition('ja', subject, '', title, day.strftime('%Y/%m/%d'), publisher,
                      url, '発行元が公表した情報に基づく独自解説', url, ())
    return Article(edition, (title,), '', (), expiry, origin='publisher_event',
                   source_sections=facts, source_revision=url, discovery_region='JP')


def fns(load, terms, now):
    candidates = {}
    for term in terms:
        normalized = label(term).replace('エフエヌエス', 'fns').replace('第一夜', '第1夜').replace('第二夜', '第2夜')
        match = re.fullmatch(r'(?:20\d\d)?fns歌謡祭第([12])夜', normalized)
        if match:
            candidates[term] = int(match[1])
    if not candidates:
        return
    doc = load(FNS)
    if doc is None:
        return
    title = text(doc.title)
    year = re.fullmatch(r'(20\d\d)\s*FNS歌謡祭\s*[-－]\s*フジテレビ', title)
    stamp = re.search(r'UPDATE:\s*(20\d\d\.\d{1,2}\.\d{1,2})', text(doc.select_one('h1.date')), re.I)
    if not year or not stamp:
        return
    updated = datetime.strptime(stamp[1], '%Y.%m.%d').replace(tzinfo=JST)
    if not 0 <= now - updated.timestamp() < 14 * DAY:
        return
    for term, night in candidates.items():
        if label(term)[:4].isdigit() and not label(term).startswith(year[1]):
            continue
        entries = []
        dates = set()
        section = '#special' if night == 1 else '#special2'
        for row in doc.select(f'{section} ul.day{night}'):
            parts = row.find_all('li', recursive=False)
            if len(parts) != 2:
                continue
            when = re.fullmatch(fr'{night}夜\s*■\s*(\d{{1,2}})月(\d{{1,2}})日放送', text(parts[0]))
            if when:
                date = datetime(int(year[1]), int(when[1]), int(when[2]), tzinfo=JST)
                dates.add(date)
                entries.append((f'第{night}夜の出演企画', text(parts[1])))
        if len(dates) != 1 or not entries:
            continue
        date, = dates
        if not -1 <= (date.date()-datetime.fromtimestamp(now,JST).date()).days <= 7:
            continue
        title = f'{year[1]} FNS歌謡祭 第{night}夜'
        sections = [('発表と放送予定日', f'{updated:%Y/%m/%d}更新の番組ページに、{date:%Y/%m/%d}放送予定として掲載。'), *entries]
        overview = text(doc.select_one('#main h1'))
        hosts = re.match(r'MC：([^\s]{2,40})\s', overview)
        if hosts and year[1] + '年' in overview:
            sections.append(('司会', hosts[1]))
        post = doc.select_one('#tw-area blockquote.twitter-tweet')
        if post and post.select_one('a[href^="https://x.com/fns_kayousai/status/"]'):
            schedule = re.search(fr'第{night}夜\s*{date.month}月{date.day}日\([月火水木金土日]\)\s*'
                                 r'([0-2]\d:[0-5]\d)[～〜]([0-2]\d:[0-5]\d)', text(post.p))
            if schedule and schedule[1] < schedule[2] < '24:00' and year[1] in text(post.p):
                sections.append(('この夜の放送予定時刻', f'第{night}夜は{date:%Y/%m/%d}の{schedule[1]}から{schedule[2]}までの予定。'))
        menu = doc.select_one(f'#menu ul.day-menu.day{night}')
        if menu and menu.select_one('.timetable .coming') and not menu.select_one('.timetable a[href]'):
            sections.append(('曲順の公表状況', f'第{night}夜のタイムテーブルは更新時点で公開予定。企画一覧から出演順や各出演者の時刻は判定できない。'))
        yield term, article(title, 'フジテレビ', FNS, updated, title, sections, (date+timedelta(days=2)).timestamp())


def bandai(load, terms, now):
    day = datetime.fromtimestamp(now, JST)
    by_title = {label(term):term for term in terms}
    # Around a month boundary, include releases from the preceding week.
    months = dict.fromkeys(d.strftime('%Y/%m') for d in (day, day-timedelta(days=7)))
    for month in months:
        calendar = load(BANDAI + month + '/')
        if calendar is None:
            continue
        for link in calendar.select('a[href]'):
            url = link.get('href', '')
            if not re.fullmatch(r'https://www\.bandai\.co\.jp/candy/products/20\d\d/\d{13,16}\.html', url):
                continue
            name = text(link.select_one('.itemName'))
            term = by_title.get(label(name))
            listed = text(link.select_one('.itemSchedule .fontEn'))
            if not term or not re.fullmatch(r'20\d\d\.\d{1,2}\.\d{1,2}', listed):
                continue
            release = datetime.strptime(listed,'%Y.%m.%d').replace(tzinfo=JST)
            if not 0 <= now-release.timestamp() < 8*DAY:
                continue
            doc = load(url)
            if doc is None:
                continue
            head = text(doc.select_one('.itemDetailWrapper h2'))
            canonical = doc.select_one('meta[property="og:url"]')
            if not canonical or canonical.get('content') != url or label(head) != label(name):
                continue
            fields = {text(r.th):text(r.td) for r in doc.select('table.itemDetailBox tr') if r.th and r.td}
            actual = re.fullmatch(r'(\d{4})年(\d{1,2})月(\d{1,2})日\s*発売', fields.get('発売日','').replace(' ',''))
            if not actual or tuple(map(int,actual.groups())) != (release.year,release.month,release.day):
                continue
            sections = [(k, fields[k]) for k in ('発売日','価格','売場','対象年齢') if fields.get(k)]
            info = doc.select_one('div.post')
            if info:
                sections.extend(('同梱物', line.lstrip('●')) for line in info.stripped_strings if line.startswith('●'))
                for note in info.select('ul.attentionList li'):
                    value = text(note).lstrip('※')
                    if '希望小売価格' in value or '開始日' in value:
                        sections.append(('販売条件', value))
            yield term, article(head, 'バンダイ', url, release, head, sections, release.timestamp()+8*DAY)


def lawson(load, terms, now):
    # Match the whole fair title, including the official social tag prefix if present.
    fairs = {label(t).removeprefix('ローソンで'):t for t in terms if label(t).endswith('フェア')}
    if not fairs:
        return
    index = load(LAWSON)
    if index is None:
        return
    for link in index.select('a[href]'):
        url = urljoin(LAWSON, link['href'])
        if not re.fullmatch(r'https://www\.lawson\.co\.jp/lab/tsuushin/art/\d+_\d+\.html',url):
            continue
        headline = text(link.select_one('.lab_top_title_article'))
        title = re.fullmatch(r'(?:【[^】]{1,30}】)?(.{2,50}フェア)開催[!！]?', headline)
        date = text(link.find('time'))
        if not title or label(title[1]) not in fairs or not re.fullmatch(r'20\d\d\.\d\d\.\d\d',date):
            continue
        published = datetime.strptime(date,'%Y.%m.%d').replace(tzinfo=JST)
        if not 0 <= now-published.timestamp() < 7*DAY:
            continue
        doc = load(url)
        if doc is None:
            continue
        canonical = doc.select_one('meta[property="og:url"]')
        if (not canonical or urljoin(url,canonical.get('content','')) != url
                or text(doc.select_one('.article_title_top')) != headline or text(doc.select_one('#subhead time')) != date):
            continue
        term = fairs[label(title[1])]
        quoted_term = 'ローソンで' + title[1]
        matched_post = False
        sections = []
        for p in doc.select('.blockTemplateArea p'):
            parts = list(p.stripped_strings)
            if len(parts) == 3 and '発売' in parts[1] and re.fullmatch(r'ローソン標準価格\s*[\d,]+円[（(]税込[）)]',parts[2]):
                following = p.find_next_sibling('p')
                description = text(following) if following and not following.find('br') else ''
                details = '。'.join(parts) + '。'
                if description and not description.startswith(('■', '※')) and len(description) <= 200 and safe_text(description):
                    details += description
                sections.append((parts[0], details))
                note_node = following.find_next_sibling() if following else None
                note = text(note_node) if note_node and 'chushaku' in note_node.get('class', ()) else ''
                if note.startswith('※') and 'お取り扱いがございません' in note:
                    sections.append((parts[0] + 'の取扱店舗', note.lstrip('※')))
            elif (p.select_one('a[href="https://twitter.com/akiko_lawson"], a[href="https://x.com/akiko_lawson"]')
                  and label(text(p.b).strip('「」')) == label(quoted_term)
                  and 'をフォローし' in text(p) and 'とコメントを付けて引用ポスト' in text(p)):
                matched_post = True
                sections.append(('公式Xでの応募方法', f'ローソン公式アカウントをフォローし、対象の投稿に「{quoted_term}」とコメントして引用ポストする応募方式。'))
            elif len(parts) >= 2 and parts[0] in ('■プレゼント賞品', '■プレゼント人数', '■引用ポスト期間'):
                sections.append((parts[0][1:], ' '.join(parts[1:])))
        if label(term).startswith('ローソンで') and not matched_post:
            continue
        yield term, article(title[1], 'ローソン', url, published, title[1]+' '+date, sections, published.timestamp()+7*DAY)


class JapaneseAnnouncements:
    def __init__(self):
        self.pages = {}

    def find(self, grouped, get, now):
        terms = tuple(dict.fromkeys(row[0] for signals in grouped.values() for row in signals.values()))
        if not terms:
            return ()
        self.pages = {url:value for url,value in self.pages.items() if now < value[0]}

        def load(url):
            if url not in self.pages:
                try:
                    page = BeautifulSoup(get(url).decode('utf-8-sig'), 'html.parser')
                except (OSError, ValueError):
                    self.pages[url] = now + 180, None
                else:
                    self.pages[url] = now + 1200, page
            return self.pages[url][1]

        found = []
        for source in (fns, bandai, lawson):
            try:
                for term, story in source(load,terms,now):
                    if story:
                        found.append(replace(story,trend=term))
            except (OSError,ValueError):
                continue
        return tuple(found)
