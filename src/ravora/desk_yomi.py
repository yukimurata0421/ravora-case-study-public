"""本人用の合成片から口形推定用のモーラ列を得る。発話本文や読みは保存しない。"""

import re
import unicodedata

from ravora import spoken_article


_KATAKANA = {i: i + 96 for i in range(ord('ぁ'), ord('ゖ') + 1)}
_SINGLE = {
    kana: mora
    for row, sounds in (
        ('アイウエオ', 'a i u e o'), ('カキクケコ', 'ka ki ku ke ko'), ('サシスセソ', 'sa shi su se so'),
        ('タチツテト', 'ta chi tsu te to'), ('ナニヌネノ', 'na ni nu ne no'), ('ハヒフヘホ', 'ha hi fu he ho'),
        ('マミムメモ', 'ma mi mu me mo'), ('ヤユヨ', 'ya yu yo'), ('ラリルレロ', 'ra ri ru re ro'),
        ('ワヲンッ', 'wa o N Q'), ('ガギグゲゴ', 'ga gi gu ge go'), ('ザジズゼゾ', 'za ji zu ze zo'),
        ('ダヂヅデド', 'da ji zu de do'), ('バビブベボ', 'ba bi bu be bo'), ('パピプペポ', 'pa pi pu pe po'),
        ('ヴァィゥェォ', 'vu a i u e o'),
    )
    for kana, mora in zip(row, sounds.split(), strict=True)
}
_PAIR = {
    base + small: stem + vowel
    for base, stem in zip('キギシジチヂニヒビピミリ', 'ky gy sh j ch j ny hy by py my ry'.split(), strict=True)
    for small, vowel in zip('ャュョェ', 'auoe', strict=True)
}
_PAIR.update({
    'イェ': 'ye', 'ウィ': 'wi', 'ウェ': 'we', 'ウォ': 'wo',
    'ティ': 'ti', 'ディ': 'di', 'トゥ': 'tu', 'ドゥ': 'du', 'テュ': 'tyu', 'デュ': 'dyu',
    'ツァ': 'tsa', 'ツィ': 'tsi', 'ツェ': 'tse', 'ツォ': 'tso',
    'ファ': 'fa', 'フィ': 'fi', 'フェ': 'fe', 'フォ': 'fo', 'フュ': 'fyu',
    'ヴァ': 'va', 'ヴィ': 'vi', 'ヴェ': 've', 'ヴォ': 'vo', 'ヴュ': 'vyu',
    'クァ': 'kwa', 'グァ': 'gwa', 'スィ': 'si', 'ズィ': 'zi',
})
_PAUSE = '、。,.!?;:・…'
_QUOTES = '「」『』【】()〈〉《》“”‘’"'


def _reading(text):
    # 既存の辞書だけを共有し、分かち書きの状態は合成片ごとに持つ。
    try:
        dictionary = spoken_article._dictionary()
        if dictionary is None:
            return text
        result = []
        for token in dictionary.tokenizer().tokenize(text):
            word = token.surface()
            if word.isspace() or all(ch in _PAUSE + _QUOTES for ch in word):
                result.append(word)
            elif token.part_of_speech()[0] == '助詞' and word in ('は', 'へ', 'を'):
                result.append({'は': 'ワ', 'へ': 'エ', 'を': 'オ'}[word])
            elif word in ('こんにちは', 'こんばんは'):
                result.append(word[:-1] + 'ワ')
            elif re.fullmatch(r'[ぁ-ゖァ-ヶー]+', word):
                result.append(word)
            elif not word.isalnum() or (token.is_oov() and not re.fullmatch(r'[一二三四五六七八九十]', word)):
                # 記号の仮読み「キゴウ」や未知の人名で後続の閉唇位置までずらさない。
                # 助数詞を伴う「一つ」の「一」も未知語扱いになるため、一字の漢数字は残す。
                return ''
            else:
                result.append(token.reading_form())
        return ''.join(result)
    except (ImportError, OSError, RuntimeError, ValueError):
        return text


def morae(text: str) -> list[str]:
    """読みを推定できない片は空列を返し、波形のみの制御に任せる。"""
    kana = _reading(unicodedata.normalize('NFKC', text)).translate(_KATAKANA)
    result = []
    i = 0
    while i < len(kana):
        ch = kana[i]
        pair = kana[i:i+2]
        i += 1
        if ch.isspace() or ch in _QUOTES:
            continue
        if ch in _PAUSE:
            if result and result[-1] != 'pau':
                result.append('pau')
        elif ch == 'ー':
            if not result or result[-1] in ('Q', 'pau'):
                return []
            result.append(result[-1][-1])
        elif pair in _PAIR:
            result.append(_PAIR[pair])
            i += 1
        elif ch in _SINGLE:
            result.append(_SINGLE[ch])
        else:
            return []
    if result and result[-1] == 'pau':
        result.pop()
    return result


def part_morae(text: str) -> list[str]:
    """Irodori が各リクエストに適用する数え方と文末の補正を反映する。"""
    try:
        from ravora.irodori_protocol import phrases
        from ravora.irodori_voice import spoken_line

        return morae(''.join(spoken_line(piece) for piece in phrases(text)))
    except Exception:
        # 入力上限超過・辞書の異常などで音声の送出を止めない。
        return []
