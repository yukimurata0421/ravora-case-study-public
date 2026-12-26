"""夜の部屋に置かれた紙・黒板・カードへ、番組の言葉を書く。

背景、Ray、机、カメラはブラウザーが1枚の絵として描く（avatar/v3/src/program.ts）。
ここは文字の透明レイヤーを作り、映像に付いた紙の位置と表示割合に合わせる。
"""
from functools import lru_cache, partial
from weakref import proxy
from itertools import islice
import math
import re
import time
from types import SimpleNamespace

import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

from ravora.desk_artwork import _ease_out_cubic, _stamp_transform
from ravora.overlay_theme import DEFAULT_THEME, NOTO_SANS_BOLD
from ravora.live_overlay import (
    NO_LINE_END, NO_LINE_START, _picked, _intro, SIZE, Overlay, _board_mode, _caption_rows, _host_active, _scale_alpha, ellipsize,
)

INK, RED, PALE = '#3b2b2c', '#8c4038', '#75605c'
CHALK = '#ece6da'
RANK_CHALK = {'S': '#f0cf83', 'A': '#eba696', 'B': '#a5d3bb', 'C': '#a9c1e4', 'F': '#c9b4d4'}
VERDICT_INK = {'有罪': '#b0322f', '無罪': '#2d7a68', 'ギリセーフ': '#a8691c', '却下': '#5c6373'}
HAND, SERIF, CHALKY, ROUND = 'KleeOne-SemiBold', 'ShipporiMincho-Bold', 'YuseiMagic-Regular', 'ZenMaruGothic-Bold'

# 壁の寄り引きと、位置情報がない静止画用。番組映像のおたよりと黒板の切り替えは
# 描画要求からの経過時間ではなく、実際に届いた絵に同期する。
MOVE_DELAY, SWAP_DELAY, FADE = 23, 12, 7
CAPTION_SIZES = (44, 40, 36, 33, 31, 29)
CAPTION_LEFT, CAPTION_RIGHT = 430, 1730  # カップとランプの間
CLOSE_LEFT = 476  # 寄りではカップの取っ手が x=450 まで来る。縁取りと影の余白も残す。
CAPTION_H = 202
WALL = (1090, 100, 1900, 660)  # 紙と黒板が入る範囲
# 透明レイヤーを3段に分け、変わった段だけを描き直して送る。
BANDS = ((0, 700), (700, SIZE[1] - CAPTION_H), (SIZE[1] - CAPTION_H, SIZE[1]))


@lru_cache(maxsize=8)
def _probe(path):
    face = ImageFont.truetype(path, 12)
    return face, _shape(face, '\U0010fffe')


def _shape(face, char):
    mask = face.getmask(char)
    return mask.size, bytes(mask)


@lru_cache(maxsize=8000)
def _covers(path, char):
    face, missing = _probe(path)
    return _shape(face, char) != missing


class Face:
    """手書き書体にない字だけを Noto で補う。絵文字など双方にない字は省く。"""

    def __init__(self, path, size):
        self.path, self.size = path, size
        self.main = ImageFont.truetype(path, size)
        self.spare = ImageFont.truetype(NOTO_SANS_BOLD, round(size * .94))
        # A bound method here keeps every face and its mapped fonts alive until a cyclic GC.
        measure = partial(Face._length, proxy(self))
        self._width = lru_cache(maxsize=512)(measure)
        self._advance = lru_cache(maxsize=4000)(measure)

    def getlength(self, text):
        return self._width(text)

    def advance(self, text):
        return self._advance(text)

    def _pick(self, char):
        if char.isspace():
            return self.main
        if ord(char) >= 0x10000 or char in '\u200d\ufe0e\ufe0f':
            return None
        if _covers(self.path, char):
            return self.main
        return self.spare if _covers(NOTO_SANS_BOLD, char) else None

    def runs(self, text):
        runs = []
        for char in text:
            face = self._pick(char)
            if face is None:
                continue
            if runs and runs[-1][0] is face:
                runs[-1][1] += char
            else:
                runs.append([face, char])
        return runs

    def _length(self, text):
        return sum(face.getlength(run) for face, run in self.runs(text))

    def draw(self, draw, x, baseline, text, fill, **kwargs):
        for face, run in self.runs(text):
            draw.text((x, baseline), run, font=face, fill=fill, anchor='ls', **kwargs)
            x += face.getlength(run)
        return x


def _clean(text):
    return ' '.join(str(text or '').split())


def _kind(char):
    if '\u3040' <= char <= '\u309f':
        return 'hira'
    if '\u30a0' <= char <= '\u30ff':
        return 'kata'
    if '\u3400' <= char <= '\u9fff' or char == '々':
        return 'kanji'
    return 'word' if char.isalnum() or char in "'’_-" else 'mark'


def _break_cost(text, at):
    """この位置で行を変える不自然さ。語の途中は避け、句読点の後を選ぶ。"""
    before, after = text[at - 1], text[at]
    if after in NO_LINE_START or before in NO_LINE_END:
        return 400
    if before in '。！？!?':
        return 0
    if before in '、，,;；:：' or before.isspace() or after.isspace():
        return 2
    if before in '」』）)・' or after in '「『（(':
        return 4
    old, new = _kind(before), _kind(after)
    if old == new == 'word':
        return None  # 英単語と数値は切らず、文字を小さくする。
    if before.isdigit():
        return 45
    if old == new:
        return {'kata': 60, 'kanji': 22, 'hira': 16}.get(new, 10)
    if new == 'hira':
        return 34  # 送り仮名や助詞を行頭へ送らない。
    return 5 if old == 'hira' else 14


