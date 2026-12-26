"""SQLiteの固定スナップショットを、新しいPostgreSQLスキーマに一括で移す。"""

from contextlib import closing, contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import json
import re
import sqlite3
import time

from ravora import database, ray_speech, ray_spoken_history
from ravora.llm import ledger

DDL = Path(__file__).resolve().parents[1] / 'migrations' / 'postgresql'
STEPS = (
    '001_tables.sql',
    '002_constraints.sql',
    '003_events.sql',
    '004_auxiliary.sql',
    '005_news.sql',
    '006_privacy.sql',
    '007_operations.sql',
)
HISTORY = ('ray_speech_profile', 'ray_news_plans', 'ray_news_failures')


def _require(valid, reason):
    if not valid:
        raise ValueError(reason)


def _check(db, migrations, version):
    expected = ledger.definitions(migrations)[:version]
    _require([n for n, _, _ in expected] == list(range(1, version + 1)), 'SOURCE_DEFINITIONS')
    _require(
        db.execute('PRAGMA user_version').fetchone() == (version,)
        and db.execute('SELECT version,name,sha256 FROM schema_migrations ORDER BY version').fetchall()
        == expected,
        'SOURCE_VERSION',
    )
    _require(
        db.execute('PRAGMA quick_check').fetchall() == [('ok',)]
        and not db.execute('PRAGMA foreign_key_check').fetchone(),
        'SOURCE_INTEGRITY',
    )


def _memory():
    db = sqlite3.connect(':memory:')
    db.execute('PRAGMA temp_store=MEMORY')
    db.execute('PRAGMA foreign_keys=ON')
    db.execute('PRAGMA recursive_triggers=ON')
    return db


@contextmanager
def snapshot(account, speech=None, *, migrations=database.MIGRATIONS):
    """実ファイルの既存データを読み取り専用で取得する。移行・照合の書き込みはメモリ内だけ。"""
    main = database.Database.existing(account)
    with closing(_memory()) as db, closing(_memory()) as history:
        with main.connect() as source:
            source.execute('PRAGMA query_only=ON')
            source.execute('BEGIN')
            (version,) = source.execute('PRAGMA user_version').fetchone()
            if speech is None:
                _require(version == 42, 'SEPARATE_HISTORY_REQUIRED')
                source.backup(db, pages=128)
            else:
                _require(version == 40, 'UNEXPECTED_SEPARATE_HISTORY')
                _require(not Path(speech).parent.is_symlink(), 'SPEECH_DIRECTORY')
                with database.Database.existing(speech).connect() as other:
                    other.execute('PRAGMA query_only=ON')
                    other.execute('BEGIN')
                    _require(other.execute('PRAGMA user_version').fetchone() == (42,), 'SPEECH_VERSION')
                    source.backup(db, pages=128)
                    other.backup(history, pages=128)
        if speech is not None:
            _check(db, migrations, 40)
            _check(history, migrations, 42)
            _merge(db, history, migrations)
        _check(db, migrations, 42)
        db.execute('PRAGMA query_only=ON')
        yield db


