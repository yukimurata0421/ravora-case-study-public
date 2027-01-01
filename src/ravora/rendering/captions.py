"""Caption pagination and fonts for the portable studio."""

from dataclasses import dataclass
from functools import lru_cache
from itertools import islice
from pathlib import Path
import re

from PIL import ImageFont

ROOT = Path(__file__).resolve().parents[1] / 'web/live'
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
