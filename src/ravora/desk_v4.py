"""v4 の壁のメモ、企画の黒板、机のおたよりと字幕。カメラは人物だけに追従する。"""
from functools import lru_cache

from PIL import Image, ImageDraw, ImageFilter

from ravora.live_overlay import NO_LINE_END, NO_LINE_START, SIZE, _host_active, _intro, _picked, _scale_alpha, ellipsize
from ravora.room_overlay import (
    BANDS, CHALKY, HAND, INK, PALE, RED, SERIF, WALL, RoomOverlay, _clean, _fit, _place, _turned, _wall, _wrap,
)


@lru_cache(maxsize=3)
def _backing(kind):
    """壁に掛けた紙と黒板の位置は固定。文字・判子は別に描いて重ねる。"""
    backing = _wall()
    if kind == 'note':
        # 元の紙の縁とテープは残し、印刷済みの付箋だけを覆う。
        paper = Image.new('RGBA', (404, 340), '#f4dfc5')
        _place(backing, _turned(paper, 1.1), 1596, 397)
        return backing
    chalk = kind == 'tier'
    box = (7, 6, 748, 554) if chalk else (50, 46, 758, 530)
    d = ImageDraw.Draw(backing)
    d.rounded_rectangle(box, 9, fill=(24, 9, 7, 145))
    backing = backing.filter(ImageFilter.GaussianBlur(6))
    d = ImageDraw.Draw(backing)
    if chalk:
        d.rounded_rectangle(box, 9, fill='#633e2e', outline='#3d241f', width=3)
        d.rounded_rectangle((13, 12, 742, 548), 5, fill='#ad7953', outline='#ce9c76', width=2)
        d.rectangle((22, 21, 733, 539), fill='#253b38', outline='#4d3228', width=4)
    else:
        d.rounded_rectangle(box, 5, fill='#f5e2c9', outline='#c99a76', width=3)
        d.rectangle((66, 61, 742, 515), outline='#dbb593', width=1)
        for x in (130, 676):
            d.ellipse((x - 7, 54, x + 7, 68), fill='#944f3c', outline='#572c23')
    return backing