def _merge(db, history, migrations):
    # 特集側が独立した会話・費用台帳として使われていたら、優先順位を推測しない。
    for (name,) in history.execute("""SELECT name FROM sqlite_schema WHERE type='table'
            AND name NOT LIKE 'sqlite_%' AND name NOT LIKE 'memory_fts%' AND name NOT LIKE 'conversation_fts%'"""):
        if name in (*HISTORY, 'schema_migrations', 'character_profiles', 'session_evidence_revision'):
            continue
        _require(
            re.fullmatch('[a-z_]+', name) and not history.execute(f'SELECT 1 FROM "{name}" LIMIT 1').fetchone(),
            'NONEMPTY_SECOND_LEDGER',
        )
    character = 'SELECT character_id,revision,traits FROM character_profiles ORDER BY character_id'
    _require(
        db.execute(character).fetchall() == history.execute(character).fetchall(),
        'CONFLICTING_CHARACTER_PROFILES',
    )
    _require(
        history.execute('SELECT id,version FROM session_evidence_revision').fetchall() == [(1, 0)],
        'NONEMPTY_SECOND_REVISION',
    )
    profile = history.execute(
        "SELECT register,attention,recent FROM ray_speech_profile WHERE locale='ja'"
    ).fetchone()
    _require(profile is not None, 'JAPANESE_PROFILE_REQUIRED')
    recent = ray_spoken_history.recent_broadcast(db)
    expected = ray_speech.choose(history, aired=recent)
    with db:
        db.execute('BEGIN IMMEDIATE')
        for v, name, digest in ledger.definitions(migrations)[40:42]:
            sql = (migrations / name).read_text()
            _require(sha256(sql.encode()).hexdigest() == digest, 'MIGRATION_CHANGED')
            for statement in database.statements(sql):
                db.execute(statement)
            db.execute('INSERT INTO schema_migrations VALUES(?,?,?,?)', (v, name, digest, time.time()))
        db.execute('PRAGMA user_version=42')
        db.execute("UPDATE ray_speech_profile SET register=?,attention=?,recent=? WHERE locale='ja'", profile)
        for table in HISTORY[1:]:
            cursor = history.execute(f'SELECT rowid,* FROM {table} ORDER BY rowid')
            columns = ','.join('rowid' if n == 0 else col[0] for n, col in enumerate(cursor.description))
            params = ','.join('?' for _ in cursor.description)
            db.executemany(f'INSERT INTO {table}({columns}) VALUES({params})', cursor)
        for table in HISTORY:
            _require(
                db.execute(f'SELECT * FROM {table} ORDER BY rowid').fetchall()
                == history.execute(f'SELECT * FROM {table} ORDER BY rowid').fetchall(),
                'HISTORY_COPY',
            )
        # 旧版の対象窓と順序を維持。採用条件・特徴抽出は通常の再生確認と共通にする。
        for turn, session in db.execute("""SELECT turn_id,session FROM studio_inputs
                WHERE rowid IN (SELECT rowid FROM studio_inputs ORDER BY rowid DESC LIMIT 256)
                    AND turn_id IS NOT NULL AND status='played'
                ORDER BY last_written,rowid"""):
            try:
                ray_spoken_history.broadcast(db, turn, session)
            except (ValueError, TypeError, AttributeError):
                continue
        db.execute("""DELETE FROM ray_speech_history
                      WHERE id NOT IN (SELECT id FROM ray_speech_history ORDER BY id DESC LIMIT 32)""")
        restored = [
            (kind, key, json.loads(value))
            for kind, key, value in db.execute(
                'SELECT channel,topic,features FROM ray_speech_history ORDER BY id DESC'
            )
        ]
        _require(restored == recent, 'BROADCAST_WINDOW_MISMATCH')
        _require(ray_speech.choose(db) == expected, 'SPEECH_CHOICE_CHANGED')


def _scripts():
    from ravora.scheduled_budget import AUX_COST
    from ravora.postgres.dialect import translate

    cost = translate(AUX_COST)
    return [(DDL / name).read_bytes().replace(b'/*AUX_COST*/', cost.encode()) for name in STEPS]


def schema_digest():
    return sha256(b''.join(_scripts())).hexdigest()


@dataclass(frozen=True)
class Relation:
    name: str
    fields: tuple
    order: tuple
    sequence: str | None

    def read(self):
        return f'SELECT {",".join(self.fields)} FROM {self.name} ORDER BY {",".join(self.order)}'


def _relations(source, target, *, exporting=False):
    sqlite_tables = {
        name
        for name, kind in source.execute(
            "SELECT name,type FROM pragma_table_list WHERE schema='main' AND type='table'"
        )
        if not name.startswith('sqlite_')
    }
    columns = {}
    for (
        table,
        col,
        identity,
    ) in target.execute("""SELECT table_name,column_name,is_identity FROM information_schema.columns
            WHERE table_schema=current_schema() AND is_generated='NEVER'
            ORDER BY table_name,ordinal_position"""):
        if not exporting or table in sqlite_tables:
            columns.setdefault(table, []).append((col, identity))
    _require(sqlite_tables == columns.keys(), 'TABLE_SET_MISMATCH')
    for name, cols in columns.items():
        info = source.execute(f'PRAGMA table_xinfo("{name}")').fetchall()
        ids = [col for col, flag in cols if flag == 'YES']
        keys = [row[1] for row in sorted(info, key=lambda row: row[5]) if row[5]]
        wanted = [row[1] for row in info]
        if 'rowid' in ids:
            wanted.append('rowid')
            keys = ['rowid']
        _require(
            keys
            and wanted == [col for col, _ in cols]
            and len(ids) <= 1
            and all(re.fullmatch('[a-z_][a-z_0-9]*', x) for x in [name, *wanted]),
            'COLUMN_SET_MISMATCH',
        )
        yield Relation(name, tuple(wanted), tuple(keys), ids[0] if ids else None)


