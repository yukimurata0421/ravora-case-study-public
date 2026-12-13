"""Report Japanese news coverage using the local bank and optional voice timings."""
import argparse
from datetime import datetime, time as daytime
import json
from pathlib import Path
import sys

from ravora.japanese_announcements import JST

MIN_MINUTES = 90


class Uncached(Exception):
    pass


def readiness(minutes):
    return ('sufficient' if minutes >= 110 else 'ready' if minutes >= 100 else
            'top_up' if minutes >= 90 else 'short')


def spoken_minutes(bank, slot, *, measured=None, breakdown=None):
    from prepare_japanese_news import duration_key
    from ravora.article_reading import speech_parts
    from ravora.settings import ProviderSettings
    max_chunks = ProviderSettings().max_chunks
    measured = measured or {}
    verified = counted = total = 0
    from ravora.conversation_series import estimated_seconds
    from ravora.japanese_news_desk import paragraphs, Desk
    from ravora.article_reading import EditionHeld

    def refuse(*_):
        raise Uncached
    seconds, stories, missing = 0.0, dict(news=0, trend=0, deep=0), 0
    for article in Desk(bank, slot, slot).edition(slot):
        kind = 'deep' if article.planned_minutes else 'short'
        try:
            lines = [line.text for chapter in paragraphs(article, refuse, bank) for line in chapter]
        except (Uncached, EditionHeld):
            missing += 1
            continue
        for line in lines:
            for text in speech_parts(line,'ja',max_chunks=max_chunks):
                total += 1
                duration = measured.get(duration_key(slot, text)) if measured else None
                if type(duration) in (int,float) and 0 < duration <= 25:
                    verified += duration
                    counted += 1
                    seconds += duration
                else:
                    seconds += estimated_seconds([text], 'ja')
        stories['deep' if kind == 'deep' else 'trend' if article.trend_observation else 'news'] += 1
    if breakdown is not None:
        breakdown.update(measured_minutes=round(verified/60, 1), estimated_minutes=round((seconds-verified)/60, 1),
                         measured_chunks=counted, total_chunks=total, level=readiness(seconds/60))
    return round(seconds/60, 1), stories, missing


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--hour', type=int, default=19)
    p.add_argument('--state', type=Path, required=True)
    p.add_argument('--date', type=lambda v: datetime.strptime(v, '%Y-%m-%d').date(), help='Slot date in Japan')
    p.add_argument('--account-db', type=Path, help='Timing ledger used at preparation, defaults to conversation.sqlite3 under --state')
    p.add_argument('--min-minutes', type=float, default=MIN_MINUTES)
    args = p.parse_args()
    from ravora.japanese_news_bank import Bank

    slot = int(datetime.combine(args.date or datetime.now(JST).date(), daytime(args.hour), JST).timestamp())
    if not (args.state/'ja-news-bank.sqlite3').is_file():
        p.error('No prepared news bank under --state')
    account = args.account_db or args.state/'conversation.sqlite3'
    from ravora.conversation import MemoryStore
    from prepare_japanese_news import measured_chunks
    timing = {}
    try:
        measured = measured_chunks(MemoryStore.existing(account),slot)
    except Exception as exc:
        measured = {}
        timing['unavailable'] = type(exc).__name__
    minutes, stories, missing = spoken_minutes(Bank(args.state/'ja-news-bank.sqlite3'), slot,
                                              measured=measured, breakdown=timing)
    problems = []
    if minutes < args.min_minutes:
        problems.append('short_of_material')
    # Report optional expression coverage separately from material and voice readiness.
    emotions = {}
    if args.hour == 19:
        try:
            from ravora.conversation import MemoryStore
            from ravora.ray_emotion import prepared_scores
            scores = prepared_scores(MemoryStore.existing(account), slot)
            emotions = dict(prepared=sum(v is not None for v in scores.values()),
                            unavailable=sum(v is None for v in scores.values()))
        except Exception as exc:
            emotions = dict(error=type(exc).__name__)
    print('JA_SLOT_READY ' + json.dumps(dict(slot=slot, minutes=minutes, stories=stories,
                                             expressions=emotions, timing=timing,
                                             unreadable_from_cache=missing, problems=problems), ensure_ascii=False))
    return 1 if problems else 0


if __name__ == '__main__':
    sys.exit(main())
