"""Recheck prepared feature lines without making a request."""
from ravora.article_reading import EditionHeld
from ravora.japanese_news_desk import paragraphs

def missing(*_):
    raise LookupError('MISSING_NEWS_REQUEST')

def feature_lines(article, ask, *, luna=False, bank=None):
    """追加編集は読み込まず、当時の特集昇格条件を満たすか実際の章で確認する。"""
    from ravora.luna_news import delivery
    from ravora.news_policy import checked_chapters
    try:
        chapters = list(paragraphs(article, ask, bank))
        if luna and not getattr(bank,'luna_only',False):
            chapters = list(checked_chapters(article, delivery(article,chapters)))
    except EditionHeld:
        return []
    lines = [l for c in chapters for l in c]
    kinds = {l.check.split('/')[1] for l in lines}
    names = {l.check.split('/')[2].split('-')[0] for l in lines}
    return lines if (len(chapters) >= 3 and {'what','ray'} <= names and
                     {'report','view'} <= kinds) else []
