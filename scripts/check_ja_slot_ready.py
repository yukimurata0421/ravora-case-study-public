"""Report Japanese news coverage using the local bank and optional voice timings."""
import argparse
from datetime import datetime, time as daytime
import json
from pathlib import Path
import sys
import tomllib
import time

from ravora.japanese_announcements import JST

MIN_MINUTES = 90


class Uncached(Exception):
    pass


def readiness(minutes):
    return ('sufficient' if minutes >= 110 else 'ready' if minutes >= 100 else
            'top_up' if minutes >= 90 else 'short')


def spoken_minutes(bank, slot, *, measured=None, breakdown=None, mixed=False):
    from collections import deque
    from prepare_japanese_news import duration_key
    from ravora.article_reading import speech_parts
    from ravora.settings import ProviderSettings
    max_chunks = ProviderSettings().max_chunks
    measured = measured or {}
    verified = counted = total = 0
    from ravora.conversation_series import estimated_seconds
    from ravora.japanese_news_desk import paragraphs, reading_chapters, Desk
    from ravora.japanese_news_quality import exchange_line
    from ravora.article_reading import EditionHeld
    if mixed:
        from ravora import news_policy
        from ravora.world_topics import Options, recorded_trend_feature
        opts = Options('ja', 'JP', 'JP', 0, '')

    def refuse(*_):
        raise Uncached
    seconds, stories, missing = 0.0, dict(news=0, trend=0, deep=0), 0
    optional = 0.
    topics = set()
    features = []
    # 実際の順番はコメント等で変わる。準備時は保管庫の掲載順で直近の発話を近似する。
    recent = deque(maxlen=20) if mixed and getattr(bank,'luna_only',False) is True else None
    for article in Desk(bank, slot, slot).edition(slot):
        if mixed and (article.topic_key in topics or news_policy.excluded(article)
                      or not recorded_trend_feature(article.citation(0), opts)):
            continue
        kind = 'deep' if article.planned_minutes else 'short'
        try:
            chapters = paragraphs(article, refuse, bank)
            if recent is not None and article.discovery == 'yahoo_jp_news':
                chapters = reading_chapters(article,chapters,recent,luna=True)
            lines = [line for chapter in chapters for line in chapter]
            if recent is not None:
                if not lines:
                    raise EditionHeld(article)
                recent.extend(line.text for line in lines)
        except (Uncached, EditionHeld):
            missing += 1
            continue
        if mixed:
            topics.add(article.topic_key)
        start = seconds
        unmeasured = total - counted
        for line in lines:
            for text in speech_parts(line.text,'ja',max_chunks=max_chunks):
                duration = measured.get(duration_key(slot, text))
                valid = type(duration) in (int,float) and 0 < duration <= 25
                if not valid:
                    duration = estimated_seconds([text], 'ja')
                # 問いと自己回答は参加状況によって省く。50分の準備量には加えない。
                if mixed and exchange_line(line):
                    optional += duration
                    continue
                total += 1
                seconds += duration
                if valid:
                    verified += duration
                    counted += 1
        stories['deep' if kind == 'deep' else 'trend' if article.trend_observation else 'news'] += 1
        if mixed and kind == 'deep':
            # 特集の予約数や上限の分数から、5分以上話せるとは判断できない。
            features.append(dict(body_seconds=int(seconds-start), estimated_chunks=total-counted-unmeasured))
    if breakdown is not None:
        breakdown.update(measured_minutes=round(verified/60, 1), estimated_minutes=round((seconds-verified)/60, 1),
                         measured_chunks=counted, total_chunks=total, level=readiness(seconds/60))
        if mixed:
            breakdown['optional_exchange_minutes'] = round(optional/60, 1)
            breakdown['planned_features'] = features
    # 原稿不足を四捨五入で充足扱いにしない。
    return (int(seconds/6)/10 if mixed else round(seconds/60, 1)), stories, missing