class DeskOverlay(RoomOverlay):
    def _note_tile(self, content):
        # 句読点が行頭に押し出された場合は、一段小さくして文の切れ目を優先する。
        w = 376
        tile = Image.new('RGBA', (w, 336))
        d = ImageDraw.Draw(tile)
        hand, serif = self.face(HAND), self.face(SERIF)
        hand(23).draw(d, 0, 26, ellipsize(content.label, hand(23), w), RED)
        d.line((0, 38, w, 38), fill='#c49e81', width=1)
        for y, row in self._title_rows(_clean(content.title)):
            size, text = row
            serif(size).draw(d, 0, y, text, INK)
        if content.sentence and content.small:
            _, lines = _fit(_clean(content.small[0]), hand, ((19, 3),), w)
        else:
            lines = [ellipsize(line, hand(18), w) for line in content.small[:3]]
        for index, line in enumerate(lines):
            hand(19 if content.sentence else 18).draw(d, 0, 321 - 27 * (len(lines) - index - 1), line, PALE)
        return tile

    def _title_rows(self, title):
        face = self.face(SERIF)
        for size, count in ((34, 4), (31, 4), (28, 5), (25, 5), (22, 6)):
            rows = _wrap(title, face(size), 376, count)
            if rows and all(line and line[0] not in NO_LINE_START and line[-1] not in NO_LINE_END for line in rows):
                break
        else:
            size, rows = _fit(title or '…', face, ((22, 6),), 376)
        for i, text in enumerate(rows):
            yield 49 + size + i * round(size * 1.30), (size, text)

    def _note_ink(self, stage, letter):
        news = stage.display_topic and not _host_active(stage)
        if not (news or stage.bookend or _host_active(stage) or _intro(stage) or stage.listener_card
                or stage.prompt_title or stage.prompt_body or stage.header_subtitle):
            return ('idle',), None if self._ink_key == ('idle',) else _wall()
        content = self._article(stage) if news else self._what_if_card(stage)
        key = 'note', content.label, content.title, content.small
        if key == self._ink_key:
            return key, None
        layer = _backing('note').copy()
        _place(layer, _turned(self._note_tile(content), 1.1), 1596, 397)
        return key, layer

    def _tier_board(self, card, decided):
        marks, hot = super()._tier_board(card, decided)
        return Image.alpha_composite(_backing('tier'), marks), hot

    def _judge_paper(self, card):
        marks = super()._judge_paper(card)
        layer = _backing('judge').copy()
        layer.alpha_composite(marks, (42, 0))
        return layer

    def _subtitles(self, stage, close=False):
        drawn = super()._subtitles(stage)
        if drawn is None:
            return None
        panel, _ = drawn
        # 左はカップの取っ手、右は RAY のプレート。長い二行だけ等倍から縮小する。
        if panel.width > 1056:
            h = round(panel.height * 1056 / panel.width)
            small = panel.resize((1056, h), Image.Resampling.LANCZOS)
            panel = Image.new('RGBA', (1056, panel.height))
            panel.paste(small, (0, (panel.height - h)//2))
        return panel, 981 - panel.width//2

    def _write(self, stage, stamp, room=None):
        # v4 の壁・机は移動しない。v3 のカメラ待ちや、画面左下の旧バッジも不要。
        shot = self.direct(stage)
        card = stage.desk_card if shot['board'] != 'note' else None
        if shot['board'] == 'note':
            key, ink = self._note_ink(stage, shot['letter'])
        elif shot['board'] == 'judge':
            key, ink = self._judge_ink(card, stamp)
        else:
            key, ink = self._tier_ink(card, stamp)
        if ink is not None:
            self._ink, self._ink_key = ink, key
            self._layer.paste(ink, WALL[:2])
            self._band_keys[0] = key

        if _picked(stage):
            super()._letter_ink(stage)
        chat = (self._letter is not None and self._chat_visible_key and self._chat_visible_key[0] == 'chat'
                and not _host_active(stage) and self._chat_phase != 'hidden')
        if not chat:
            self._letter = self._letter_key = None
        slip = self._desk_slip(card, chat)
        key = (self._letter_key, self._chat_alpha, self._chat_offset_y) if chat else (slip,)
        if self._band_keys[1] != key:
            top, bottom = BANDS[1]
            band = Image.new('RGBA', (SIZE[0], bottom - top))
            if chat:
                paper = Image.new('RGBA', (438, 172))
                draw = ImageDraw.Draw(paper)
                draw.rounded_rectangle((4, 4, 433, 167), 6, fill='#f8e6ce', outline='#c6966f', width=3)
                draw.line((24, 38, 414, 38), fill='#c99a83')
                paper.alpha_composite(self._letter, (22, 11))
                band.alpha_composite(_scale_alpha(paper, self._chat_alpha), (1080, 2 + self._chat_offset_y))
            elif slip:
                size = next((s for s in (28, 25, 22) if self.face(CHALKY)(s).getlength(slip) <= 376), 20)
                band.alpha_composite(_turned(self._tag(slip, size), -1.4), (1080, 35))
            self._layer.paste(band, (0, top))
            self._band_keys[1] = key

        key = (stage.speaker, stage.caption, stage.previous, stage.thinking, stage.host_speaking,
               stage.replying, _host_active(stage), stage.language)
        if self._band_keys[2] != key:
            self._panel = self._subtitles(stage)
            top, bottom = BANDS[2]
            band = Image.new('RGBA', (SIZE[0], bottom - top))
            if self._panel is not None:
                panel, left = self._panel
                band.alpha_composite(panel, (left, 0))
            self._layer.paste(band, (0, top))
            self._band_keys[2] = key

    def _still(self):
        if self._plates is None:
            path = self.directory/'assets/bg'
            with Image.open(path/'room_04_desk_v4.png') as bg, Image.open(path/'desk_fg.png') as fg:
                self._plates = Image.alpha_composite(bg.convert('RGBA'), fg.convert('RGBA')).convert('RGB')
        return self._plates
