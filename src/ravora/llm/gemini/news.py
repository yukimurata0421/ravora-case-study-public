"""既に放送審査を通った原稿だけを使う。候補の失敗時に生成し直さない。"""
from ravora.news_policy import checked_chapters


def missing(*_):
    raise LookupError('UNPREPARED_FEATURE')


def original(article, bank):
    from ravora.japanese_news_desk import _paragraphs
    from ravora.japanese_news_edit import revise
    from ravora.japanese_news_radio import reports, saved, restrained
    if restrained(article):
        return ()
    facts = reports(article, revise(article, _paragraphs(article, missing, bank)))
    record = saved(bank, article, facts)
    return checked_chapters(article, record[0]) if record else ()
