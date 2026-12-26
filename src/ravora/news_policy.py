"""Local editorial checks for news sources, saved scripts and on-air copy."""
from functools import lru_cache
import re
import unicodedata

from ravora.article_reading import EditionHeld
from ravora.public_privacy import contact_details

# 投票 alone includes music and sports polls. Require civic context.
_POLITICS = re.compile(
    r'政治|政局|政権|政府|閣議|内閣|首相|総理大臣|官邸|大統領|国家主席|閣僚|大臣|官房長官|'
    r'国会(?!図書館)|本会議|不信任案|非核三原則|安保[三3]文書|衆議院|参議院|衆院|参院|議員|議会|'
    r'政党|与党|野党|党首|党大会|連立政権|連立与党|党幹部|幹事長|総裁選|自民|公明党|立憲民主|'
    r'国民民主|日本維新|維新の会|与野党|党間協議|両党|党の協力|党が協力|共産党|れいわ新選組|参政党|社民党|民主党|共和党|自公連立|'
    r'選挙|衆参選|知事選|市長選|町長選|村長選|区長選|首長選|[都道府県市区町村]議選|'
    r'都知事|道知事|府知事|県知事|市長|町長|村長|区長|選管|公約|投開票|開票速報|期日前投票|有権者|'
    r'国民投票|住民投票|国民審査|選対|出馬表明|支持率|議席|落選運動|立候補|政令|政策|法案|法改正|改憲|憲法|予算案|増税|減税|'
    r'外交|外相|防衛相|首脳|大使館|外務省|防衛省|安全保障|安保理|日米安保|条約|領土問題|'
    r'経済制裁|関税交渉|軍事|武力衝突|停戦|戦争|侵攻|空爆|核兵器|弾道ミサイル|国連総会')
_ENGLISH = re.compile(
    r'(?<![a-z])(?:politic(?:s|al|ians?)|elections?|elected|parliament(?:ary)?|senat(?:e|ors?)|'
    r'congress(?:ional)?|white house|prime minister|government|presidential|us president|'
    r'ballots?|referendum|diploma(?:cy|tic)|foreign policy|national security|ceasefire|invasion|war)(?![a-z])', re.I)


def political(text):
    value = unicodedata.normalize('NFKC', text)
    value = ''.join(c for c in value if unicodedata.category(c) != 'Cf')
    return bool(_POLITICS.search(''.join(value.split())) or _ENGLISH.search(' '.join(value.split())))


@lru_cache(maxsize=128)
def excluded(article):
    edition = article.edition
    # Inspect all credited reports, including the bodies of supplemental sources.
    fields = [edition.title, edition.subject, edition.match, article.trend, *article.sentences]
    for title, body, _, publisher in article.source_sections:
        fields.extend((title, body, publisher))
    return any(political(value) for value in fields if value) or contact_details(edition.title)


def checked_chapters(article, chapters):
    # Hold the entire item before the first paragraph can be voiced or displayed.
    if excluded(article):
        raise EditionHeld(article)
    material = tuple(tuple(chapter) for chapter in chapters if chapter)
    for chapter in material:
        for line in chapter:
            check_line(article, line)
    return material


def check_line(article, line):
    for field in (line.text, line.desk_note, line.question):
        if field and (political(field) or contact_details(field)):
            raise EditionHeld(article)
