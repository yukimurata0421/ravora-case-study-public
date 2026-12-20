"""1920×1080 Ray broadcast artwork, shared by the encoder and browser preview."""
from dataclasses import dataclass
from functools import lru_cache
from itertools import islice
import json
import math
from pathlib import Path
import re
import time
from urllib.parse import urlsplit

import numpy as np
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent / 'web/live'
SIZE = (1920, 1080)
# The v2 rig is a 1080 square with transparent padding on both sides.
AVATAR_X, AVATAR_Y = -140, 90
DESK_X, COLUMN_TOP, COLUMN = 807, 108, 1065
CHAT_WIDTH, CARD_HEIGHT = 534, 389
CREAM, MUTED, DIM = '#F6F2ED', '#D1C9C1', '#ABA39A'
AMBER, BLUE, SAGE = '#F4B76A', '#8ECAE6', '#9FD6C9'
PANEL, RULE = '#19191F', '#33333B'
STEPS = (('読む', '感想', '疑問'), ('Reading', 'Ray’s take', 'Question'))
DISCOVERY = {'google_trends': 'Google Trends RSS', 'google_news': 'Google News RSS',
             'yahoo_jp_news': 'Yahoo!ニュース', 'x_jp': 'X · JP', 'x_us': 'X · US'}
INTRO = re.compile(
    r'(?:^|[！!。、,\s])(?:初見(?:です|だよ|ですが|[！!。、,\s]|$)|初めまして|はじめまして|初めて来ました)'
    r'|自己紹介(?:を)?(?:して|お願い)|(?:レイ|Ray)ってどんな(?:AI|人|子)'
    r"|\b(?:first time here|I[’']?m new here|introduce yourself|who are you)\b", re.I)
FACES = {'neutral':'01_neutral','joy':'03_happy','surprise':'04_surprised',
         'thinking':'05_thinking_front_gaze','concerned':'08_concerned'}
CJK = re.compile(r'[^\x00-\u024f\u2000-\u206f]')
CAPTION_WIDTH = 1740
CAPTION_PROFILES = ((32, 2), (28, 3))
LATIN_WORD_END = re.compile(r"[A-Za-z0-9_'’-]+$")
FULL_WIDTH = re.compile(r'[\u3000-\u30ff\u3400-\u9fff\uff01-\uff60]+')
NO_LINE_START = '。、！？：；，．」』】）》〉,.!?;:%)]'
NO_LINE_END = '「『【（《〈(['


@dataclass(frozen=True)
class ChatLine:
    name: str
    text: str


@lru_cache(maxsize=48)
def font(size, bold=False, cjk=False):
    if cjk:
        style = 'Bold' if bold else 'Regular'
        return ImageFont.truetype(f'/usr/share/fonts/opentype/noto/NotoSansCJK-{style}.ttc',size)
    face = ImageFont.truetype(str(ROOT/'fonts/PlusJakartaSans.ttf'),size)
    face.set_variation_by_axes([700 if bold else 500])
    return face


def typeface(text, size, bold=False):
    return font(size,bold,bool(CJK.search(text)))


