"""視聴者自身の発言を優先して、返信で使う言語を選ぶ。"""

import re
import unicodedata

_CHAT_DECORATIONS = re.compile(r'https?://\S+|www\.\S+|(?<!\w)@[\w.-]+|:[\w+-]+:', re.IGNORECASE)
_QUOTATION = re.compile(r'「[^」]*」|『[^』]*』|“[^”]*”|"[^"]*"')
_JAPANESE = re.compile(r'[ぁ-ゖァ-ヺ々〆〇\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U0002fa1f]')
_LATIN_WORD = re.compile(r"[A-Za-z]+(?:['’][A-Za-z]+)*")
_LATIN_PHRASE = re.compile(r'[A-Za-z]\s+[A-Za-z]')


def youtube_reply_language(comment, fallback):
    """Choose between the two live voices using the commenter's own words."""
    text = _CHAT_DECORATIONS.sub(' ', unicodedata.normalize('NFKC', comment))
    surrounding = _QUOTATION.sub(' ', text)
    if surrounding != text and (
        _JAPANESE.search(surrounding) or len(_LATIN_WORD.findall(surrounding)) >= 2
    ):
        text = surrounding
    japanese = len(_JAPANESE.findall(text))
    words = _LATIN_WORD.findall(text)
    if not japanese:
        from ravora.twitch_banter import romanized_praise

        if romanized_praise(text):
            return fallback
        return 'en' if words else fallback
    # Count Latin words rather than letters so a product name does not outweigh Japanese prose.
    if len(words) >= japanese and _LATIN_PHRASE.search(text):
        return 'en'
    return 'ja'
