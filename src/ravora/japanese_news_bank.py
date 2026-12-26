"""Persistent bank of Yahoo Japan news stories written before the Japanese slot opens.

The pre-slot job fetches the day's pickups, runs the normal writer and editor and stores
both the article and the exact model responses. On air, ``paragraphs`` replays the stored
responses through the same validation, so a banked story starts without a model call and
still has to pass every evidence check at the moment it airs.
"""
from contextlib import closing
from dataclasses import asdict, replace
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import time

from ravora.article_reading import Article, Edition
from ravora.news_policy import excluded

SCHEMA = """
CREATE TABLE IF NOT EXISTS stories(
    slot INTEGER NOT NULL,
    pickup TEXT NOT NULL,
    url TEXT,
    revision TEXT,
    article TEXT,
    status TEXT NOT NULL CHECK(status IN ('ready','held','unreadable')),
    reason TEXT,
    listed INTEGER NOT NULL,
    prepared REAL NOT NULL,
    category TEXT,
    deep INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(slot, pickup));
CREATE TABLE IF NOT EXISTS responses(
    revision TEXT NOT NULL,
    request TEXT NOT NULL,
    value TEXT NOT NULL,
    created REAL NOT NULL,
    PRIMARY KEY(revision, request));
"""


def request_key(purpose, prompt, data, schema, tokens, temperature):
    body = json.dumps([purpose, prompt, data, schema, tokens, temperature], ensure_ascii=False, sort_keys=True)
    return sha256(body.encode()).hexdigest()


def article_json(article):
    data = asdict(article)
    if not data.get('speech_plan'):
        data.pop('speech_plan', None)
    return json.dumps(data, ensure_ascii=False)


def frozen(value):
    return tuple(frozen(v) for v in value) if isinstance(value, list) else value


def article_from(text):
    fields = {k: frozen(v) for k, v in json.loads(text).items()}
    edition = Edition(**{k: frozen(v) for k, v in fields.pop('edition').items()})
    return Article(edition, **fields)