def _caption_rows(text, face, width, *, prefer_phrases=False):
    """Break at measured widths, keeping words and Japanese punctuation together."""
    start = 0
    while start < len(text):
        # Bound the width probes to roughly one row, even for a very long cue.
        cells = max(1, width // face.size)
        high = min(len(text), start + cells)
        low = start
        if FULL_WIDTH.fullmatch(text, start, high):
            # A full-width row only needs one measurement in the usual case.
            if face.getlength(text[start:high]) <= width:
                low = high
        else:
            while face.getlength(text[start:high]) <= width:
                low = high
                if high == len(text):
                    break
                high = min(len(text), high + cells)
        while low + 1 < high:
            mid = (low + high) // 2
            if face.getlength(text[start:mid]) <= width:
                low = mid
            else:
                high = mid
        end = max(start + 1, low)
        if end < len(text):
            while end > start + 1 and (text[end] in NO_LINE_START or text[end-1] in NO_LINE_END):
                end -= 1
            if LATIN_WORD_END.fullmatch(text[end]):
                word = LATIN_WORD_END.search(text[start:end])
                if word and word.start():
                    end = start + word.start()
            if prefer_phrases:
                tail = start + (end - start) // 2
                stop = max(text.rfind(mark, tail, end) for mark in '。、！？')
                if stop >= tail and text[stop+1] not in NO_LINE_START:
                    end = stop + 1
        yield text[start:end].rstrip()
        start = end
        while start < len(text) and text[start].isspace():
            start += 1


def caption_layout(text, *, host_transcript=False):
    text = ' '.join(text.split())
    cjk = host_transcript or bool(CJK.search(text))
    profiles = ((33, 2),) if host_transcript else CAPTION_PROFILES
    width = 986 if host_transcript else CAPTION_WIDTH
    for size, count in profiles:
        face = font(size, host_transcript, cjk)
        rows = _caption_rows(text, face, width)
        first = list(islice(rows, count + 1))
        if len(first) <= count:
            if len(first) > 1 and any(mark in text for mark in '。、！？'):
                natural = list(islice(_caption_rows(text, face, width, prefer_phrases=True), len(first)+1))
                if len(natural) == len(first):
                    first = natural
            if len(first) > 1 and len(first[-1]) < len(first[-2]) / 3:
                average_width = sum(face.getlength(row) for row in first) / len(first)
                balanced = list(_caption_rows(text, face, min(width, round(average_width * 1.06))))
                if len(balanced) == len(first):
                    first = balanced
            return (size, cjk), ('\n'.join(first),)
    all_rows = [*first, *rows]
    return (size, cjk), tuple('\n'.join(all_rows[i:i+count]) for i in range(0, len(all_rows), count))


def ellipsize(text, face, width):
    if face.getlength(text) <= width:
        return text
    low, high = 0, len(text)
    while low < high:
        mid = (low+high+1)//2
        if face.getlength(text[:mid]+'…') <= width:
            low = mid
        else:
            high = mid-1
    return text[:low].rstrip()+'…'


def _host(url):
    try:
        host = urlsplit(url or '').hostname or ''
    except ValueError:
        return ''
    return host[4:] if host.startswith('www.') else host


def _text(draw, x, y, text, size=18, color=CREAM, bold=False, *, width=None, anchor='lm', measure=False):
    face = typeface(text, size, bold)
    if width:
        text = ellipsize(text, face, width)
    draw.text((x, y), text, font=face, fill=color, anchor=anchor)
    if measure:
        return round(face.getlength(text))


def _rows(text, size, width, limit=2, bold=False):
    text = ' '.join(text.split())
    face = typeface(text, size, bold)
    rows = list(islice(_caption_rows(text, face, width), limit + 1))
    if len(rows) > limit:
        rows[limit-1] = ellipsize(rows[limit-1] + '…', face, width)
    return rows[:limit]


def _pill(draw, x, y, label, fill, color, size=17, *, bold=False, border=None, width=400, height=33, radius=18):
    face = typeface(label, size, bold)
    label = ellipsize(label, face, width - 30)
    w = round(face.getlength(label)) + 30
    draw.rounded_rectangle((x, y, x+w, y+height), radius, fill, border)
    draw.text((x+15, y+height//2), label, font=face, fill=color, anchor='lm')
    return w


def backdrop():
    # Smooth gradients at a reduced resolution keep startup allocations modest.
    y, x = np.ogrid[:720:180j, :1280:320j]
    t = (x + .325*y) / 1514
    rgb = np.stack([np.interp(t, [0, .34, .68, 1], channel)
                    for channel in ((16,20,24,26), (23,24,22,21), (38,36,25,19))], axis=-1)
    for cx, cy, radius, light in ((265, 285, 142, (33, 52, 80)), (975, 209, 197, (13, 7, 2))):
        rgb += np.exp(-((x-cx)**2 + (y-cy)**2) / (2*radius**2))[:, :, None] * light
    return Image.fromarray(rgb.astype('uint8')).resize(SIZE, Image.Resampling.BICUBIC)


def _host_active(stage):
    return (stage.host_turn or stage.host_speaking or stage.speaker == 'Host'
            or bool(stage.host_caption and not stage.speaker and stage.selected < 0 and not stage.thinking))


def _picked(stage):
    if 0 <= stage.selected < len(stage.chat) and not _host_active(stage):
        return stage.chat[stage.selected]
    return None


def _intro(stage):
    target = _picked(stage)
    return bool(target and INTRO.search(target.text))


def _step(topic):
    if topic.phase in ('standby', 'finished'):
        return None
    phase = topic.section or topic.phase
    if phase in ('view', 'reaction', 'discussion'):
        return 1
    if phase == 'question':
        return 2
    return 0


def _board_mode(stage):
    if stage.desk_card and not (_host_active(stage) or _intro(stage)):
        return 'desk:' + str(stage.desk_card.kind)
    if stage.display_topic and not (_host_active(stage) or _intro(stage)):
        return 'news'
    if _host_active(stage):
        return 'host'
    if _intro(stage):
        return 'intro'
    if stage.bookend:
        return 'bookend:' + str(stage.bookend)
    return 'chat'


def _scale_alpha(img, alpha):
    if alpha >= 0.999:
        return img
    if alpha <= 0.001:
        return Image.new('RGBA', img.size, (0, 0, 0, 0))
    r, g, b, a = img.split()
    a = a.point(lambda p: round(p * alpha))
    return Image.merge('RGBA', (r, g, b, a))


class Overlay:
    def __init__(self, directory=None, *, live=False, animated=False, hours=''):
        self.hours = hours
        self._minute = None
        self.live = live
        self.mouths = {}
        self.backgrounds = {}
        if directory:
            for face in FACES:
                path = directory / (face+'.png')
                if path.exists():
                    with Image.open(path) as image:
                        if image.size != SIZE or image.format != 'PNG':
                            raise ValueError('SCENE_REQUIRES_1920X1080_PNG')
                        self.backgrounds[face] = image.convert('RGB')
            if 'neutral' not in self.backgrounds:
                raise ValueError('SCENE_NEUTRAL_PNG_REQUIRED')
        else:
            self.backgrounds['neutral'] = backdrop()
        self._desk_key = self._caption_key = None
        self._last_topic_layer = self._last_show_note = None

    def clock_changed(self):
        return self._minute != int(time.time() // 60)

    def _header(self, draw, stage):
        ja = stage.language.startswith('ja')
        draw.rounded_rectangle((54, 36, 201, 75), 9, AMBER)
        _text(draw, 128, 55, "RAY'S DESK", 18, '#1A130C', True, anchor='mm')
        label = 'LIVE' if self.live else 'PREVIEW'
        if self.hours:
            label = self.hours + ' ' + label
        elif stage.header_subtitle:
            label = stage.header_subtitle + ' · ' + label
        draw.ellipse((219, 50, 230, 61), '#C39661')
        end = 244 + _text(draw, 244, 55, label, 19, '#DED8CE', width=740, measure=True)
        if _host_active(stage):
            draw.rounded_rectangle((end+26, 36, end+217, 75), 20, '#25363D', '#5A867F')
            for i, height in enumerate((5, 10, 5, 21, 13)):
                x = end+45+i*8
                draw.rounded_rectangle((x, 55-height//2, x+4, 55+height//2), 2, SAGE)
            _text(draw, end+94, 55, 'ホスト参加中' if ja else 'HOST HERE', 17, '#BBE9DC')
        clock = time.strftime('%H:%M JST', time.gmtime(self._minute * 60 + 9*3600))
        _text(draw, 1801, 55, clock, 17, MUTED, anchor='rm')
        draw.rounded_rectangle((1820, 38, 1866, 73), 6, outline='#454043')
        _text(draw, 1843, 55, 'JA' if ja else 'EN', 16, anchor='mm')

    def _topic_card(self, stage, kind, source, title, detail, starters, *, step=None, intro=False):
        ja = stage.language.startswith('ja')
        rows = _rows(title, 33, 986, 1 if intro else 2, True)
        if len(rows) == 2 and len(rows[1]) < 4:
            # Avoid leaving just a character or two on the next line.
            rows = _rows(title, 33, 920, 2, True)
        offset = 46 if len(rows) == 2 else 0
        h = 265 + offset + (61 if intro else 0)
        card = Image.new('RGBA', (COLUMN, h))
        d = ImageDraw.Draw(card)
        d.rounded_rectangle((0, 0, COLUMN-1, h-1), 24, '#1A1A20', '#584531')
        for i in range(256):
            color = (244 - round(102*i/255), 183 + round(19*i/255), 106 + round(124*i/255))
            x = 18 + i * 4
            d.line((x, 3, x+3, 3), color, width=4)
        left = 38 + _text(d, 38, 47, kind, 18, AMBER, True, measure=True)
        right = COLUMN - 38
        if step is not None:
            for i in reversed(range(3)):
                text = STEPS[0 if ja else 1][i]
                active = step == i
                right -= 30 + round(typeface(text, 17, active).getlength(text))
                _pill(d, right, 31, text, AMBER if active else '#29292F',
                      '#1B1309' if active else DIM, bold=active, height=32)
                right -= 9
        if source:
            _pill(d, left+16, 31, source, '#29292F', MUTED, border='#48484D', width=right-left-22)
        for i, row in enumerate(rows):
            _text(d, 38, 100+46*i, row, 33, CREAM, True)
        _text(d, 38, 151+offset, detail, 20, MUTED, width=989)
        x = 38 + _text(d, 38, 209+offset, 'コメント例' if ja else 'Try saying', 16, BLUE, measure=True) + 15
        for i, text in enumerate(starters[:3]):
            space = (COLUMN - 38 - x - 12*(2-i)) // (3-i)
            x += _pill(d, x, 187+offset, '“'+text+'”', '#252D36', '#E2F1FA', 18,
                       border='#4D7183', width=space, height=42, radius=22) + 12
        if intro:
            d.line((38, 252, 1027, 252), RULE, width=2)
            _text(d, 38, 281, 'RAYの好きなこと' if ja else 'Ray likes', 18, AMBER, True)
            likes = '星空観察・謎解き・身近な道具の設計' if ja else 'Stargazing, puzzles and designing everyday objects'
            _text(d, 1027, 281, likes, 18, MUTED, anchor='rm')
        return card

    def _show_card(self, view):
        if self._last_topic_layer and self._last_topic_layer[0] == view:
            return self._last_topic_layer[1]
        from ravora.desk_artwork import show_card
        card = show_card(view)
        self._last_topic_layer = view, card
        return card

    def _article(self, stage):
        topic = stage.display_topic
        ja = stage.language.startswith('ja')
        kind = '今、気になっていること' if ja else 'On my mind'
        if topic.phase == 'finished':
            kind = '直前の話題' if ja else 'LAST TOPIC'
        elif topic.phase == 'standby':
            kind = '最初の話題' if ja else 'FIRST TOPIC'
        source = DISCOVERY.get(topic.discovery, '')
        credit = ' · '.join(filter(None, (topic.publisher, topic.date)))
        via = _host(topic.source_url)
        if via and via not in (_host(topic.url), 'news.google.com'):
            credit = (('出典 ' if ja else 'Source ') + via + ' · ' + credit).rstrip(' ·')
        focus = topic.focus if topic.focus != topic.title else ''
        if stage.resume_topic:
            detail = '返答のあと、記事の続きを話します' if ja else 'Back to the topic after this reply'
            if topic.sentence:
                detail = (f'返答のあと、本文に戻ります（{topic.sentence}文目から）' if ja
                          else f'Back to the article after this reply (from line {topic.sentence})')
            source = ' · '.join(filter(None, (source, topic.publisher)))
        elif topic.phase == 'return':
            detail = '本文に戻ります' if ja else 'Returning to the article'
        else:
            position = f'{topic.sentence}文目' if ja and topic.sentence and _step(topic) == 0 else ''
            detail = '　'.join(filter(None, (credit, focus, position)))
            if not detail:
                detail = '記事について、一緒に考えてみよう。' if ja else 'What caught your eye in this story?'
        starters = ('そこが気になる', 'もう少し詳しく！', '初見です！') if ja else ('Interesting!', 'Tell me more', 'First time here!')
        return self._topic_card(stage, kind, source, topic.title, detail, starters,
                                step=None if _picked(stage) else _step(topic))

    def _what_if_card(self, stage):
        ja = stage.language.startswith('ja')
        if stage.bookend:
            closing = stage.bookend == 'closing'
            return self._topic_card(stage, '今夜の振り返り' if closing else '配信へようこそ',
                                    '日本語配信' if closing else '日本語 · English',
                                    stage.prompt_title, stage.prompt_body,
                                    ('またね', '面白かった話', '次に聞きたい話') if closing else
                                    ('こんばんは', '初見です', '今日の話題は？'))
        if _host_active(stage):
            quote = stage.host_caption or (stage.caption if stage.speaker == 'Host' else '')
            title = quote or ('ホストとレイの雑談' if ja else 'Ray and the host')
            return self._topic_card(
                stage, 'ホストと対話中' if ja else 'Talking with the host',
                ('開発者マイク' if ja else 'Host mic') if quote or stage.host_speaking else ('開発者' if ja else 'Host'),
                title, '二人の会話に、コメントからもいつでもどうぞ。' if ja else 'Join the conversation in chat.',
                ('その答え好きだな', '私はこう思う', 'もっと聞きたい') if ja else ('I like that', 'I think…', 'Tell me more'))
        if _intro(stage):
            times = (self.hours + (' 配信' if ja else ' JST')) if self.hours else ('配信へようこそ' if ja else 'Welcome')
            return self._topic_card(
                stage, 'はじめての方へ' if ja else 'New here?', times,
                'ニュースの話も、ちょっとした雑談も。気軽にひと言どうぞ' if ja else 'News, small talk and a place to say hello',
                '気になったニュースを眺めたり、ふと思いついた疑問を話す時間です。日英どちらのコメントも歓迎！' if ja
                else 'We read the news and follow our curiosity. Join in English or Japanese.',
                ('初見です！', 'RayってどんなAI？', '今日の話題は？') if ja else ('Hi Ray!', 'Who are you?', 'What’s on today?'),
                intro=True)
        title, detail = stage.listener_card or (stage.prompt_title, stage.prompt_body)
        return self._topic_card(
            stage, '今、気になっていること' if ja else 'On my mind',
            ('もしもノート' if ja else 'What if…') if stage.prompt_title and not stage.listener_card else '',
            title or stage.header_subtitle or ('レイとニュースと雑談' if ja else 'News and chat with Ray'),
            detail or ('気になること、ひと言から聞かせてね。' if ja else 'What’s on your mind?'),
            stage.prompt_starters or (('こんにちは！', '自己紹介して', '初見です！') if ja
                                      else ('Hi Ray!', 'Introduce yourself', 'First time here!')))

    def _chat(self, stage):
        ja = stage.language.startswith('ja')
        layer = Image.new('RGBA', (CHAT_WIDTH-50, 288))
        d = ImageDraw.Draw(layer)
        host = _host_active(stage)
        # Reserve one of the two rows for the reply, even when chat scrolls past it.
        target = _picked(stage)
        indices = list(range(max(0, len(stage.chat)-2), len(stage.chat)))
        if target and stage.selected not in indices:
            indices[0] = stage.selected
        focus = len(stage.chat)-1 if stage.chat_glance and not target else stage.selected
        rows = [(stage.chat[i].name, stage.chat[i].text, not host and i == focus) for i in indices]
        if host:
            quote = stage.host_caption or (stage.caption if stage.speaker == 'Host' else '')
            if not quote:
                quote = ('お話し中…' if ja else 'Speaking…') if stage.host_speaking else (
                    'レイへのコメント' if ja else 'A message for Ray')
            rows = [('ホスト（開発者）' if ja else 'Host', quote, True)] + rows[-1:]
        if not rows:
            invite = '気になったことがあれば、チャットでひと言どうぞ' if ja else 'If anything catches your eye, say a word in chat'
            for i, line in enumerate(_rows(invite, 21, 430)):
                _text(d, 20, 98+33*i, line, 21, MUTED)
            return layer
        cards = []
        for name, text, selected in rows:
            body = _rows(text, 20, 445) or ['']
            cards.append((name, body, selected, 72+30*len(body)))
        y = (layer.height-sum(c[3] for c in cards)-15*(len(cards)-1))//2
        for name, body, selected, height in cards:
            accent = SAGE if host else BLUE
            bg, border = ('#2A3435', '#628F88') if host else ('#252E37', '#577F92')
            d.rounded_rectangle((0, y, layer.width-1, y+height-1), 18, bg if selected else '#1F1F25',
                                border if selected else '#2E2E35')
            _text(d, 19, y+30, name, 19, accent if selected else '#76ACC4', True, width=320)
            if selected:
                status = ('発話中' if ja else 'Speaking') if host and (stage.host_speaking or stage.speaker=='Host') else (
                    ('返信中' if ja else 'Replying') if target and (stage.replying or stage.thinking) else ('注目中' if ja else 'Picked'))
                width = round(typeface(status, 15).getlength(status)) + 30
                _pill(d, layer.width-width-19, y+17, status, '#181F26', accent, 15, height=27)
            for i, line in enumerate(body):
                _text(d, 19, y+65+i*30, line, 20, CREAM if selected else MUTED)
            y += height+15
        return layer

    def _note(self, stage):
        ja = stage.language.startswith('ja')
        target = _picked(stage)
        if _host_active(stage):
            return (('いまの対話', '開発者と', 'ホストの問いかけ', '言葉を選んでいます…' if stage.thinking else '会話にはチャットからも参加できます。')
                    if ja else ('In conversation', 'Host', 'A question for Ray', 'Choosing my words…' if stage.thinking else 'Join in through chat.'))
        if _intro(stage):
            return (('はじめまして', '初見さん歓迎', target.name + ' さん', '来てくれてありがとう。気になる話題があったら教えてね。')
                    if ja else ('Welcome', 'New here', target.name, 'Thanks for stopping by. What would you like to talk about?'))
        if target:
            if stage.recalled:
                excerpt = re.split(r'(?<=[。！？])|(?<=[.!?])\s+', stage.caption, maxsplit=1)[0]
                return (('思い出したこと', '前に話したこと', target.name+' さん', excerpt)
                        if ja else ('What I remember', 'From our chat', target.name, excerpt))
            return (('気になったひと言', 'チャットから', target.name+' さん', target.text)
                    if ja else ('From chat', 'Viewer', target.name, target.text))
        topic = stage.display_topic
        if topic:
            step = _step(topic)
            if ja:
                note = topic.desk_note
                key = re.sub(r'[\W_]+', '', note)
                if step is None or not key or any(key in re.sub(r'[\W_]+', '', text)
                                                  for text in (stage.caption, stage.previous)):
                    return None
                return (('注目ポイント', 'レイの視点', 'レイの疑問')[step],
                        ('記事から', '感想', 'みんなへ')[step], '', note)
            title = topic.focus if topic.focus and topic.focus != topic.title else ''
            title = title or topic.publisher or DISCOVERY.get(topic.discovery) or 'In the news'
            tag = f'Line {topic.sentence}' if topic.sentence and step == 0 else 'In the news'
            label = 'Ray’s question' if step == 2 else 'In focus'
            return label, tag, title, stage.caption or stage.previous or topic.title
        if stage.desk_card:
            return stage.desk_card
        if stage.what_if_entries:
            author, idea = stage.what_if_entries[-1]
            return ('みんなのアイデア', 'もしもノート', author, idea) if ja else ('Ideas', 'What if…', author, idea)
        title, body = stage.listener_card or (stage.prompt_title, stage.prompt_body)
        return (('レイのノート', '雑談', title or '今日の話題', body or '最近、何か気になったことはある？')
                if ja else ('Ray’s notes', 'Chat', title or 'Today’s topic', body or 'Anything on your mind lately?'))

    def _mood(self, d, stage, y, *, solo=False):
        from ravora.ray_v2 import pose
        ja = stage.language.startswith('ja')
        accent = SAGE if _host_active(stage) else AMBER
        values = stage.mood
        if stage.emotion:
            preset = stage.emotion.feeling
            values = stage.emotion.values
        else:
            scores = dict(zip(('joy', 'surprise', 'concern'), values))
            preset = pose(stage.expression, stage.motion, scores, bool(_picked(stage)))['preset']
        labels = ('嬉しい', '驚き', '気遣い') if ja else ('Warm', 'Spark', 'Care')
        cx, cy = DESK_X+94, y+100
        def triangle(radii):
            a, b, c = radii
            return [(cx, cy-a), (cx+.866*b, cy+.5*b), (cx-.866*c, cy+.5*c)]
        for r in (46, 23):
            d.polygon(triangle((r, r, r)), outline='#534333' if r==46 else RULE)
        for point in triangle((46, 46, 46)):
            d.line(((cx, cy), point), RULE)
        if values:
            d.polygon(triangle([11+35*v for v in values]), fill='#584736', outline=accent, width=3)
        d.ellipse((cx-3, cy-3, cx+3, cy+3), CREAM)
        for text, (dx, dy) in zip(labels, ((0,-61), (49,35), (-49,35))):
            _text(d, cx+dx, cy+dy, text, 13, MUTED, anchor='mm')
        moods = {
            'smile': ('嬉しい！', 'Happy'), 'shy': ('ちょっと照れる', 'Shy'),
            'tease': ('いたずら心', 'Playful'), 'surprise': ('びっくり', 'Surprised'),
            'troubled': ('気遣い', 'Caring'), 'soft_smile': ('ほっこり', 'Warm'),
            'allure': ('興味しんしん', 'Curious'), 'curious': ('もっと知りたい', 'Curious'),
            'serious': ('真剣', 'Serious'), 'empathy': ('寄り添いたい', 'Empathetic'),
            'thinking': ('じっくり考え中', 'Reflecting'), 'reading': ('話題に注目', 'Focused'),
            'attentive': ('じっくり聞く', 'Listening'), 'neutral': ('穏やか', 'Calm')}
        mood = moods.get(preset, moods['neutral'])
        if preset == 'attentive' and stage.speaker == 'Ray':
            mood = ('落ち着いてる', 'Calm')
        if stage.thinking and not values:
            mood = ('考え中…', 'Thinking…')
        x = DESK_X + 182
        d.ellipse((x, y+53, x+8, y+61), accent)
        _text(d, x+19, y+57, '今の気分' if ja else 'My mood', 17, AMBER, True)
        _text(d, x, y+91, mood[0 if ja else 1], 23, CREAM, True, width=302)
        hint = ('言葉を選んでいます…', 'Choosing my words…') if stage.thinking else (
            '会話に合わせてリアルタイム変化', 'Changes as we talk')
        if not values and not stage.thinking:
            hint = ('言葉に合わせた表情', 'Following the conversation')
        _text(d, x, y+126, hint[0 if ja else 1], 16, DIM)
        if not solo:
            d.line((DESK_X+25, y+178, DESK_X+484, y+178), RULE)

    def _draw_note(self, base, stage, y):
        active = bool(stage.recalled and _picked(stage) and not _intro(stage))
        x, y = DESK_X+25, y+198
        note = self._note(stage)
        if not note:
            return
        if note is stage.desk_card:
            # 字幕のページ送りでは、同じ背景に半透明の縁を重ねない。
            if self._caption_key is not None:
                return
            if not self._last_show_note or self._last_show_note[0] != note:
                from ravora.desk_artwork import listener_note
                self._last_show_note = note, listener_note(note)
            layer = self._last_show_note[1]
            base.paste(layer, (x, y), layer)
            return
        d = ImageDraw.Draw(base)
        d.rectangle((x, y, x+459, y+165), PANEL)
        d.rounded_rectangle((x, y, x+459, y+165), 18, '#352D26' if active else '#212127',
                            '#87623A' if active else RULE)
        label, tag, title, body = note
        _text(d, x+19, y+32, label, 17, AMBER, True, width=230)
        w = round(typeface(tag, 15).getlength(tag)) + 30
        _pill(d, x+439-w, y+19, tag, AMBER if active else '#473B30', '#241508' if active else '#F5C78D', 15, height=28)
        if not title:
            for i, line in enumerate(_rows(body, 23, 420, 2, True)):
                _text(d, x+19, y+84+36*i, line, 23, CREAM, True, width=420)
            return
        _text(d, x+19, y+68, title, 20, CREAM, True, width=420)
        for i, line in enumerate(_rows(body, 18, 420)):
            _text(d, x+19, y+104+27*i, line, 18, MUTED)

    def _desk(self, stage):
        base = self.backgrounds.get(stage.expression, self.backgrounds['neutral']).copy()
        d = ImageDraw.Draw(base)
        self._header(d, stage)
        news = stage.display_topic and not (_host_active(stage) or _intro(stage))
        if stage.desk_card and not (_host_active(stage) or _intro(stage)):
            card = self._show_card(stage.desk_card)
        else:
            card = self._article(stage) if news else self._what_if_card(stage)
        base.paste(card, (DESK_X, COLUMN_TOP), card)
        y = COLUMN_TOP + card.height + 21
        active = stage.recalled and _picked(stage) and not _intro(stage)
        d.rounded_rectangle((DESK_X, y, DESK_X+509, y+CARD_HEIGHT), 24, PANEL, '#905F32' if active else RULE)
        solo = self._note(stage) is None
        self._mood(d, stage, y + (CARD_HEIGHT // 2 - 95 if solo else 0), solo=solo)
        ja = stage.language.startswith('ja')
        x = DESK_X+531
        d.rounded_rectangle((x, y, x+CHAT_WIDTH-1, y+CARD_HEIGHT), 24, PANEL, '#344654')
        _text(d, x+25, y+36, 'いま届いた声' if ja else 'Just heard', 18, BLUE, True)
        _text(d, x+CHAT_WIDTH-25, y+36, 'チャット' if ja else 'Chat', 16, DIM, anchor='rm')
        chat = self._chat(stage)
        base.paste(chat, (x+25, y+75), chat)
        return base, y

    @staticmethod
    def _reply(stage):
        ja = stage.language.startswith('ja')
        if _host_active(stage):
            return ('ホスト（開発者）' if ja else 'Host'), SAGE
        if target := _picked(stage):
            return target.name, BLUE
        if stage.desk_card:
            return ('AIジャッジ' if stage.desk_card.kind == 'judge' else '勝手にTier表'), AMBER
        if not stage.speaker and not stage.thinking and stage.previous and not stage.replying:
            return ('ひとこと' if ja else 'Chat'), AMBER
        if stage.display_topic:
            step = _step(stage.display_topic)
            if step is not None:
                return (('記事を読む', '記事の感想', 'レイの疑問') if ja else STEPS[1])[step], AMBER
        return ('雑談' if ja else 'Chat'), AMBER

    def _subtitles(self, stage):
        ja = stage.language.startswith('ja')
        thinking = stage.thinking and not stage.caption
        label, accent = self._reply(stage)
        suppress_previous = stage.host_speaking or (_host_active(stage) and not stage.replying)
        text = stage.caption or ('' if suppress_previous else stage.previous)
        if thinking:
            text = ('ホストの問いかけを受け止めて、言葉を選んでいます…' if accent == SAGE else '言葉を選んでいます…') if ja else 'Choosing my words…'
        if not text:
            return None
        size, cjk = stage.caption_font
        size = min(size, 32)
        body = text.splitlines()
        height = 90 + len(body)*(45 if size == 32 else 36)
        panel = Image.new('RGBA', (1824, height))
        d = ImageDraw.Draw(panel)
        d.rounded_rectangle((0, 0, 1823, height-1), 24, (15,16,22,245), '#5A4432', 2)
        fills = {SAGE: ('#273738','#689A91','#BBE9DC'), BLUE: ('#24333E','#5B8DA5','#B6E2F7'),
                 AMBER: ('#342B23','#996C39','#F7D099')}
        bg, edge, ink = fills[accent]
        arrow = accent != AMBER and stage.speaker != 'Host'
        if arrow:
            # Noto Sans CJK lacks the hooked reply arrow.
            width = min(540, round(typeface(label, 19, True).getlength(label)) + 52)
            d.rounded_rectangle((38, 23, 38+width, 57), 9, bg, edge)
            d.line(((65, 34), (65, 41), (51, 41), (56, 36)), ink, 3)
            d.line(((51, 41), (56, 46)), ink, 3)
            _text(d, 76, 40, label, 19, ink, True, width=width-51)
        else:
            width = _pill(d, 38, 23, label, bg, ink, 18, bold=True, border=edge, height=34, radius=9)
        if stage.speaker != 'Host':
            who = ('RAY · 考え中…' if ja else 'RAY · Thinking…') if thinking else 'RAY'
            _text(d, 54+width, 40, who, 17, DIM)
        face = font(size, False, cjk or bool(CJK.search(text)))
        for i, line in enumerate(body):
            baseline = 98 + i*(45 if size == 32 else 36)
            d.text((38, baseline), line, font=face, fill='#C1D2CB' if thinking else CREAM, anchor='ls')
        return panel

    @staticmethod
    def _voice(d, stage, tick, y):
        if stage.thinking:
            for i in range(3):
                wave = max(0., math.cos((tick-i*6) * 2*math.pi/41))
                x, top = 1784+i*18, y-round(wave*4)
                d.ellipse((x, top-4, x+8, top+4), tuple(round(c*(.38+.62*wave)) for c in (159,214,201)))
        elif stage.speaker == 'Ray':
            for i, peak in enumerate((8, 17, 11, 23, 15, 21, 10, 18, 9)):
                h = 3 + round(peak*stage.voice*(.72+.28*math.sin(tick*.4-i)))
                x = 1767+i*8
                d.rounded_rectangle((x, y-h//2, x+4, y+h//2), 2, AMBER)

    def compose(self, stage, portrait=None, *, tick=0):
        # Audio samples, mouth shapes and word timing must never invalidate the desk.
        self._minute = int(time.time() // 60)
        topic = stage.display_topic
        # The audio cursor advances within the same published headline.
        headline = (topic.title, topic.discovery, topic.publisher, topic.date, topic.phase, topic.section,
                    topic.sentence, topic.focus, topic.desk_note, topic.url, topic.source_url, bool(stage.resume_topic)) if topic else None
        host = stage.speaker == 'Host'
        solo = self._note(stage) is None
        key = (self._minute, solo, stage.bookend, stage.language, stage.header_subtitle, stage.prompt_title, stage.prompt_body,
               stage.prompt_starters, stage.what_if_entries, stage.listener_card, headline, stage.desk_card,
               stage.chat, stage.chat_glance, stage.selected, stage.replying, stage.thinking, stage.expression, stage.motion, stage.mood, stage.emotion,
               _host_active(stage), stage.host_speaking, stage.host_caption, stage.recalled, stage.speaker,
               stage.caption if host else '')
        if key != self._desk_key:
            self._base, self._row_y = self._desk(stage)
            self._desk_key = key
            self._caption_key = None
        caption_key = stage.speaker, stage.caption, stage.previous, stage.caption_font
        if caption_key != self._caption_key:
            self._draw_note(self._base, stage, self._row_y)
            self._panel = self._subtitles(stage)
            self._caption_key = caption_key
        image = self._base.copy()
        if portrait is not None:
            # The browser has already painted the background behind the rig.
            visible = portrait.crop((-AVATAR_X, 0, DESK_X-AVATAR_X, SIZE[1]-AVATAR_Y))
            image.paste(visible, (0, AVATAR_Y))
        mouth = self.mouths.get((stage.expression, stage.mouth))
        if mouth:
            pos, patch = mouth
            image.paste(patch, pos, patch)
        if self._panel is not None:
            top = 1050-self._panel.height
            image.paste(self._panel, (48, top), self._panel)
            self._voice(ImageDraw.Draw(image), stage, tick, top+40)
        return image