def _wrap(text, face, width, limit):
    """limit 行以内で、切れ目と行の長さがいちばん整う分け方。収まらなければ None。"""
    if face.getlength(text) <= width:
        return [text]
    if limit < 2:
        return None
    if len(text) > 220:
        rows = list(islice(_caption_rows(text, face, round(width)), limit + 1))
        return rows if len(rows) <= limit else None
    steps = [0.]
    for char in text:
        steps.append(steps[-1] + face.advance(char))
    best = {(0, 0): (0., None)}
    for line in range(1, limit + 1):
        for end in range(1, len(text) + 1):
            for start in range(end - 1, -1, -1):
                w = steps[end] - steps[start]
                if w > width:
                    break
                if (line - 1, start) not in best:
                    continue
                slack = (width - w) / face.size
                last = end == len(text)
                seam = 0 if last else _break_cost(text, end)
                if seam is None:
                    continue
                cost = best[line - 1, start][0] + slack * slack * (.10 if last else .16) + seam
                if last and end - start < 4:
                    cost += 40
                if (line, end) not in best or cost < best[line, end][0]:
                    best[line, end] = cost, start
    for line in range(2, limit + 1):
        if (line, len(text)) in best:
            rows, end = [], len(text)
            while line:
                start = best[line, end][1]
                rows.append(text[start:end].strip())
                line, end = line - 1, start
            return rows[::-1]
    return None


def _fit(text, face, sizes, width):
    """(大きさ, 行数) を順に試し、最後は省略記号で収める。"""
    for size, limit in sizes:
        rows = _wrap(text, face(size), width, limit)
        if rows is not None:
            return size, rows
    size, limit = sizes[-1]
    rows = list(islice(_caption_rows(text[:400], face(size), round(width)), limit))
    rows[-1] = ellipsize(rows[-1].rstrip('。、') + '…' + ' ' * 80, face(size), round(width))
    return size, rows


@lru_cache(maxsize=4)
def _grain(kind):
    """黒板のかすれと、判子のにじみ。毎回同じ模様にして、ちらつかせない。"""
    rng = np.random.default_rng(11 if kind == 'chalk' else 8)
    if kind == 'chalk':
        noise = rng.random((600, 760)).astype(np.float32)
        noise = np.asarray(Image.fromarray(np.uint8(noise * 255)).filter(ImageFilter.GaussianBlur(.7)), np.float32) / 255
        mask = np.clip((noise - .24) * 5, .62, 1)
    else:
        small = Image.fromarray(np.uint8(rng.random((56, 80)) * 255)).resize((480, 336), Image.Resampling.BICUBIC)
        fine = Image.fromarray(np.uint8(rng.random((336, 480)) * 255)).filter(ImageFilter.GaussianBlur(1))
        noise = np.asarray(small, np.float32) / 255 * .62 + np.asarray(fine, np.float32) / 255 * .38
        mask = np.clip((noise - .22) * 8, .12, 1)
    return Image.fromarray(np.uint8(mask * 255), 'L')


def _textured(tile, kind):
    grain = _grain(kind).crop((0, 0, *tile.size))
    tile.putalpha(ImageChops.multiply(tile.getchannel('A'), grain))
    return tile


def _turned(tile, degrees, scale=1.):
    if scale != 1:
        tile = tile.resize((max(1, round(tile.width * scale)), max(1, round(tile.height * scale))), Image.Resampling.LANCZOS)
    return tile.rotate(-degrees, resample=Image.Resampling.BICUBIC, expand=True) if degrees else tile


def _wall():
    return Image.new('RGBA', (WALL[2] - WALL[0], WALL[3] - WALL[1]))


def _place(layer, tile, cx, cy, origin=WALL):
    """画面の中心座標で重ねる。範囲外へはみ出した部分は切る。"""
    x, y = round(cx - tile.width / 2) - origin[0], round(cy - tile.height / 2) - origin[1]
    left, top = max(0, -x), max(0, -y)
    right, bottom = min(tile.width, layer.width - x), min(tile.height, layer.height - y)
    if right > left and bottom > top:
        layer.alpha_composite(tile.crop((left, top, right, bottom)), (x + left, y + top))