def prepared_bank(state, release, config, slot, hour, *, report=None, account=None):
    """実際の起動版が読む保管庫を選ぶ。Lunaの確認ではDBを新規作成しない。"""
    from ravora.japanese_news_bank import Bank
    from ravora.luna_program import JapaneseProgram, selected
    from ravora.twitch_schedule import Slot
    window = Slot(slot,'ja-19') if hour == 19 else None
    policy = selected(config,window,release)
    if policy is None:
        path = state / 'ja-news-bank.sqlite3'
        if not path.is_file():
            raise FileNotFoundError('No prepared bank')
        return Bank(path)
    program = JapaneseProgram.open(state,window,policy,account=account or release/'state/conversation.sqlite3',readonly=True)
    if report is not None:
        from ravora.luna_budget import status
        with program.store.connect() as db:
            report.update(generation='luna', luna_budget=status(db,policy.limits,time.time()))
    return program.store.news_bank(window)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--config', type=Path, help='Studio TOML, defaults to studio.toml if present')
    p.add_argument('--hour', type=int, default=19)
    p.add_argument('--state', type=Path, required=True)
    p.add_argument('--date', type=lambda v: datetime.strptime(v, '%Y-%m-%d').date(), help='Slot date in Japan')
    p.add_argument('--account-db', type=Path, help='Timing ledger used at preparation, defaults to conversation.sqlite3 under --state')
    p.add_argument('--min-minutes', type=float)
    args = p.parse_args()
    from ravora.japanese_news_bank import Bank

    slot = int(datetime.combine(args.date or datetime.now(JST).date(), daytime(args.hour), JST).timestamp())
    from ravora.desk_show import NEWS_MINUTES, JUDGE_MINUTES, program_mode
    config_path = args.config or Path('studio.toml')
    config = tomllib.loads(config_path.read_text()) if args.config or config_path.is_file() else {}
    mode = program_mode(config) if args.hour == 19 else None
    report = dict(slot=slot)
    problems = []
    if mode:
        from ravora.desk_catalog import catalog
        from ravora.desk_bank import DB_NAME
        from ravora.database import Connection
        import sqlite3
        themes = [t.data for t in catalog() if t.kind == 'tier']
        cases = len({t.title for t in catalog() if t.kind == 'judge'})
        try:
            with Connection(args.state/DB_NAME, readonly=True, timeout=.2) as db:
                ready, = db.execute('SELECT count(*) FROM topics WHERE calculated=?', (slot,)).fetchone()
                hot, = db.execute('SELECT count(*) FROM signals WHERE slot=? AND expires>?', (slot,slot)).fetchone()
        except sqlite3.Error:
            ready, hot = 0, 0
        if mode in ('hybrid','judge') and cases < (144 if mode == 'judge' else 8):
            problems.append('short_of_cases')
        if mode != 'judge' and (len(themes) < (5 if mode in ('tier','news_tier') else 4)
                                or any(len({x[0] for x in items}) != 10 for _, _, items in themes)):
            problems.append('short_of_themes')
        report.update(program=mode, cases=cases, themes=len(themes), prepared=ready, active_signals=hot)
        if mode != 'news_tier':
            print('JA_SLOT_READY ' + json.dumps(dict(**report, problems=problems)))
            return 1 if problems else 0
        from ravora.twitch_schedule import DURATION
        report.update(news_target=NEWS_MINUTES, tier_minutes=DURATION//60-NEWS_MINUTES-JUDGE_MINUTES,
                      viewer_judge_minutes=JUDGE_MINUTES)
        if not (config['twitch_live'].get('conversation_series') and config.get('world_topics', {}).get('enabled')
                and config['world_topics'].get('article_reading')):
            problems.append('news_disabled')
    if not mode and not (args.state/'ja-news-bank.sqlite3').is_file():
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
    try:
        bank = prepared_bank(args.state, config_path.resolve().parent, config, slot, args.hour,
                             report=report, account=account)
        minutes, stories, missing = spoken_minutes(bank, slot, measured=measured, breakdown=timing,
                                                   mixed=mode == 'news_tier')
    except Exception as exc:
        problems.append('news_bank_unavailable')
        print('JA_SLOT_READY ' + json.dumps(dict(**report, problems=problems, reason=type(exc).__name__)))
        return 1
    minimum = args.min_minutes if args.min_minutes is not None else (NEWS_MINUTES if mode else MIN_MINUTES)
    if mode:
        timing['level'] = 'ready' if minutes >= minimum else 'short'
    if minutes < minimum:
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
    print('JA_SLOT_READY ' + json.dumps(dict(**report, minutes=minutes, stories=stories,
                                             expressions=emotions, timing=timing,
                                             unreadable_from_cache=missing, problems=problems), ensure_ascii=False))
    return 1 if problems else 0


if __name__ == '__main__':
    sys.exit(main())
