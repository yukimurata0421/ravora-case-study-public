"""日本語の参加企画用の盤面・判決印・参加案内。進行と判定は DeskShow が管理する。"""
from functools import lru_cache

from PIL import Image, ImageDraw

from ravora.desk_decision import RANKS
from ravora.live_overlay import _rows, _text, typeface

_CREAM = "#F6F2ED"
_APRICOT = "#F4B76A"
_COPPER = "#B87B44"
_SUBTEXT = "#BEB6AD"
_MUTED = "#8F8A85"

# 勝手にTier表 ランク配色 (塗り, 文字色)
_RANK_STYLE = {
    "S": ("#F2B450", "#16120B"),
    "A": ("#D15141", "#FFF9F5"),
    "B": ("#4EB0A0", "#0B1A18"),
    "C": ("#4B75B8", "#F6F9FF"),
    "F": ("#735C7A", "#F6F2ED"),
}
_TIER_LABEL_COLOR = {
    "異議あり": "#E66E5A",
    "再評価": "#E66E5A",
    "持ち込み": "#F4B76A",
    "判定": "#F5C77E",
    "表が完成": "#F5C77E",
    "据え置き": "#86A8CC",
}

# AIジャッジ ラベル・判決スタンプ配色
_JUDGE_LABEL_COLOR = {
    "控訴審": "#E27A53",
    "逆転判決": "#F5C065",
    "控訴棄却": "#B393A2",
    "相談受付中": "#5CB3A6",
    "視聴者の相談": "#F4B76A",
    "本日の相談": "#E6C59C",
}
_VERDICT_STYLE = {
    "有罪": ("#E85549", "#FF786E", "#291217"),
    "無罪": ("#44B89E", "#67DFC2", "#102422"),
    "ギリセーフ": ("#E5A747", "#F7C568", "#271E12"),
    "却下": ("#8E98B0", "#B5BED4", "#191D28"),
}


def _clean(value):
    """視聴者入力を含むテキストを安全に整形する。"""
    return " ".join(str(value or "").split())


def _tw(text, size, bold=False):
    """文字列の描画幅をピクセル単位で返す。"""
    return typeface(text, size, bold=bold).getlength(text) if text else 0.0


def _fit_lines(text, width, presets):
    """収まる最大のフォントサイズと折り返し行を選ぶ。"""
    for size, limit, step in presets[:-1]:
        lines = _rows(text, size, width, limit=limit + 1, bold=True)
        if len(lines) <= limit:
            return lines, size, step
    size, limit, step = presets[-1]
    return _rows(text, size, width, limit=limit, bold=True), size, step


@lru_cache(maxsize=2)
def _mask(size, radius):
    """2倍スーパーサンプリングで角丸アルファマスクを適用する。"""
    w, h = size
    mask = Image.new("L", (w * 2, h * 2), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        (0, 0, w * 2 - 1, h * 2 - 1), radius=radius * 2, fill=255
    )
    return mask.resize(size, Image.Resampling.LANCZOS)


def _round_card(base, radius):
    base.putalpha(_mask(base.size, radius))
    return base


def _base_card(size, bg, border, radius):
    """スタジオ照明の縁取りを備えたベースキャンバスを生成する。"""
    w, h = size
    img = Image.new("RGBA", (w, h), bg)
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((1, 1, w - 2, h - 2), radius=radius - 1, outline=border, width=1)
    draw.line((radius, 1, w - radius, 1), fill=_COPPER, width=2)
    draw.line((radius + 14, 1, min(w - radius, radius + 150), 1), fill=_APRICOT, width=2)
    return img, draw


def _header_bar(draw, x, y, title, color, right_x):
    """エディトリアル調のアクセントバー付き見出しを描く。"""
    draw.rectangle((x, y - 8, x + 4, y + 8), fill=color)
    _text(draw, x + 12, y, title, size=14, color=color, bold=True, anchor="lm")
    hx = x + 12 + int(_tw(title, 14, True)) + 12
    if hx < right_x:
        draw.line((hx, y, right_x, y), fill="#2B3142", width=1)