class Bank:
    def __init__(self, path, *, speech_store=None):
        self.path = Path(path)
        self.speech_store = speech_store

    def connect(self, *, timeout=30):
        from ravora.database import route
        selected = route(self.path)
        if selected is not None:
            return selected.connect(timeout=timeout)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=timeout)
        try:
            db.executescript(SCHEMA)
        except sqlite3.Error:
            db.close()
            raise
        return closing(db)

    # Model responses -------------------------------------------------------------------
    def ask(self, article, ask):
        """Return stored responses for this article revision; store new accepted ones."""
        revision = article.source_revision
        def cached(purpose, prompt, data, schema, tokens, temperature):
            key = request_key(purpose, prompt, data, schema, tokens, temperature)
            if revision:
                with self.connect() as db:
                    row = db.execute('SELECT value FROM responses WHERE revision=? AND request=?',
                                     (revision, key)).fetchone()
                if row:
                    return json.loads(row[0])
            value = ask(purpose, prompt, data, schema, tokens, temperature)
            if revision and value is not None:
                with self.connect() as db, db:
                    db.execute('INSERT OR IGNORE INTO responses VALUES(?,?,?,?)',
                               (revision, key, json.dumps(value, ensure_ascii=False), time.time()))
            return value
        return cached

    # Stories ---------------------------------------------------------------------------
    def record(self, slot, pickup, listed, status, article=None, reason=None, category=None):
        with self.connect() as db, db:
            db.execute("""INSERT OR REPLACE INTO stories(slot,pickup,url,revision,article,status,reason,listed,prepared,category)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                       (int(slot), pickup, article and article.edition.url, article and article.source_revision,
                        article and article_json(article), status, reason, int(listed), time.time(), category))

    def promote(self, slot, pickup, order, article):
        """Turn a banked short story into the slot's ``order``-th deep dive."""
        with self.connect() as db, db:
            changed = db.execute('UPDATE stories SET deep=?, article=?, prepared=? WHERE slot=? AND pickup=? AND status=?',
                                 (int(order), article_json(article), time.time(), int(slot), pickup, 'ready'))
            if article.speech_plan and changed.rowcount != 1:
                raise ValueError('RAY_NEWS_NOT_PROMOTED')

    def decline(self, slot, pickup):
        """The story stays short news; it is not offered as a deep dive again."""
        with self.connect() as db, db:
            db.execute('UPDATE stories SET deep=-1 WHERE slot=? AND pickup=? AND deep=0', (int(slot), pickup))

    def known(self, slot):
        with self.connect() as db:
            return {row[0] for row in db.execute('SELECT pickup FROM stories WHERE slot=?', (int(slot),))}

    def trend_misses(self, slot):
        with self.connect() as db:
            return dict(db.execute("""SELECT pickup, revision FROM stories WHERE slot=? AND pickup LIKE 'trend:%'
                AND status='unreadable' AND reason='no_report'""", (int(slot),)))

    def record_trend_miss(self, slot, key, observed, revision):
        # The live desk may run during the final preparation pass. A failed lookup
        # must never replace a ready or held decision made by that pass.
        with self.connect(timeout=2) as db, db:
            db.execute("""INSERT INTO stories(slot,pickup,revision,status,reason,listed,prepared)
                VALUES(?,?,?,'unreadable','no_report',?,?)
                ON CONFLICT(slot,pickup) DO UPDATE SET revision=excluded.revision,
                    prepared=excluded.prepared, listed=excluded.listed
                WHERE stories.status='unreadable' AND stories.reason='no_report'
                    AND stories.listed <= excluded.listed""", (int(slot), key, revision, int(observed), time.time()))

    def ready(self, slot, now):
        """Banked short stories for this slot, newest pickup first, still valid at ``now``."""
        rows = self._articles("""SELECT pickup, article FROM stories WHERE slot=? AND status='ready' AND deep<=0
            ORDER BY listed DESC, prepared""", slot, now)

        return [(key, replace(a, retrieval=(*a.retrieval, ('brief_slot', str(int(slot)))))) for key,a in rows]

    def deep(self, slot, now):
        """Deep dives for this slot in their planned order."""
        rows = self._articles("""SELECT pickup, article FROM stories WHERE slot=? AND status='ready' AND deep>0
            ORDER BY deep""", slot, now)
        # 旧版で準備済みの本文はそのまま復元する。追加取材の日時だけを読み出した枠に固定する。
        from ravora.japanese_news_evidence import broadcast_at
        return [(key, article if broadcast_at(article) else
                 replace(article, retrieval=(*article.retrieval, ('supplement_slot', str(int(slot))))))
                for key, article in rows]

    def deep_categories(self, slot):
        with self.connect() as db:
            return {row[0] for row in db.execute('SELECT category FROM stories WHERE slot=? AND deep>0', (int(slot),))}

    def candidates(self, slot):
        """Short stories that could become a deep dive: (pickup, category, article)."""
        with self.connect() as db:
            rows = db.execute("""SELECT pickup, category, article FROM stories WHERE slot=? AND status='ready' AND deep=0
                ORDER BY listed DESC""", (int(slot),)).fetchall()
        result = []
        for pickup, category, text in rows:
            try:
                article = article_from(text)
                if not excluded(article):
                    result.append((pickup, category, article))
            except (TypeError, ValueError, KeyError):
                continue
        return result

    def _articles(self, query, slot, now):
        with self.connect() as db:
            rows = db.execute(query, (int(slot),)).fetchall()
        result = []
        for pickup, text in rows:
            try:
                article = article_from(text)
            except (TypeError, ValueError, KeyError):
                continue
            if article.expires > now and not excluded(article):
                result.append((pickup, article))
        return result

    def summary(self, slot):
        with self.connect() as db:
            return dict(db.execute('SELECT status, COUNT(*) FROM stories WHERE slot=? GROUP BY status', (int(slot),)))