class RoomOverlay(Overlay):
    """記事・相談・コメントの選び方は Overlay のまま、書き込む先だけを部屋に変える。"""
    room = True
    bands = BANDS

    def __init__(self, directory, *, live=False, hours='', theme=None):
        super().__init__(live=live, animated=True, hours=hours)
        self.theme = theme = theme or DEFAULT_THEME
        # Deterministic 30fps animation states (settled on very first compose call).
        self._initialized = False
        self._chat_visible_key = None
        self._chat_cached_img = None
        self._chat_phase = 'hidden'  # 'hidden' | 'in' | 'shown' | 'linger' | 'out'
        self._chat_age = 0
        self._chat_alpha = 0.0
        self._chat_offset_y = 0

        self._stamp_key = None
        self._stamp_result = ''
        self._stamp_age = theme.stamp_frames

        self._board_mode_prev = None
        self._board_prev_img = None
        self._board_last_img = None
        self._board_trans_age = theme.board_transition_frames

        self.directory = directory
        self._faces = {}
        # 本番中に書体ファイルを開かない。
        for name, sizes in ((ROUND, (*CAPTION_SIZES, 20)), (HAND, (18, 19, 20, 21, 23, 24, 27, 29, 31)),
                            (SERIF, (22, 25, 28, 31, 34, 40, 48, 60, 80)), (CHALKY, (13, 15, 17, 20, 22, 25, 28, 32, 54))):
            for size in sizes:
                self.face(name)(size)
        self._plates = None
        self._layer = Image.new('RGBA', SIZE)
        self._shot = None
        self._ink = self._ink_key = None
        self._departing = None
        self._ink_age = self._letter_age = self._desk_age = 1000
        self._delay = SWAP_DELAY
        self._tier_base = self._judge_base = None
        self._band_keys = [None] * len(BANDS)
        self._letter = self._letter_key = None
        self._desk_note = None

    @property
    def _moving(self):
        t = self.theme
        return (
            self._chat_phase in ('in', 'linger', 'out')
            or self._stamp_age < t.stamp_frames
            or self._board_trans_age < t.board_transition_frames
        )

    def _update_motion(self, stage):
        t = self.theme
        active_chat = bool(_picked(stage) or _host_active(stage))
        chat_identity = (
            ('host', stage.host_caption) if _host_active(stage) else (
                ('chat', stage.selected, stage.chat[stage.selected].name, stage.chat[stage.selected].text)
                if _picked(stage)
                else None
            )
        )
        card = stage.desk_card if (stage.desk_card and not (_host_active(stage) or _intro(stage))) else None
        stamp_identity = (card.kind, card.title, card.item) if card else None
        stamp_result = card.result if card else ''
        mode = _board_mode(stage)

        if not self._initialized:
            self._initialized = True
            self._chat_visible_key = chat_identity
            self._chat_phase = 'shown' if active_chat else 'hidden'
            self._chat_age = 0
            self._chat_alpha = 1.0 if active_chat else 0.0
            self._chat_offset_y = 0

            self._stamp_key = stamp_identity
            self._stamp_result = stamp_result
            self._stamp_age = t.stamp_frames

            self._board_mode_prev = mode
            self._board_trans_age = t.board_transition_frames
            return 1.0, 1.0

        # 1. Floating comment fade-in -> linger -> fade-out
        if active_chat:
            if self._chat_phase in ('hidden', 'out'):
                self._chat_phase = 'in'
                self._chat_age = 0
            elif self._chat_phase == 'linger':
                self._chat_phase = 'shown'
                self._chat_age = 0
            elif self._chat_phase == 'in':
                self._chat_age += 1
                if self._chat_age >= t.comment_fade_in_frames:
                    self._chat_phase = 'shown'
                    self._chat_age = 0
            self._chat_visible_key = chat_identity
        else:
            if self._chat_phase in ('in', 'shown'):
                self._chat_phase = 'linger'
                self._chat_age = 0
            elif self._chat_phase == 'linger':
                self._chat_age += 1
                if self._chat_age >= t.comment_linger_frames:
                    self._chat_phase = 'out'
                    self._chat_age = 0
            elif self._chat_phase == 'out':
                self._chat_age += 1
                if self._chat_age >= t.comment_fade_out_frames:
                    self._chat_phase = 'hidden'
                    self._chat_age = 0
                    self._chat_cached_img = None

        if self._chat_phase == 'hidden':
            self._chat_alpha = 0.0
            self._chat_offset_y = 0
        elif self._chat_phase == 'in':
            u = _ease_out_cubic(self._chat_age / max(1, t.comment_fade_in_frames))
            self._chat_alpha = u
            self._chat_offset_y = round(t.comment_slide_in_px * (1.0 - u))
        elif self._chat_phase in ('shown', 'linger'):
            self._chat_alpha = 1.0
            self._chat_offset_y = 0
        elif self._chat_phase == 'out':
            u = _ease_out_cubic(self._chat_age / max(1, t.comment_fade_out_frames))
            self._chat_alpha = 1.0 - u
            self._chat_offset_y = round(t.comment_slide_out_px * u)

        # 2. Verdict stamp / rank reveal animation (triggers on '' -> non-empty result)
        if stamp_identity != self._stamp_key:
            self._stamp_key = stamp_identity
            self._stamp_result = stamp_result
            self._stamp_age = t.stamp_frames
        elif stamp_result and stamp_result != self._stamp_result:
            self._stamp_result = stamp_result
            self._stamp_age = 0
        elif self._stamp_age < t.stamp_frames:
            self._stamp_age += 1
        stamp_progress = min(1.0, self._stamp_age / max(1, t.stamp_frames))

        # 3. Board crossfade when switching corner mode (news <-> tier <-> judge etc.)
        if mode != self._board_mode_prev:
            if self._board_last_img is not None:
                self._board_prev_img = self._board_last_img
                self._board_trans_age = 0
            self._board_mode_prev = mode
        elif self._board_trans_age < t.board_transition_frames:
            self._board_trans_age += 1
        board_trans = min(1.0, self._board_trans_age / max(1, t.board_transition_frames))
        return stamp_progress, board_trans

    # ---- 画角 ----
    def direct(self, stage):
        """描画とアバターが同じ判断を使うための、副作用のない画角の選択。"""
        card = stage.desk_card if _board_mode(stage).startswith('desk:') else None
        if card is None and stage.desk_card and not _host_active(stage):
            card = stage.desk_card  # 初見さんへの返事でも黒板は消さない。
        board = ('judge' if card.kind == 'judge' else 'tier') if card else 'note'
        picked = 0 <= stage.selected < len(stage.chat) and not _host_active(stage)
        lingering = (self._chat_phase in ('in', 'shown', 'linger') and self._chat_visible_key
                     and self._chat_visible_key[0] == 'chat' and not _host_active(stage))
        return dict(board=board, letter=bool(picked or lingering))

    @property
    def animating(self):
        return (self._moving or min(self._ink_age, self._letter_age, self._desk_age) < MOVE_DELAY + FADE)

    def face(self, name):
        def sized(size):
            if (name, size) not in self._faces:
                self._faces[name, size] = Face(str(self.directory/'assets/fonts'/f'{name}.ttf'), size)
            return self._faces[name, size]
        return sized

    # ---- 壁の紙 ----
    def _topic_card(self, stage, kind, source, title, detail, starters, *, step=None, intro=False, note_pair=None):
        """ガラスのボードの代わりに、紙へ書く内容だけを返す。"""
        topic = stage.display_topic
        ja = stage.language.startswith('ja')
        # 開発者の発言中も再開用の記事は保持される。発言にその記事の出典を付けない。
        if topic and not _host_active(stage):
            kind = 'いまの話' if ja else 'On my mind'
            if stage.resume_topic:
                kind = '返事のあと、続きを話すね' if ja else 'Back to this in a moment'
            elif topic.phase == 'finished':
                kind = 'さっきの話' if ja else 'Earlier'
            elif topic.phase == 'standby':
                kind = '最初の話' if ja else 'First up'
            elif step == 2:
                kind = 'みんなに聞きたい話' if ja else 'What do you think?'
            credit = '　'.join(filter(None, (topic.publisher, topic.date)))
            host = detail.split(' · ')[0] if detail.startswith(('出典 ', 'Source ')) else ''
            discovery = source.split(' · ')[0]
            small = tuple(dict.fromkeys(filter(None, (credit, host, discovery))))
            return SimpleNamespace(label=kind, title=title, small=small, sentence=False)
        if _host_active(stage) and (stage.speaker == 'Host' or stage.host_speaking):
            # いま話している言葉は字幕に出る。紙で繰り返さない。
            title = 'ふたりで話し中' if ja else 'Talking together'
        label = kind if _host_active(stage) or intro or stage.bookend else ('今夜の話' if ja else 'Tonight')
        return SimpleNamespace(label=label, title=title, small=(detail,) if detail else (), sentence=True)

    def _note_tile(self, content):
        w, h = 376, 336
        tile = Image.new('RGBA', (w, h))
        d = ImageDraw.Draw(tile)
        hand, serif = self.face(HAND), self.face(SERIF)
        hand(23).draw(d, 0, 25, ellipsize(content.label, hand(23), w), RED)
        size, rows = _fit(_clean(content.title), serif, ((34, 3), (31, 4), (28, 4), (25, 5), (22, 6)), w)
        step = round(size * 1.46)
        y = 44 + size
        for row in rows:
            serif(size).draw(d, 0, y, row, INK)
            y += step
        y = y - step + 34
        if content.sentence and content.small:
            room = max(1, (h - y) // 27)
            _, lines = _fit(_clean(content.small[0]), hand, ((19, min(4, room)),), w)
        else:
            lines = [ellipsize(line, hand(18), w) for line in content.small[:3]]
            y = max(y, h - 27 * len(lines))
        for line in lines:
            if y > h:
                break
            hand(19 if content.sentence else 18).draw(d, 0, y, line, PALE)
            y += 27
        return tile

    def _note_ink(self, stage, letter):
        news = stage.display_topic and not _host_active(stage)
        content = self._article(stage) if news else self._what_if_card(stage)
        key = 'note', letter, content.label, content.title, content.small
        if key == self._ink_key:
            return key, None
        layer = _wall()
        cx, cy = 1600, 402
        if letter:
            _place(layer, _turned(self._note_tile(content), 1.1, .8), cx / 1.25 + 30, cy / 1.25 + 50)
        else:
            _place(layer, _turned(self._note_tile(content), 1.1), cx, cy)
        return key, layer

    # ---- 黒板 ----
    @staticmethod
    def _tag_size(size, pin):
        # 多行ではピンを外し、文字を縮める前に紙の余白を詰める。
        return (round(size * .72), size * 2) if pin else (round(size * .38), round(size * 1.5))

    def _tag(self, text, size, hot=False, pin=True):
        face = self.face(CHALKY)(size)
        tw = round(face.getlength(text))
        pad, high = self._tag_size(size, pin)
        w = tw + pad * 2
        tile = Image.new('RGBA', (w + 24, high + 28))
        shade = Image.new('RGBA', tile.size)
        ImageDraw.Draw(shade).rectangle((15, 18, 13 + w, 16 + high), fill=(0, 0, 0, 120))
        tile.alpha_composite(shade.filter(ImageFilter.GaussianBlur(4)))
        top, bottom = ((246, 215, 146), (223, 174, 94)) if hot else ((239, 227, 210), (220, 203, 184))
        t = np.linspace(0, 1, high, dtype=np.float32)[:, None, None]
        paper = np.broadcast_to(np.array(top) * (1 - t) + np.array(bottom) * t, (high, w, 3))
        tile.paste(Image.fromarray(np.uint8(paper)), (12, 12))
        d = ImageDraw.Draw(tile)
        d.rectangle((12, 12, 11 + w, 11 + high), outline=(58, 38, 42, 110))
        face.draw(d, 12 + pad, 12 + round(high * .5 + size * .36), text, INK)
        if pin:
            x, r = 12 + w // 2, 7
            d.ellipse((x - r + 2, 6, x + r + 2, 6 + 2 * r), fill=(0, 0, 0, 70))
            d.ellipse((x - r, 4, x + r, 4 + 2 * r), fill='#9b5053', outline='#5c2c33')
            d.ellipse((x - 4, 7, x, 11), fill='#e2bcb7')
        return tile

    def _tier_rows(self, names, width, height=88):
        """割り当てられた段の中で、順序と件数を保ちつつ大きな文字を選ぶ。"""
        face = self.face(CHALKY)
        for size, cells in ((28, 11), (25, 11), (22, 11), (20, 11), (17, 11), (15, 11),
                            (13, 11), (13, 8), (13, 6), (13, 4)):
            pin = size >= 22 and len(names) <= 3
            pad, high = self._tag_size(size, pin)
            rows, left = [[]], width
            for name in names:
                label = ellipsize(name, face(size), size * cells)
                w = round(face(size).getlength(label)) + 2 * pad + (12 if pin else 8)
                if w > left:
                    rows.append([])
                    left = width
                rows[-1].append((name, label, w))
                left -= w
            if len(rows) * (high + 8) <= height:
                # 最後の行だけ1枚になる場合などは、収まる範囲で枚数を揃える。
                tags = [tag for row in rows for tag in row]
                n = max(1, math.ceil(len(tags) / len(rows)))
                even = [tags[i:i+n] for i in range(0, len(tags), n)]
                if even and all(sum(t[2] for t in row) <= width for row in even):
                    rows = even
                break
        return size, rows

    def _tier_ink(self, card, stamp):
        result = card.result.split('→')[-1].strip()
        key = 'tier', card.title, card.board, card.item if result else '', result, round(stamp, 3)
        if key == self._ink_key:
            return key, None
        # 判子の動きの間は、動く1枚だけを描き直す。
        still = card.title, card.board, card.item if result else ''
        if self._tier_base is None or self._tier_base[0] != still:
            self._tier_base = still, *self._tier_board(card, bool(result))
        _, base, hot = self._tier_base
        layer = base.copy()
        if hot:
            tile, tilt, pinned, cx, cy = hot
            scale, alpha = _stamp_transform(stamp)
            tile = _turned(tile, tilt, scale * 1.05 if pinned else 1.)
            _place(layer, _scale_alpha(tile, alpha), cx, cy)
        return key, layer

    def _tier_board(self, card, decided):
        ranks = ('S', 'A', 'B', 'C', 'F')
        layer, chalk = _wall(), Image.new('RGBA', (690, 520))
        d = ImageDraw.Draw(chalk)
        face = self.face(CHALKY)
        theme = _clean(card.title)
        head = face(32).draw(d, 2, 40, '勝手にTier表', CHALK) + 34
        size = next((s for s in (32, 28, 25, 22) if face(s).getlength(theme) <= 650 - head), 22)
        face(size).draw(d, head, 40, ellipsize(theme, face(size), 650 - head), RANK_CHALK['S'])
        board = {rank: [n for n, r in card.board if r == rank] for rank in ranks}
        # 通常は5段均等。札が集中した段にだけ、空の段から高さを譲る。
        demand = {rank: max(0, len(names) - 3) for rank, names in board.items()}
        total = sum(demand.values())
        extra = 24 * sum(not names for names in board.values()) if total else 0
        y, bands = 57, {}
        for rank in ranks:
            height = 64 if extra and not board[rank] else 88 + extra * demand[rank] / (total or 1)
            bands[rank] = round(y), round(y + height) - round(y)
            d.line((0, round(y), 606 if y >= 380 else 650, round(y)), fill=(236, 230, 218, 105), width=2)
            face(54).draw(d, 2, round(y + height / 2 + 20), rank, RANK_CHALK[rank])
            y += height
        chalk = _textured(chalk, 'chalk')
        _place(layer, chalk, 1122 + chalk.width / 2, 130 + chalk.height / 2)
        special = None
        for rank, (top, height) in bands.items():
            # 右下はランプの傘が前に来る。
            if not board[rank]:
                continue
            bottom = 130 + top + height
            width = 500 if bottom > 550 else 530 if bottom > 505 else 566
            size, rows = self._tier_rows(board[rank], width, height)
            high = height / len(rows)
            pinned = size >= 22 and len(board[rank]) <= 3
            for line, row in enumerate(rows):
                x = 1200
                for name, label, w in row:
                    hot = decided and name == card.item
                    tile = self._tag(label, size, hot, pin=pinned)
                    tilt = (sum(map(ord, name)) % 9 - 4) * (.45 if pinned else .2)
                    cx, cy = x + (w - (12 if pinned else 8)) / 2, 130 + top + high * (line + .5) + 1
                    if hot:
                        special = tile, tilt, pinned, cx, cy
                    else:
                        _place(layer, _turned(tile, tilt), cx, cy)
                    x += w
        return layer, special

    def _desk_slip(self, card, letter):
        """机の上の1枚だけの紙。コメントのカードがあるときは出さない。"""
        if card is None or card.kind == 'judge' or letter:
            return None
        if card.item and not card.result:
            text = ('もう一度… ' if '再' in card.label else '次は… ') + _clean(card.item)
        else:
            text, guide = _clean(card.question), '「それは絶対S！」も待ってるね'
            if not text or self.face(CHALKY)(20).getlength(text) > 376:
                text = guide
        return text

    # ---- 相談の紙 ----
    def _judge_ink(self, card, stamp):
        still = 'judge', card.item, card.label, card.result, card.music
        key = (*still, round(stamp, 3))
        if key == self._ink_key:
            return key, None
        # 押印中は同じ相談文の組版と紙の回転を繰り返さない。
        if self._judge_base is None or self._judge_base[0] != still:
            seal = self._seal(card.result) if card.result else None
            self._judge_base = still, self._judge_paper(card), seal
        _, paper, seal = self._judge_base
        if seal is None:
            return key, paper
        layer = paper.copy()
        scale, alpha = _stamp_transform(stamp)
        _place(layer, _scale_alpha(_turned(seal, -8, scale), alpha * .94), 1580, 490)
        return key, layer

    def _judge_paper(self, card):
        layer, tile = _wall(), Image.new('RGBA', (512, 372))
        d = ImageDraw.Draw(tile)
        hand, label = self.face(HAND), _clean(card.label) or '本日の相談'
        hand(24).draw(d, 0, 26, 'AIジャッジ', RED)
        label = ellipsize(label, hand(24), 330)
        hand(24).draw(d, 504 - hand(24).getlength(label), 26, label, INK)
        d.line((0, 44, 504, 44), fill='#7a5d55', width=1)
        d.line((0, 48, 504, 48), fill='#7a5d55', width=1)
        size, rows = _fit(_clean(card.item) or '新しい相談を募集中', hand,
                          ((31, 3), (27, 4), (24, 4), (21, 5), (19, 6)), 500)
        y = 62 + size
        for row in rows:
            hand(size).draw(d, 2, y, row, INK)
            y += round(size * 1.5)
        is_open = label == '相談受付中'
        if card.result and label == '視聴者の相談':
            notes = ('控訴は2分以内に1回だけ', '「控訴：理由」で送ってね')
        elif label in ('逆転判決', '控訴棄却'):
            notes = ('これで確定。', '控訴はここまで。')
        elif is_open or card.result:
            notes = ('「相談：深夜のラーメンはアリ？」', 'みたいに送ってね')
        else:
            notes = ('もう一度、考え中…' if label == '控訴審' else '考え中…',)
        for i, note in enumerate(notes):
            hand(20).draw(d, 4, 330 + i * 29 - (0 if len(notes) > 1 else -14), note, PALE)
        _place(layer, _turned(tile, -.8), 1450, 386)
        return layer

    def _seal(self, result):
        ink = VERDICT_INK.get(result, RED)
        tile = Image.new('RGBA', (248, 144))
        d = ImageDraw.Draw(tile)
        d.rounded_rectangle((5, 5, 242, 138), 13, outline=ink, width=7)
        d.rounded_rectangle((16, 16, 231, 127), 7, outline=ink, width=2)
        serif = self.face(SERIF)
        size = next((s for s in (80, 60, 48, 40, 34) if serif(s).getlength(result) <= 200), 34)
        serif(size).draw(d, 124 - serif(size).getlength(result) / 2, 72 + size * .36, result, ink)
        return _textured(tile, 'stamp')

    # ---- おたより ----
    def _letter_ink(self, stage):
        name, text = _clean(stage.chat[stage.selected].name), _clean(stage.chat[stage.selected].text)
        ja = stage.language.startswith('ja')
        key = ja, name, text
        if key == self._letter_key and self._letter is not None:
            return
        self._letter_key = key
        hand = self.face(HAND)
        tile = Image.new('RGBA', (396, 148))
        d = ImageDraw.Draw(tile)
        head = 'おたより　' if ja else 'From '
        x = hand(20).draw(d, 0, 20, head, '#9a3a32')
        tail = ' さん' if ja else ''
        name = ellipsize(name, hand(20), round(390 - x - hand(20).getlength(tail)))
        hand(20).draw(d, x, 20, name + tail, '#9a3a32')
        size, rows = _fit(text or '…', hand, ((29, 2), (24, 3), (20, 4)), 390)
        y = 32 + size
        for row in rows:
            hand(size).draw(d, 0, y, row, INK)
            y += {29: 44, 24: 35, 20: 27}[size]
        self._letter = tile

    # ---- 字幕 ----
    def _subtitles(self, stage, close=False):
        # 思案は視線と表情で伝える。間を台詞で埋めたり、直前の字幕を出し直したりしない。
        if stage.thinking and not stage.caption:
            return None
        ja = stage.language.startswith('ja')
        text = stage.caption or ('' if stage.host_speaking or (_host_active(stage) and not stage.replying)
                                 else stage.previous)
        text = re.sub(r'(?<=[^\x00-\u024f])\s+(?=[^\x00-\u024f])', '', ' '.join(text.split()))
        if not text:
            return None
        left = CLOSE_LEFT if close else CAPTION_LEFT
        width = CAPTION_RIGHT - left
        face = self.face(ROUND)
        size, rows = _fit(text, face, tuple((s, 2) for s in CAPTION_SIZES), width)
        if len(rows) == 2 and (_break_cost(text, len(rows[0])) or 0) >= 16:
            # 語の途中で切れるなら、2段階まで小さくして自然な切れ目を探す。
            at = CAPTION_SIZES.index(size)
            for smaller in CAPTION_SIZES[at + 1:at + 3]:
                trial = _wrap(text, face(smaller), width, 2)
                if trial and len(trial) == 2 and (_break_cost(text, len(trial[0])) or 0) < 16:
                    size, rows = smaller, trial
                    break
        widest = max(map(face(size).getlength, rows))
        center = max(1015, left + widest / 2)
        baselines = (134,) if len(rows) == 1 else (156 - round(size * 1.42), 156)
        ink = '#e3efe7' if stage.speaker == 'Host' else '#fff8f0'
        edge = '#23171c'
        left, w = round(center - widest / 2) - 24, round(widest) + 48
        panel, words = Image.new('RGBA', (w, CAPTION_H)), Image.new('RGBA', (w, CAPTION_H))
        d, over = ImageDraw.Draw(panel), ImageDraw.Draw(words)
        # 縁を先にまとめて描き、隣の字の縁が前の字へ乗らないようにする。
        for row, y in zip(rows, baselines):
            x = center - face(size).getlength(row) / 2 - left
            face(size).draw(d, x, y, row, edge, stroke_width=4, stroke_fill=edge)
            face(size).draw(over, x, y, row, ink)
        if stage.speaker == 'Host':
            tag, y = 'ホスト' if ja else 'Host', baselines[0] - size - 10
            x = center - face(20).getlength(tag) / 2 - left
            face(20).draw(d, x, y, tag, edge, stroke_width=3, stroke_fill=edge)
            face(20).draw(over, x, y, tag, '#a9d2c0')
        shade = panel.getchannel('A').filter(ImageFilter.GaussianBlur(4)).point(lambda a: round(a * .6))
        result = Image.new('RGBA', panel.size)
        result.paste((0, 0, 0, 255), (0, 3), shade)
        result.alpha_composite(panel)
        result.alpha_composite(words)
        return result, left

    @lru_cache(maxsize=2)
    def _badge_tile(self, live):
        face = self.face(ROUND)(20)
        tile = Image.new('RGBA', (220, 60))
        face.draw(ImageDraw.Draw(tile), 30, 38, "Ray's Desk", (0, 0, 0, 210), stroke_width=1, stroke_fill=(0, 0, 0, 210))
        tile = tile.filter(ImageFilter.GaussianBlur(3))
        d = ImageDraw.Draw(tile)
        if live:
            d.ellipse((10, 26, 20, 36), fill='#f0685a')
        face.draw(d, 30, 38, "Ray's Desk", '#f6e9df')
        return tile

    # ---- 合成 ----
    def _write(self, stage, stamp, room=None):
        shot = self.direct(stage)
        close = shot['board'] == 'note' and not shot['letter']
        before = self._shot
        if before is None:
            self._ink_age = self._letter_age = self._desk_age = 1000
        elif before != shot:
            was_close = before['board'] == 'note' and not before['letter']
            if before['board'] != shot['board'] or was_close != close:
                self._ink_age = 0
                self._departing = None
                if room and room['zoom'] == 1 and {before['board'], shot['board']} == {'tier', 'judge'}:
                    self._departing = (before['board'], self._ink_key, self._ink)
            self._delay = MOVE_DELAY if was_close != close else SWAP_DELAY
            if shot['letter'] and not before['letter']:
                self._letter_age = 0
            self._desk_age = 0
            self._caption_key = None
        else:
            self._ink_age += 1
            self._letter_age += 1
            self._desk_age += 1
        self._shot = shot
        card = stage.desk_card if shot['board'] != 'note' else None
        if shot['board'] == 'note':
            key, ink = self._note_ink(stage, shot['letter'])
        elif shot['board'] == 'judge':
            key, ink = self._judge_ink(card, stamp)
        else:
            key, ink = self._tier_ink(card, stamp)
        if ink is not None:
            self._ink, self._ink_key = ink, key
        if 0 <= stage.selected < len(stage.chat) and not _host_active(stage):
            self._letter_ink(stage)

        caption_key = (close, stage.speaker, stage.caption, stage.previous, stage.thinking, stage.host_speaking,
                       stage.replying, _host_active(stage), stage.language)
        if caption_key != self._caption_key:
            self._panel = self._subtitles(stage, close)
            self._caption_key = caption_key
        slip = self._desk_slip(card, shot['letter'])

        def fade(age):
            return round(max(0., min(1., (age - self._delay) / FADE)), 3)
        ink_alpha = fade(self._ink_age)
        old_key, old_alpha = None, 0
        if self._departing:
            if room and room[self._departing[0]] > .001:
                # 文字の重なりは短くし、空の黒板も挟まない。
                old_board, old_key, old_ink = self._departing
                old_alpha = round(room[old_board] ** 2, 3)
                ink_alpha = round(room[shot['board']] ** 2, 3)
            else:
                self._departing = None
                self._ink_age = MOVE_DELAY + FADE
                ink_alpha = 1.
        letter_alpha = fade(self._letter_age) if shot['letter'] else 0
        letter_pos, zoom = (1054, 736), 1.
        if room:
            # 机の紙はブラウザー側の絵に含まれる。退場中も同じ位置・濃さで本文を描く。
            letter_alpha = room['letter'] if self._letter is not None and not _host_active(stage) else 0
            if letter_alpha:
                zoom = room['zoom']
                letter_pos = round(1054 * zoom + room['x']), round(736 * zoom + room['y'])
            elif not shot['letter']:
                self._letter = self._letter_key = None
        slip_alpha = fade(self._desk_age) if slip else 0
        if slip_alpha and slip != getattr(self._desk_note, 'text', None):
            face = self.face(CHALKY)
            size = next((s for s in (28, 25, 22) if face(s).getlength(slip) <= 376), 20)
            tile = self._tag(ellipsize(slip, face(size), 376), size)
            self._desk_note = SimpleNamespace(text=slip, tile=_turned(tile, -1.4))
        things = []  # 机のカードと札
        if slip_alpha:
            things.append((self._desk_note.tile, slip_alpha, (1104, 716)))
        if letter_alpha:
            letter = self._letter
            if zoom != 1:
                letter = letter.resize((round(letter.width * zoom), round(letter.height * zoom)), Image.Resampling.BILINEAR)
            things.append((letter, letter_alpha, letter_pos))
        thing_key = (slip if slip_alpha else None, slip_alpha, self._letter_key if letter_alpha else None,
                     letter_alpha, letter_pos, zoom)
        keys = (self._ink_key if ink_alpha else None, ink_alpha, old_key, old_alpha), thing_key, (thing_key, caption_key)
        for i, (top, bottom) in enumerate(BANDS):
            if keys[i] == self._band_keys[i]:
                continue
            band = Image.new('RGBA', (SIZE[0], bottom - top))
            if i == 0:
                pos = WALL[0], WALL[1] - top
                if old_alpha:
                    band.paste(_scale_alpha(old_ink, old_alpha * .97), pos)
                if ink_alpha:
                    tile = _scale_alpha(self._ink, ink_alpha * .97)
                    if old_alpha:
                        band.alpha_composite(tile, pos)
                    else:
                        band.paste(tile, pos)
            else:
                for tile, alpha, (x, y) in things:
                    from_y, to_y = max(top, y), min(bottom, y + tile.height)
                    if to_y > from_y:
                        part = tile.crop((0, from_y - y, tile.width, to_y - y))
                        band.alpha_composite(_scale_alpha(part, alpha), (x, from_y - top))
            if i == 2:
                if self._panel is not None:
                    panel, left = self._panel
                    band.alpha_composite(panel, (max(0, left), 0))
                # カメラに追従させず、寄りでも引きでも画面左下に固定する。
                band.alpha_composite(self._badge_tile(self.live), (34, 1007 - top))
            self._layer.paste(band, (0, top))
            self._band_keys[i] = keys[i]

    def _still(self):
        """アバターの準備前と、アバターを使わない確認用の部屋。"""
        close = self._shot['board'] == 'note' and not self._shot['letter']
        name = ('close' if close else self._shot['board'], 'close' if close else
                'comment' if self._shot['letter'] else 'tier' if self._shot['board'] == 'tier' else 'news')
        if self._plates is None or self._plates[0] != name:
            room = self.directory/'assets/room'
            with Image.open(room/f'bg_{name[0]}.png') as wall, Image.open(room/f'fg_{name[1]}.png') as desk:
                image = wall.convert('RGB')
                image.paste(desk, (0, 0), desk.convert('RGBA'))
            self._plates = name, image
        return self._plates[1]

    def compose(self, stage, portrait=None, *, tick=0, video=None):
        self._minute = int(time.time() // 60)
        stamp, _ = self._update_motion(stage)
        room = portrait.info.get('ray_room') if isinstance(portrait, Image.Image) else getattr(portrait, 'opaque', None)
        self._write(stage, stamp, room)
        if portrait is not None and video is not None and video.device is not None:
            frame = video.render(self, stage, portrait, tick, 1.)
            if frame is not None:
                return frame
        if portrait is None:
            image = self._still().copy()
        else:
            image = (portrait if isinstance(portrait, Image.Image) else portrait.to_image()).convert('RGB')
        image.paste(self._layer, (0, 0), self._layer)
        return image
