"""PostgreSQLの一つの読み取り時点から、切り戻し用のSQLite一式を別の空き先に作る。

稼働中の参照先や保全した元ファイルには書き込まない。確認済みの出力だけに完了票を置く。
旧版に同じ会話・予約・拒否設定・原稿を渡しつつ、統合前になかった全発話履歴も別に残す。
"""

from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3

import psycopg

from ravora import database
from ravora.postgres.archives import _TABLES
from ravora.postgres.migration import (
    HISTORY,
    _check,
    _digest,
    _relations,
    _require,
    check_auxiliary,
    schema_digest,
)
from ravora.postgres.runtime import FILES


@contextmanager
def _open(path):
    path.parent.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("PRAGMA synchronous=FULL")
        with db:
            yield db
        _require(
            db.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
            and not db.execute('PRAGMA foreign_key_check').fetchone(),
            'ROLLBACK_INTEGRITY',
        )
        if db.execute('PRAGMA journal_mode').fetchone() == ('wal',):
            _require(db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0] == 0, 'ROLLBACK_WAL')


def _copy(pg, db, name, fields, order, *, area=None, bank=0):
    """列名は検証したマイグレーション由来。サーバー側カーソルで本文を一括保持しない。"""
    fields = ','.join(fields)
    suffix = ' ORDER BY ' + ','.join(order)
    table = f'{area}_{name}' if area else name
    where = ' WHERE bank=%s' if area == 'news' else ''
    stmt = f'INSERT INTO {name}({fields}) VALUES(' + ','.join('?' for _ in fields.split(',')) + ')'
    db.execute(f'DELETE FROM {name}')
    with pg.cursor(name='restore_sqlite') as rows:
        rows.itersize = 1024
        rows.execute(f'SELECT {fields} FROM {table}' + where + suffix, (bank,) if where else ())
        source = _digest(rows, lambda row: db.execute(stmt, row))
    dest = _digest(db.execute(f'SELECT {fields} FROM {name}' + suffix))
    _require(source == dest, f'ROLLBACK_ROW_MISMATCH_{table}')
    return dest[0]


def _versioned(pg, path, *, split=False):
    database.Database(path)
    counts = {}
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute('BEGIN IMMEDIATE')
        # 登録済みのイベントや派生計数を二重に生成しない。既存トリガーは同じ定義・順で復元。
        triggers = db.execute(
            "SELECT name,sql FROM sqlite_schema WHERE type='trigger' ORDER BY rowid"
        ).fetchall()
        for name, _ in triggers:
            db.execute(f'DROP TRIGGER "{name}"')
        for t in _relations(db, pg, exporting=True):
            if split and t.name not in (*HISTORY, 'character_profiles', 'schema_migrations'):
                continue
            counts[t.name] = _copy(pg, db, t.name, t.fields, t.order)
        for name in ('conversation_fts', 'memory_fts'):
            db.execute(f"INSERT INTO {name}({name}) VALUES('rebuild')")
            db.execute(f"INSERT INTO {name}({name},rank) VALUES('integrity-check',1)")
        for _, sql in triggers:
            db.execute(sql)
        _check(db, database.MIGRATIONS, 42)
        _require(db.execute('PRAGMA integrity_check').fetchall() == [('ok',)], 'ROLLBACK_LEDGER_CORRUPT')
    return counts


def _legacy(unified, path):
    with _open(path) as db, closing(sqlite3.connect(unified.as_uri() + '?mode=ro', uri=True)) as src:
        src.backup(db, pages=256)
        db.execute('BEGIN IMMEDIATE')
        db.execute('DROP TRIGGER ray_speech_forget')
        for name in ('ray_speech_history', *HISTORY):
            db.execute('DROP TABLE ' + name)
        db.execute('DELETE FROM schema_migrations WHERE version>40')
        db.execute('PRAGMA user_version=40')
        _check(db, database.MIGRATIONS, 40)


