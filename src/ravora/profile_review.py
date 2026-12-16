"""開発者が提供した資料のローカル審査。会話履歴やクラウド用の notes とは別に保管する。"""
from dataclasses import dataclass
import os
from pathlib import Path
import re
import stat
import time

from ravora.database import Connection
from ravora.developer_identity import viewer_key


SCOPES = ('PENDING', 'PRIVATE', 'COHOST', 'PUBLIC')


@dataclass(frozen=True)
class Item:
    key: str
    section: str
    topic: str
    label: str
    text: str
    kind: str = 'profile'


class ProfileReview:
    def __init__(self, state, developer_id):
        self.path = Path(state) / 'developer-profile' / 'review.sqlite3'
        self.owner = viewer_key('developer', developer_id)

    @staticmethod
    def _check(path, directory=False):
        info = path.lstat()
        expected = stat.S_ISDIR if directory else stat.S_ISREG
        if (not expected(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077
                or (not directory and info.st_nlink != 1)):
            raise ValueError('PRIVATE_REVIEW_STORAGE_REQUIRED')

    def _connect(self, *, write=False):
        self._check(self.path.parent, directory=True)
        self._check(self.path)
        return Connection(self.path, readonly=not write)

    def initialize(self):
        self.path.parent.mkdir(mode=0o700, exist_ok=True)
        self._check(self.path.parent, directory=True)
        os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600))
        with self._connect(write=True) as db:
            db.executescript("""
                CREATE TABLE items (
                    owner TEXT NOT NULL, key TEXT NOT NULL, section TEXT NOT NULL, topic TEXT NOT NULL,
                    label TEXT NOT NULL CHECK(label IN ('FACT','INFERRED','UNCONFIRMED','RULE')),
                    text TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('profile','joke','guidance')),
                    received_at REAL NOT NULL,
                    scope TEXT NOT NULL DEFAULT 'PENDING' CHECK(scope IN ('PENDING','PRIVATE','COHOST','PUBLIC')),
                    reviewed_at REAL,
                    CHECK(label <> 'RULE' OR kind='guidance'),
                    CHECK(kind <> 'joke' OR label='UNCONFIRMED'),
                    PRIMARY KEY(owner,key)
                ) WITHOUT ROWID;
                CREATE TABLE impressions (
                    owner TEXT NOT NULL, subject TEXT NOT NULL, revision INTEGER NOT NULL,
                    impression TEXT NOT NULL, evidence TEXT NOT NULL, counterevidence TEXT NOT NULL,
                    confidence REAL NOT NULL CHECK(confidence BETWEEN 0 AND 1),
                    formed_at REAL NOT NULL, updated_at REAL NOT NULL,
                    scope TEXT NOT NULL DEFAULT 'PENDING' CHECK(scope IN ('PENDING','PRIVATE','COHOST','PUBLIC')),
                    PRIMARY KEY(owner,subject,revision)
                ) WITHOUT ROWID;
            """)

    def add(self, items):
        """本人から受け取った項目を一括登録。再読込で本文や承認を上書きしない。"""
        received = time.time()
        with self._connect(write=True) as db:
            db.execute('BEGIN IMMEDIATE')
            for item in items:
                if (not all(isinstance(v, str) for v in (item.key, item.section, item.topic, item.text))
                        or not re.fullmatch('[0-9]{2}-[0-9]{2}', item.key)
                        or not item.section.strip() or not item.text.strip()):
                    raise ValueError('INVALID_REVIEW_ITEM')
                values = (item.section, item.topic, item.label, item.text, item.kind)
                old = db.execute('SELECT section,topic,label,text,kind FROM items WHERE owner=? AND key=?',
                                 (self.owner, item.key)).fetchone()
                if old:
                    if old != values:
                        raise ValueError('CONFLICTING_REVIEW_ITEM')
                    continue
                db.execute('''INSERT INTO items(owner,key,section,topic,label,text,kind,received_at)
                              VALUES (?,?,?,?,?,?,?,?)''', (self.owner, item.key, *values, received))

    def status(self):
        with self._connect() as db:
            rows = db.execute('SELECT scope,label,kind FROM items WHERE owner=?', (self.owner,)).fetchall()
            count = db.execute('SELECT COUNT(DISTINCT subject) FROM impressions WHERE owner=?',
                               (self.owner,)).fetchone()[0]
        return dict(total=len(rows), scopes={s: sum(r[0] == s for r in rows) for s in SCOPES},
                    labels={s: sum(r[1] == s for r in rows) for s in ('FACT','INFERRED','UNCONFIRMED','RULE')},
                    jokes=sum(r[2] == 'joke' for r in rows), impressions=count)

    def section(self, number):
        """本人のローカル確認用。会話モデルからは呼び出さない。"""
        with self._connect() as db:
            rows = db.execute('''SELECT key,section,topic,label,text,kind,scope FROM items
                                 WHERE owner=? AND substr(key,1,3)=? ORDER BY key''',
                              (self.owner, f'{number:02d}-'))
            return [(Item(*row[:-1]), row[-1]) for row in rows]

    def decide(self, key, scope):
        """利用範囲の記録だけを行う。外部送信や配信用要約の承認は行わない。"""
        if scope not in SCOPES:
            raise ValueError('INVALID_REVIEW_SCOPE')
        with self._connect(write=True) as db:
            changed = db.execute('UPDATE items SET scope=?,reviewed_at=? WHERE owner=? AND key=?',
                                 (scope, time.time(), self.owner, key))
            if not changed.rowcount:
                raise ValueError('UNKNOWN_REVIEW_ITEM')

    def candidates(self, audience):
        """ローカルで確認する候補ID。本文・冗談・未確認事項・RAYの印象を公開しない。"""
        if audience not in ('COHOST', 'PUBLIC'):
            raise ValueError('INVALID_REVIEW_AUDIENCE')
        with self._connect() as db:
            return db.execute("""SELECT key,label FROM items WHERE owner=? AND scope IN ('PUBLIC',?)
                                 AND reviewed_at IS NOT NULL AND kind='profile'
                                 AND label IN ('FACT','INFERRED') ORDER BY key""",
                              (self.owner, audience)).fetchall()

    def record_impression(self, subject, impression, *, evidence, confidence, counterevidence=''):
        """交流に基づく仮説を別に記録する。更新ごとに承認待ちへ戻す。"""
        if not all(value.strip() for value in (subject, impression, evidence)) or not 0 <= confidence <= 1:
            raise ValueError('INVALID_IMPRESSION')
        with self._connect(write=True) as db:
            db.execute('BEGIN IMMEDIATE')
            now = time.time()
            last = db.execute('''SELECT revision,formed_at FROM impressions WHERE owner=? AND subject=?
                                 ORDER BY revision DESC LIMIT 1''', (self.owner, subject)).fetchone()
            version, formed = last or (0, now)
            db.execute('''INSERT INTO impressions(owner,subject,revision,impression,evidence,counterevidence,
                          confidence,formed_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?)''',
                       (self.owner, subject, version+1, impression, evidence, counterevidence, confidence, formed, now))