def _digest(rows, write=None):
    count = 0
    h = sha256()
    for row in rows:
        if write is not None:
            write(row)
        # 長さ付き符号化。型の不一致を許さず、本文・ハッシュともログに出さない。
        frame = json.dumps(row, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode()
        h.update(len(frame).to_bytes(8, 'big'))
        h.update(frame)
        count += 1
    return count, h.digest()


def import_snapshot(source, target, schema, *, related=(), runtime=None):
    """明示された新規schemaに限定。全行照合、シーケンス、外部キー、トリガーのどれかが失敗すれば全体を戻す。"""
    _require(re.fullmatch(r'ray_[a-z0-9_]{1,48}', schema), 'INVALID_TARGET_NAMESPACE')
    _require(target.autocommit and not target.info.transaction_status, 'IDLE_CONNECTION_REQUIRED')
    expected = 'ray_dev'
    if runtime is not None:
        params = runtime.params()
        expected = 'ray_runtime'
        _require(
            runtime.database == expected
            and runtime.schema == schema
            and target.info.host == params['host']
            and target.info.port == runtime.port
            and target.info.user == 'ray_admin'
            and target.execute(
                "SELECT current_user, current_setting('fsync'), current_setting('synchronous_commit'),"
                "current_setting('listen_addresses')"
            ).fetchone()
            == ('ray_admin', 'on', 'on', ''),
            'RUNTIME_TARGET_MISMATCH',
        )
        _require({'news', 'world', 'desk'} <= {a.group for a in related}, 'INCOMPLETE_SHARED_DATA')
    _require(
        target.info.host.startswith('/')
        and target.info.dbname == expected
        and target.execute('SELECT inet_server_addr() IS NULL, current_database()').fetchone()
        == (True, expected),
        'LOCAL_DEVELOPMENT_DATABASE_REQUIRED',
    )
    _require(source.execute('PRAGMA query_only').fetchone() == (1,), 'READ_ONLY_SNAPSHOT_REQUIRED')
    _check(source, database.MIGRATIONS, 42)
    files = _scripts()
    results = {}
    with target.transaction():
        target.execute(f'CREATE SCHEMA {schema}')
        target.execute(f'SET LOCAL search_path={schema},pg_catalog')
        target.execute(files[0].decode())
        tables = list(_relations(source, target))
        for table in tables:
            fields = ','.join(table.fields)
            with target.cursor().copy(f'COPY {table.name} ({fields}) FROM STDIN') as stream:
                results[table.name] = _digest(source.execute(table.read()), stream.write_row)
            if table.sequence:
                field = table.sequence
                target.execute(f"""SELECT setval(pg_get_serial_sequence('{table.name}','{field}'),
                      greatest(COALESCE(max({field}),0),1), COALESCE(max({field}),0)>0) FROM {table.name}""")
        for payload in files[1:]:
            target.execute(payload.decode())
        for table in tables:
            with target.cursor(name='verify_rows') as rows:
                rows.itersize = 1024
                rows.execute(table.read())
                _require(_digest(rows) == results[table.name], f'ROW_MISMATCH_{table.name}')
        for table in tables:
            target.execute(f'ANALYZE {table.name}')
        target.execute('ANALYZE ray_aux_items')
        check_auxiliary(target)
        from ravora.postgres.archives import copy_archives

        extras = copy_archives(target, related)
        with target.cursor() as cur:
            cur.executemany(
                'INSERT INTO ray_imported_banks(area,slot) VALUES(%s,%s)',
                [(a.group, a.slot or 0) for a in related],
            )
        target.execute("""CREATE TABLE ray_postgres_meta(
            version integer PRIMARY KEY, sqlite_version integer NOT NULL DEFAULT 42, schema_sha256 text NOT NULL,
            imported_at timestamptz NOT NULL DEFAULT transaction_timestamp())""")
        target.execute(
            'INSERT INTO ray_postgres_meta(version,schema_sha256) VALUES(1,%s)',
            (sha256(b''.join(files)).hexdigest(),),
        )
    return {name: result[0] for name, result in results.items()} | extras


def check_auxiliary(target):
    """初回接続前にも正本からの再計算で欠落・不一致・過剰を検査する。"""
    if target.execute("""SELECT 1 FROM ray_aux_source s FULL JOIN ray_aux_items i USING(id)
              WHERE s.id IS NULL OR i.id IS NULL OR s.month IS DISTINCT FROM i.month
              OR s.amount IS DISTINCT FROM i.amount LIMIT 1""").fetchone():
        raise ValueError('AUXILIARY_CHARGE_MISMATCH')
