"""本人が音声で指定した記事の対象語。検索の可否は呼び出し側で先に判断する。"""

from dataclasses import dataclass
from functools import lru_cache
import logging
import re


_DISCOURSE = frozenset(
    'あの えーと えっと 何か ちょっと これ それ あれ 事 物 とき 時 所 ところ 僕 私 自分 何 今 '
    'こと もの よう ため うち ほう 方 話 件 分 さっき ごめん こないだ そもそも きのう おととい '
    '前 あと 今回 さきほど 先ほど 一番 どれ タイトル 見出し 要約 一覧 まとめ'.split()
)


@lru_cache(maxsize=1)
def _dictionary():
    try:
        from sudachipy import Dictionary

        return Dictionary(dict='core')
    except (ImportError, OSError, RuntimeError, ValueError):
        logging.getLogger(__name__).warning('SPOKEN_ARTICLE_DICTIONARY_UNAVAILABLE')
        return None


def prepare_dictionary():
    """初回の照会で辞書を開く待ちを防ぐ。会話の本文や候補は必要ない。"""
    return _dictionary() is not None


@dataclass(frozen=True)
class ArticleSubject:
    terms: tuple[str, ...]
    groups: tuple[tuple[str, ...], ...]

    def matches(self, excerpt):
        # 一つの見出しと抽出範囲だけで判定。他の行・媒体名では補完しない。
        return any(all(part in excerpt for part in group) for group in self.groups)

    def leads(self, title):
        # 「新幹線」と「北海道新幹線」が同点なら、題名の先頭で一致する方を優先。
        return title.startswith(self.terms[:len(self.groups)])


def subject(text, original, excluded, cues):
    """正規化済みの日本語を扱う。辞書だけを共有し、発話・解析結果は保持しない。"""
    if not re.search(r'[ぁ-んァ-ヺ一-龯]', text):
        return None
    dictionary = _dictionary()
    if dictionary is None:
        return None
    try:
        tokenizer = dictionary.tokenizer()
        tokens = tokenizer.tokenize(text)
        return _select(tokens, tokenizer, text, original, excluded, cues)
    except (RuntimeError, ValueError, OSError):
        logging.getLogger(__name__).warning('SPOKEN_ARTICLE_TOKENIZATION_UNAVAILABLE')
        return None


def _spellings(phrase, tokenizer):
    """辞書が同語と判定したかな表記だけを追加する。別名を推測しない。"""
    if not re.fullmatch(r'[ぁ-んァ-ヶー]{3,32}', phrase):
        return
    normalized = tuple(t.normalized_form() for t in tokenizer.tokenize(phrase))
    candidates = [phrase.replace('ー', '')]
    for start, end, delta in (('ぁ', 'ん', 96), ('ァ', 'ヶ', -96)):
        candidates.append(''.join(chr(ord(s)+delta) if start <= s <= end else s for s in phrase))
    for candidate in candidates:
        if (candidate != phrase and len(candidate) >= 3
                and normalized == tuple(t.normalized_form() for t in tokenizer.tokenize(candidate))):
            yield candidate


def _select(tokens, tokenizer, text, original, excluded, cues):
    phrases = {s: (s,) for s in re.findall(r'[「『]([^「」『』]{2,32})[」』]', text)}
    phrase, parts, link = '', [], ''
    for token in tokens:
        word = token.surface()
        kind, detail = token.part_of_speech()[:2]
        if word == 'の' and phrase and not link:
            link = word
            continue
        noun = kind == '名詞' and detail != '数詞'
        suffix = phrase and not link and kind == '接尾辞' and detail == '名詞的'
        # 「ラジオ放送」と「ラジオの放送」を区別。放送を指定するだけなら対象にしない。
        compound = phrase and not link and word in {'放送', '番組'}
        if compound or ((noun or suffix) and word not in excluded and word not in _DISCOURSE
                        and not any(re.fullmatch(cue, word, re.I) for cue in cues)):
            phrase += link + word
            # 「東京都庁」等は要素のすべてが同じ資料にある場合に限って分割も許す。
            units = [t.surface() for t in token.split('A')] if noun else []
            parts.extend(units if len(units) > 1 and all(len(u) >= 2 for u in units) else [word])
            link = ''
        else:
            if 2 <= len(phrase) <= 32:
                phrases[phrase] = tuple(parts)
            phrase, parts, link = '', [], ''
    if 2 <= len(phrase) <= 32:
        phrases[phrase] = tuple(parts)
    if not phrases:
        return None
    for name in tuple(phrases):
        if len(phrases) >= 6:
            break
        for variant in _spellings(name, tokenizer):
            phrases.setdefault(variant, (variant,))
    # 検索の候補は最大6語のまま。読み上げと原稿の双方で同じ条件を使う。
    fragments = [part for group in phrases.values() for part in group if len(part) >= 2]
    terms = tuple(dict.fromkeys((*phrases, *original, *fragments)))[:6]
    return ArticleSubject(terms, tuple(phrases.values())[:6])
