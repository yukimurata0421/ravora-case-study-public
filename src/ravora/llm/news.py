"""既存の日本語特集を保ったまま、枠と原文が一致する審査済み候補を一括で選択する。"""
from dataclasses import replace
from datetime import datetime
import json
import logging
from pathlib import Path
import time

from ravora.gemini_budget import JST
from ravora.japanese_news_bank import article_json
from ravora.japanese_news_evidence import ALLOCATION, broadcast_at
from ravora.llm.gemini.news import missing, original
from ravora.llm.jev import features as judge_api
from ravora.news_policy import excluded
from ravora.twitch_schedule import Slot, slots_on

LOG = logging.getLogger(__name__)
ROOT = Path.cwd()
POLICY = dict(language='ja', hour=19, program='news_tier', allow_public_articles=True,
              feature='luna_fast', fallback='gemini', judge='jev-1.16.0')
DECISIONS = """CREATE TABLE IF NOT EXISTS feature_decisions(
    source TEXT PRIMARY KEY, slot INTEGER NOT NULL, status TEXT NOT NULL,
    choice TEXT, audit TEXT, reason TEXT)"""


def enabled(root, path):
    config = root/'news-feature.json'
    return (config.is_file() and path.name == 'ja-news-bank.sqlite3'
            and path.resolve(strict=True) == (root/'state'/path.name).resolve(strict=True)
            and json.loads(config.read_bytes()) == POLICY)


def window_for(article):
    stamp = broadcast_at(article)
    if not stamp or not article.source_revision or ALLOCATION not in article.retrieval:
        return None
    moment = datetime.fromisoformat(stamp)
    slot = Slot(int(moment.timestamp()), 'ja-19')
    if (moment.tzinfo != JST or moment.hour != 19 or slot not in slots_on(moment.date())
            or len(article.source_sections) < 2 or article.expires <= slot.start or excluded(article)):
        return None
    return slot


def source_id(article):
    return judge_api.digest(json.loads(article_json(article)))


def select(article, bank, fallback, *, root=ROOT):
    """一切送信しない。根拠、精算、審査、原稿のどれかが欠けたら元の全文を使う。"""
    if not article.planned_minutes or not fallback or getattr(bank, 'luna_only', False) is True:
        return fallback
    try:
        if not enabled(root, bank.path):
            return fallback
        window = window_for(article)
        if window is None or time.time() >= article.expires:
            return fallback
        from ravora.llm.openai.features import account, FeatureBank, chapters
        store = account(bank.path.with_name('conversation.sqlite3'), readonly=True)
        overlay = FeatureBank(store, window)
        source = source_id(article)
        with overlay.connect(timeout=.15) as db:
            row = db.execute("""SELECT choice,audit FROM feature_decisions
                 WHERE source=? AND slot=? AND status='ready'""", (source, window.start)).fetchone()
        if not row:
            return fallback
        planned = replace(article, speech_plan=row[0])
        result, lines = chapters(overlay, planned, missing)
        if judge_api.confirmed(store, window.start, judge_api.audit(planned, lines), json.loads(row[1])):
            LOG.info('JA_FEATURE_SELECTED slot=%d source=%s model=luna_fast', window.start, source[:12])
            return result
    except FileNotFoundError:
        pass
    except Exception as exc:
        LOG.warning('JA_FEATURE_FALLBACK code=%s', type(exc).__name__)
    return fallback


def build(overlay, article, ask):
    from ravora import ray_perspectives, ray_speech
    from ravora.article_reading import EditionHeld
    from ravora.llm.openai.features import account, chapters
    judge = overlay.perspective_judge
    planned = ray_speech.plan_article(overlay.history, overlay.slot, article,
                                      perspective_judge=judge, learn_failures=True)
    material, lines = chapters(overlay, planned, ask)
    if not ray_perspectives.review(planned, lines, judge, rejected=overlay.rejection_handler(planned)):
        raise EditionHeld(planned)
    payload = judge_api.audit(planned, lines)
    answer = judge('perspective_check', payload)
    if not judge_api.confirmed(overlay.store, overlay.slot, payload, answer):
        raise EditionHeld(planned)
    # 事前生成と読み戻しの検査を別々に通す。途中までの保存は読み上げない。
    check = type(overlay)(account(overlay.store.path, readonly=True), Slot(overlay.slot, 'ja-19'))
    if chapters(check, planned, missing)[0] != material:
        raise EditionHeld(planned)
    ray_speech.prepared(overlay.history, overlay.slot, planned, lines)
    return planned.speech_plan, json.dumps(answer, ensure_ascii=False)


def offer(bank, overlay, article, ask):
    """タイマー再実行や中断で同じ候補を再送しない。確定した1行だけが再生対象。"""
    source = source_id(article)
    with overlay.connect() as db, db:
        db.execute(DECISIONS)
        row = db.execute("""INSERT OR IGNORE INTO feature_decisions(source,slot,status)
                           VALUES(?,?,'preparing')""", (source, overlay.slot))
        if row.rowcount != 1:
            return 'existing'
    choice = audit = reason = None
    try:
        if not original(article, bank):
            raise LookupError('NO_BACKUP')
        choice, audit = build(overlay, article, ask)
    except Exception as exc:
        reason = type(exc).__name__
    status = 'ready' if choice and audit else 'held'
    with overlay.connect() as db, db:
        db.execute("""UPDATE feature_decisions SET status=?,choice=?,audit=?,reason=?
                      WHERE source=? AND slot=? AND status='preparing'""",
                   (status, choice, audit, reason, source, overlay.slot))
    return reason or status


def prepare(root, bank, store, settings, slot, deadline):
    """既存の準備の排他内でだけ呼ぶ。短報、追加取材、放送中の生成は扱わない。"""
    import tomllib
    from ravora.database import Database
    from ravora.desk_show import program_mode
    from ravora.jev_news import JevNews
    from ravora.llm.openai import features
    from ravora.luna_live import Settings

    def current():
        return time.monotonic() < deadline and slot-6*3600 <= time.time() < slot-900

    if not current() or not enabled(root, bank.path):
        return []
    if (not store.scheduled_budget or not settings.api_enabled or settings.mode != 'cloud'
            or not settings.jev_key or not settings.monthly_reply_llm_usd > 0
            or store.path.resolve(strict=True) != bank.path.with_name('conversation.sqlite3').resolve(strict=True)
            or program_mode(tomllib.loads((root/'config.toml').read_text())) != 'news_tier'):
        return ['unavailable']
    window = Slot(slot, 'ja-19')
    candidates = [a for _, a in bank.deep(slot, slot) if window_for(a) == window]
    if not candidates:
        return []
    policy = Settings.read(root/'luna.json')
    account = features.account(store.path, readonly=False)
    history = Database(store.path.parent/'ja-features'/'speech.sqlite3', migrations=root/'feature_migrations')
    judge = JevNews(judge_api.Ledger(account, slot, current), settings.jev_key)
    overlay = features.FeatureBank(account, window, history=history, judge=judge)
    outcomes = []
    with features.connection(account, policy, slot, current) as model:
        ask = features.writer(model, settings)
        for article in candidates:
            if not current():
                break
            outcomes.append(offer(bank, overlay, article, ask))
    return outcomes