def _extra(pg, root, area, bank):
    from ravora import desk_bank, japanese_news_bank
    from ravora.llm.news import DECISIONS
    from ravora.developer_profile import DeveloperProfile
    from ravora.twitch_privacy import SCHEMA as privacy_schema

    names = {v: k for k, v in FILES.items()}
    path = root / (f'conversation.sqlite3.luna-news-{bank}.sqlite3' if bank else names[area])
    # 配備済みの接続先があっても、書き込みは新規の作業用ファイルだけに限定する。
    # 旧名にするのは、SQLiteの照合と全接続の終了後。
    completed = path
    path = completed.with_suffix('.export')
    if area == 'world':
        database.Database(path, migrations=database.MIGRATIONS / 'world_topics')
    elif area == 'profile':
        DeveloperProfile(path).initialize()
    else:
        schema = {
            'desk': desk_bank.SCHEMA,
            'news': japanese_news_bank.SCHEMA + DECISIONS,
            'privacy': privacy_schema,
            'background': 'CREATE TABLE scripts (source TEXT PRIMARY KEY, day TEXT NOT NULL, body TEXT NOT NULL)',
        }
        with _open(path) as db:
            db.executescript(schema[area])
    path.chmod(0o600)
    counts = {}
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        for name in _TABLES[area]:
            info = db.execute(f'PRAGMA table_info({name})').fetchall()
            order = [r[1] for r in sorted(info, key=lambda row: row[5]) if r[5]]
            _require(order, 'ROLLBACK_SCHEMA_KEY')
            key = f'{area}_{name}'
            fields = [r[1] for r in info]
            if key == 'world_sessions':
                fields.append('rowid')
            counts[key] = _copy(pg, db, name, fields, order, area=area, bank=bank)
        _require(
            db.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
            and not db.execute('PRAGMA foreign_key_check').fetchone(),
            'ROLLBACK_ARCHIVE_CORRUPT',
        )
        if area == 'world':
            _check(db, database.MIGRATIONS / 'world_topics', 3)
    _require(not any(path.parent.glob(path.name + '-*')), 'ROLLBACK_ACTIVE_WAL')
    _require(not os.path.lexists(completed), 'ROLLBACK_TARGET_EXISTS')
    path.rename(completed)
    return counts


def export_sqlite(target, destination):
    """出力ディレクトリは新規作成。設定や既存のパスを流用しない。"""
    _require('RAVORA_DATA_BINDING' not in os.environ, 'UNBOUND_MAINTENANCE_REQUIRED')
    dest = Path(destination).absolute()
    _require(dest.parent.resolve(strict=True) == dest.parent, 'ROLLBACK_PARENT_REQUIRED')
    dest.mkdir(mode=0o700, exist_ok=False)
    root = dest / 'state'
    root.mkdir(mode=0o700)
    main = dest / 'unified.sqlite3'
    summary = {}
    with psycopg.connect(**target.params(), autocommit=True) as pg, pg.transaction():
        pg.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
        pg.execute("SET LOCAL statement_timeout='90s'")
        pg.execute("SET LOCAL idle_in_transaction_session_timeout='180s'")
        _require(
            pg.execute("""SELECT current_database(),current_schema(),version,sqlite_version,
            schema_sha256,inet_server_addr() IS NULL FROM ray_postgres_meta""").fetchall()
            == [(target.database, target.schema, 1, 42, schema_digest(), True)],
            'ROLLBACK_TARGET_MISMATCH',
        )
        check_auxiliary(pg)
        counts = _versioned(pg, main)
        _legacy(main, root / 'conversation.sqlite3')
        (root / 'ja-features').mkdir(mode=0o700)
        _versioned(pg, root / 'ja-features/speech.sqlite3', split=True)
        regions = set(pg.execute('SELECT area,slot FROM ray_imported_banks'))
        regions.update([('world', 0), ('desk', 0), ('news', 0)])
        for group, tables in _TABLES.items():
            for table in tables:
                source = f'{group}_{table}'
                if group == 'news':
                    regions.update(('news', n) for (n,) in pg.execute(f'SELECT DISTINCT bank FROM {source}'))
                elif pg.execute(f'SELECT 1 FROM {source} LIMIT 1').fetchone():
                    regions.add((group, 0))
        for area, bank in sorted(regions):
            _require(
                area in _TABLES and (bank == 0 or area == 'news' and 10**8 <= bank < 10**12),
                'INVALID_ROLLBACK_ARCHIVE',
            )
            for key, n in _extra(pg, root, area, bank).items():
                counts[key] = counts.get(key, 0) + n
        for group, tables in _TABLES.items():
            for name in tables:
                key = f'{group}_{name}'
                _require(
                    pg.execute('SELECT count(*) FROM ' + key).fetchone() == (counts.get(key, 0),),
                    'ROLLBACK_ARCHIVE_TOTAL',
                )
        summary.update(
            rows=counts,
            database=target.database,
            schema=target.schema,
            ddl=schema_digest(),
            active=40,
            speech=42,
            unified=42,
            archives=len(regions),
        )
    for path in sorted(dest.rglob('*'), reverse=True):
        if path.is_file():
            with path.open('rb') as previous:
                os.fsync(previous.fileno())
        elif path.is_dir():
            _sync(path)
    with (dest / 'verified.json').open('x') as receipt:
        json.dump(summary, receipt, sort_keys=True)
        receipt.flush()
        os.fsync(receipt.fileno())
    _sync(dest)
    _sync(dest.parent)
    return summary


def _sync(folder):
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