def _draw_arrow(draw, x0, x1, cy, color):
    """フォント依存を避けてベクター矢印を描画する。"""
    head = x1 - 15
    draw.rectangle((x0, cy - 3, head, cy + 3), fill=color)
    draw.polygon([(head - 1, cy - 10), (x1, cy), (head - 1, cy + 10)], fill=color)


def _draw_chips(draw, ry, entries, active, rfill, rink):
    # 最大4件のチップをx=426..1039内に可変幅・1〜2行で描画
    items = entries[:4]
    if not items:
        return
    x0, gap, n = 426, 7, len(items)
    budget = 1039 - x0 - gap * (n - 1)

    def _wrap(name, max_w):
        # 18px優先・必要時17pxで省略なしの2行折り返し幅を算出
        lim, key = max(36, max_w - 20), "".join(name.split())
        for sz in (18, 17):
            tw = _tw(name, sz, True)
            for cap in (min(lim, max(36, int(tw * 0.54) + 8)), lim):
                lines = _rows(name, sz, cap, limit=2, bold=True) or [name]
                if "".join("".join(lines).split()) == key:
                    mw = max(_tw(line, sz, True) for line in lines)
                    return min(max_w, max(64, int(mw) + 22)), sz, lines
        return max_w, 17, _rows(name, 17, lim, limit=2, bold=True) or [name]

    # 短い名前は20px・1行を維持し、溢れる時のみ長い順に2行化
    specs = [(max(64, int(_tw(s, 20, True) + 22)), 20, [s]) for s in items]
    while (total := sum(spec[0] for spec in specs)) > budget:
        single_line = [i for i, spec in enumerate(specs) if spec[1] == 20]
        if not single_line:
            break
        i = max(single_line, key=lambda k: specs[k][0])
        available = max(budget // n, budget - (total - specs[i][0]))
        specs[i] = _wrap(items[i], available)

    cx = x0
    for name, (cw, fsz, lines) in zip(items, specs):
        highlight = bool(active) and name == active
        if highlight:
            draw.rounded_rectangle((cx, ry + 3, cx + cw, ry + 47), radius=8, fill=rfill, outline=_CREAM, width=2)
            tx, col, wlim = cx + cw // 2, rink, cw - 14
        else:
            draw.rounded_rectangle((cx, ry + 4, cx + cw, ry + 46), radius=7, fill="#192030", outline="#2E374C", width=1)
            draw.rectangle((cx + 1, ry + 11, cx + 4, ry + 39), fill=rfill)
            tx, col, wlim = cx + (cw + 4) // 2, _CREAM, cw - 16
        if len(lines) == 1:
            _text(draw, tx if highlight else cx + 11, ry + 25, lines[0], size=fsz, color=col, bold=True, width=wlim if highlight else cw - 18, anchor="mm" if highlight else "lm")
        else:
            dy = 9 if fsz <= 17 else 10
            for y, line in zip((ry + 25 - dy, ry + 25 + dy), lines):
                _text(draw, tx, y, line, size=fsz, color=col, bold=True, width=wlim, anchor="mm")
        cx += cw + gap


def _tier_card(view):
    """勝手にTier表メインパネル (1065x311) を描画する。"""
    img, draw = _base_card((1065, 311), "#111622", "#283044", 24)
    title = _clean(view.title)
    item = _clean(view.item)
    label = _clean(view.label) or "審議中"
    old_rank, _, new_rank = view.result.rpartition(" → ")
    board = tuple(view.board or ())
    total = max(0, int(view.total or 0))
    done = len(board)

    # 左カラム上段: 番組ロゴと進行ゲージ
    draw.rectangle((24, 20, 28, 42), fill=_APRICOT)
    _text(draw, 37, 31, "勝手にTier表", size=19, color=_APRICOT, bold=True, anchor="lm")
    total_txt = f"/{total}" if total else ""
    _text(draw, 324, 32, total_txt, size=14, color=_MUTED, anchor="rm")
    done_x = 324 - int(_tw(total_txt, 14)) - 2
    _text(draw, done_x, 31, str(done), size=18, color=_CREAM, bold=True, anchor="rm")
    draw.rounded_rectangle((24, 49, 324, 52), radius=2, fill="#22293A")
    if total > 0 and done > 0:
        fill_w = max(8, int(300 * min(1.0, done / total)))
        draw.rounded_rectangle((24, 49, 24 + fill_w, 52), radius=2, fill=_APRICOT)

    # テーマ見出し
    _text(draw, 24, 74, "お題", size=13, color="#D8965A", bold=True, anchor="lm")
    draw.line((58, 67, 58, 81), fill="#3A3533", width=1)
    _text(draw, 67, 74, title or "テーマ未設定", size=19, color=_CREAM, bold=True, width=257, anchor="lm")

    # 注目アイテムカード
    spot_border = _RANK_STYLE[new_rank][0] if new_rank in _RANK_STYLE else "#2C3448"
    draw.rounded_rectangle((22, 97, 326, 291), radius=14, fill="#171D2C", outline=spot_border, width=1)
    lbl_col = _TIER_LABEL_COLOR.get(label, _APRICOT)
    draw.rectangle((36, 111, 41, 125), fill=lbl_col)
    _text(draw, 49, 118, label, size=14, color=lbl_col, bold=True, width=165, anchor="lm")
    lx = 49 + min(165, int(_tw(label, 14, True))) + 10
    if lx < 312:
        draw.line((lx, 118, 312, 118), fill="#2B3245", width=1)

    # 現在の対象項目
    if item:
        lines, fsz, step = _fit_lines(item, 276, ((27, 1, 32), (23, 1, 28), (20, 2, 25)))
        y0 = 169 - ((len(lines) - 1) * step) // 2
        for i, line in enumerate(lines):
            _text(draw, 36, y0 + i * step, line, size=fsz, color=_CREAM, bold=True, width=276, anchor="lm")
    elif label == "表が完成":
        done_msg = f"全{total}項目 確定" if total else "表が完成"
        _text(draw, 174, 169, done_msg, size=22, color=_APRICOT, bold=True, anchor="mm")
    else:
        _text(draw, 174, 169, "次の項目を待機中", size=17, color=_MUTED, anchor="mm")

    draw.line((36, 208, 312, 208), fill="#283044", width=1)

    # 判定結果エリア (未確定時はネタバレなしで待機表示)
    if not new_rank:
        if label == "表が完成":
            _text(draw, 174, 250, "ランキング確定", size=18, color=_APRICOT, bold=True, anchor="mm")
        else:
            for i, rk in enumerate(RANKS):
                rx = 64 + i * 46
                draw.rounded_rectangle((rx, 233, rx + 36, 267), radius=7, fill="#1E2536", outline="#2E364A", width=1)
                _text(draw, rx + 18, 250, rk, size=16, color="#6B7285", bold=True, anchor="mm")
    elif old_rank and old_rank in _RANK_STYLE and new_rank in _RANK_STYLE:
        ofill, _ = _RANK_STYLE[old_rank]
        nfill, nink = _RANK_STYLE[new_rank]
        draw.rounded_rectangle((74, 227, 124, 273), radius=9, fill="#131824", outline=ofill, width=2)
        _text(draw, 99, 250, old_rank, size=27, color=ofill, bold=True, anchor="mm")
        _draw_arrow(draw, 138, 194, 250, nfill if old_rank != new_rank else _SUBTEXT)
        draw.rounded_rectangle((208, 224, 266, 276), radius=10, fill=nfill, outline=_CREAM if old_rank != new_rank else nfill, width=2)
        _text(draw, 237, 250, new_rank, size=32, color=nink, bold=True, anchor="mm")
    elif new_rank in _RANK_STYLE:
        nfill, nink = _RANK_STYLE[new_rank]
        draw.rounded_rectangle((70, 224, 132, 276), radius=10, fill=nfill)
        _text(draw, 101, 250, new_rank, size=34, color=nink, bold=True, anchor="mm")
        _text(draw, 148, 250, "ランク決定", size=20, color=_CREAM, bold=True, anchor="lm")
    else:
        _text(draw, 174, 250, _clean(view.result), size=22, color=_APRICOT, bold=True, width=264, anchor="mm")

    # 右カラム: 5レーンTierチャート
    draw.line((344, 18, 344, 293), fill="#252C3E", width=1)
    lanes = {rk: [] for rk in RANKS}
    for raw_name, raw_rank in board:
        cname, crank = _clean(raw_name), _clean(raw_rank).upper()
        if cname and crank in lanes:
            lanes[crank].append(cname)

    for idx, rk in enumerate(RANKS):
        ry = 16 + idx * 57
        rfill, rink = _RANK_STYLE[rk]
        draw.rounded_rectangle((360, ry, 411, ry + 50), radius=8, fill=rfill)
        _text(draw, 386, ry + 25, rk, size=26, color=rink, bold=True, anchor="mm")
        draw.rounded_rectangle((417, ry, 1047, ry + 50), radius=8, fill="#0D111C", outline="#1F2638", width=1)
        draw.rectangle((418, ry + 11, 420, ry + 39), fill=rfill)

        if lanes[rk]:
            _draw_chips(draw, ry, lanes[rk], item if new_rank == rk else "", rfill, rink)

    return _round_card(img, 24)


def _draw_scales(draw, cx, cy, color):
    """AIジャッジ用のミニマルな天秤アイコンを描画する。"""
    draw.ellipse((cx - 2, cy - 11, cx + 2, cy - 7), fill=color)
    draw.line((cx, cy - 8, cx, cy + 9), fill=color, width=2)
    draw.line((cx - 7, cy + 9, cx + 7, cy + 9), fill=color, width=2)
    draw.line((cx - 11, cy - 5, cx + 11, cy - 5), fill=color, width=2)
    for sx in (cx - 11, cx + 11):
        draw.polygon([(sx, cy - 4), (sx - 4, cy + 3), (sx + 4, cy + 3)], outline=color)
        draw.line((sx - 5, cy + 3, sx + 5, cy + 3), fill=color, width=2)


def _draw_stamp(base, cx, cy, result, label):
    """傾いた判決インクスタンプを生成して合成する。"""
    ink, text_col, bg = _VERDICT_STYLE.get(result, (_APRICOT, _APRICOT, "#261E14"))
    stamp = Image.new("RGBA", (248, 138), (0, 0, 0, 0))
    sd = ImageDraw.Draw(stamp)
    sd.rounded_rectangle((6, 6, 241, 131), radius=10, fill=bg, outline=ink, width=4)
    sd.rounded_rectangle((13, 13, 234, 124), radius=6, outline=ink, width=1)
    # 印影らしい微細な縁のかすれ装飾
    for nx, ny in ((34, 6), (188, 6), (62, 130), (212, 130), (6, 48), (240, 92)):
        sd.rectangle((nx, ny, nx + 2, ny + 2), fill=(0, 0, 0, 0))

    hdr = "裁定" if result == "却下" else ("最終判決" if label in ("逆転判決", "控訴棄却") else "判決")
    _text(sd, 124, 28, hdr, size=13, color=ink, bold=True, anchor="mm")
    hw = int(_tw(hdr, 13, True)) // 2 + 10
    sd.line((24, 28, 124 - hw, 28), fill=ink, width=1)
    sd.line((124 + hw, 28, 223, 28), fill=ink, width=1)
    sd.line((22, 42, 225, 42), fill=ink, width=1)

    fsz = 24
    for cand in (50, 42, 35, 28, 24):
        if _tw(result, cand, True) <= 198:
            fsz = cand
            break
    _text(sd, 124, 83, result, size=fsz, color=text_col, bold=True, width=198, anchor="mm")
    angle = -6 if result in ("無罪", "ギリセーフ") else -9
    rot = stamp.rotate(angle, resample=Image.Resampling.BICUBIC, expand=True)
    base.alpha_composite(rot, dest=(cx - rot.width // 2, cy - rot.height // 2))


def _judge_card(view):
    """AIジャッジメインパネル (1065x311) を描画する。"""
    img, draw = _base_card((1065, 311), "#141520", "#2C2B3B", 24)
    item = _clean(view.item)
    label = _clean(view.label) or "本日の相談"
    result = _clean(view.result)
    intermission = label == "相談受付中" and bool(view.music)

    # 左上マストヘッド
    _draw_scales(draw, 41, 39, _APRICOT)
    _text(draw, 66, 39, "AIジャッジ", size=22, color=_APRICOT, bold=True, anchor="lm")
    draw.line((190, 27, 190, 51), fill="#3E3734", width=1)
    lcol = _JUDGE_LABEL_COLOR.get(label, _APRICOT)
    draw.rectangle((204, 30, 209, 48), fill=lcol)
    _text(draw, 218, 39, label, size=17, color=lcol, bold=True, width=260, anchor="lm")

    if intermission:
        # インターミッションの控えめな音響バー装飾
        for i, bh in enumerate((9, 16, 12)):
            bx = 602 + i * 6
            draw.rectangle((bx, 47 - bh, bx + 3, 47), fill="#5CB3A6")
        _text(draw, 716, 39, "募集タイム", size=14, color="#78C7BA", bold=True, anchor="rm")

    draw.line((28, 64, 718, 64), fill=_COPPER, width=1)
    draw.line((28, 68, 718, 68), fill="#262736", width=1)

    # 相談本文 (長文も省略せず収める)
    for seg in (((30, 88), (46, 88)), ((30, 88), (30, 104)), ((714, 282), (698, 282)), ((714, 282), (714, 266))):
        draw.line(seg, fill="#6A5341", width=2)
    if item:
        lines, fsz, step = _fit_lines(item, 646, ((34, 2, 46), (28, 3, 40), (24, 4, 34), (21, 5, 30)))
        y0 = 185 - ((len(lines) - 1) * step) // 2
        for i, line in enumerate(lines):
            _text(draw, 50, y0 + i * step, line, size=fsz, color=_CREAM, bold=True, width=646, anchor="lm")
    else:
        _text(draw, 50, 168, "新しい相談を募集中", size=29, color=_CREAM, bold=True, anchor="lm")
        sub = "音楽のあとに次の審理へ進みます" if intermission else "次の案件を受け付けています"
        _text(draw, 50, 210, sub, size=17, color=_SUBTEXT, anchor="lm")

    # 右カラム: 判決スタンプ専用エリア (本文と絶対に重ならない構造)
    draw.line((738, 22, 738, 289), fill="#2D2C3C", width=1)
    draw.line((742, 22, 742, 289), fill="#20202D", width=1)
    draw.rounded_rectangle((758, 20, 1043, 291), radius=14, fill="#0E1019", outline="#252636", width=1)
    cx, cy = 900, 155
    draw.ellipse((cx - 76, cy - 76, cx + 76, cy + 76), outline="#1B1D2C", width=1)
    for tx, ty, dx, dy in ((770, 32, 9, 9), (1031, 32, -9, 9), (770, 279, 9, -9), (1031, 279, -9, -9)):
        draw.line((tx, ty, tx + dx, ty), fill="#3E3632", width=1)
        draw.line((tx, ty, tx, ty + dy), fill="#3E3632", width=1)

    if result:
        _draw_stamp(img, cx, cy, result, label)
    else:
        is_open = label == "相談受付中"
        ring_col = "#5CB3A6" if is_open else _COPPER
        main_col = "#79D2C4" if is_open else _APRICOT
        sc = cy - 12
        draw.ellipse((cx - 64, sc - 64, cx + 64, sc + 64), outline=ring_col, width=2)
        draw.ellipse((cx - 56, sc - 56, cx + 56, sc + 56), outline="#2B2E3E", width=1)
        for p0, p1 in (((cx, sc - 70), (cx, sc - 62)), ((cx, sc + 62), (cx, sc + 70)),
                       ((cx - 70, sc), (cx - 62, sc)), ((cx + 62, sc), (cx + 70, sc))):
            draw.line((p0, p1), fill=ring_col, width=2)
        _text(draw, cx, sc, "受付中" if is_open else "審議中", size=28, color=main_col, bold=True, anchor="mm")
        foot = "BGM中も相談受付" if intermission else ("チャットで募集中" if is_open else ("控訴内容を審理中" if label == "控訴審" else "裁定を検討中"))
        _text(draw, cx, 244, foot, size=14, color=_SUBTEXT, anchor="mm")

    return _round_card(img, 24)


def show_card(view):
    """現在の番組状態に応じたメインパネル (1065x311 RGBA) を返す。"""
    if _clean(view.kind).lower() == "judge":
        return _judge_card(view)
    return _tier_card(view)


def listener_note(view):
    img, draw = _base_card((460, 166), "#151621", "#2E2D3D", 18)
    if view.kind == "tier":
        question = view.question.strip()
        if question:
            _header_bar(draw, 20, 28, "レイからの質問", _APRICOT, 440)
            lines, size, step = _fit_lines(question, 420, ((23, 2, 32), (20, 3, 30)))
            y0 = 102 - (len(lines) - 1) * step // 2
            for i, line in enumerate(lines):
                _text(draw, 20, y0 + i * step, line, size=size, color=_CREAM, bold=True, width=420, anchor="lm")
        else:
            _header_bar(draw, 20, 28, "いまの基準", _APRICOT, 440)
            rule = view.rule.strip() or "いまの気分でざっくり判定"
            lines, size, step = _fit_lines(rule, 420, ((22, 1, 26), (19, 2, 24)))
            y0 = 70 if len(lines) == 1 else 64
            for i, line in enumerate(lines):
                _text(draw, 20, y0 + i * step, line, size=size, color=_CREAM, bold=True, width=420, anchor="lm")
            h1, h2 = (108, 136) if len(lines) == 1 else (118, 142)
            _text(draw, 20, h1, "例：それは絶対S ／ 〇〇も入れて", size=18, color=_SUBTEXT, bold=False, width=420, anchor="lm")
            hint = "判決がほしいときは「相談：」から" if view.accepting_cases else "今夜の新規相談は受付終了。雑談は歓迎！"
            _text(draw, 20, h2, hint, size=18, color=_APRICOT, bold=False, width=420, anchor="lm")
    elif view.kind == "judge":
        if view.label == "視聴者の相談" and view.result:
            _header_bar(draw, 20, 28, "控訴できます", _APRICOT, 440)
            _text(draw, 20, 72, "送った本人は1回だけ控訴OK", size=20, color=_CREAM, bold=True, width=420, anchor="lm")
            _text(draw, 20, 108, "判決から2分以内に「控訴：」で送ってね", size=18, color=_SUBTEXT, bold=False, width=420, anchor="lm")
            _text(draw, 20, 136, "「控訴：昨日は疲れてた」", size=18, color=_APRICOT, bold=False, width=420, anchor="lm")
        elif view.label in ("控訴棄却", "逆転判決"):
            _header_bar(draw, 20, 28, "判決確定", _COPPER, 440)
            _text(draw, 20, 78, "これで最終確定・控訴はここまで", size=21, color=_CREAM, bold=True, width=420, anchor="lm")
            _text(draw, 20, 118, "潔く受け止めて、次の相談もぜひどうぞ", size=18, color=_SUBTEXT, bold=False, width=420, anchor="lm")
        else:
            _header_bar(draw, 20, 28, "相談を送るには", _APRICOT, 440)
            _text(draw, 20, 72, "頭に 相談： をつけてチャットへ", size=20, color=_CREAM, bold=True, width=420, anchor="lm")
            _text(draw, 20, 108, "日常の小さなモヤモヤをレイが判定します", size=18, color=_SUBTEXT, bold=False, width=420, anchor="lm")
            _text(draw, 20, 136, "「相談：深夜のラーメンはアリ？」", size=18, color=_APRICOT, bold=False, width=420, anchor="lm")
    else:
        _header_bar(draw, 20, 28, "リスナーメモ", _APRICOT, 440)
        _text(draw, 20, 78, "チャットはいつでも気軽にどうぞ", size=20, color=_CREAM, bold=True, width=420, anchor="lm")
        _text(draw, 20, 118, "感想やツッコミ、リクエストも待ってます", size=18, color=_SUBTEXT, bold=False, width=420, anchor="lm")
    return _round_card(img, 18)


def _ease_out_cubic(t):
    t = max(0.0, min(1.0, t))
    return 1.0 - (1.0 - t) ** 3


def _stamp_transform(progress):
    """1.32 -> 0.96 -> 1.00 の端正な押印イージングを返す。"""
    t = max(0.0, min(1.0, float(progress)))
    if t >= 1.0:
        return 1.0, 1.0
    alpha = _ease_out_cubic(min(1.0, t / 0.45))
    if t < 0.72:
        u = _ease_out_cubic(t / 0.72)
        scale = 1.32 + (0.96 - 1.32) * u
    else:
        u = _ease_out_cubic((t - 0.72) / 0.28)
        scale = 0.96 + (1.00 - 0.96) * u
    return scale, alpha
