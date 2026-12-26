"""配信と会話で使うPostgreSQL接続。Unixソケットとスキーマを明示し、接続失敗時に別台帳を開かない。"""

from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
import os
import pwd
import re
import sqlite3
import stat
import threading

import psycopg
from psycopg_pool import ConnectionPool, PoolTimeout

from .dialect import translate, bind


@dataclass(frozen=True)
class Target:
    directory: Path
    database: str
    schema: str
    port: int = 5432

    def params(self):
        return self._params(console=False)

    def _params(self, *, console):
        if any(os.environ.get(key) for key in ('PGHOSTADDR', 'PGSERVICE')):
            raise ValueError('AMBIGUOUS_POSTGRES_TARGET')
        if (
            not re.fullmatch(r'ray_[a-z0-9_]{1,48}', self.schema)
            or not re.fullmatch(r'ray_[a-z0-9_]{1,48}', self.database)
            or type(self.port) is not int
            or not 1 <= self.port <= 65535
        ):
            raise ValueError('INVALID_POSTGRES_TARGET')
        folder = self.directory.resolve(strict=True)
        socket = (folder / f'.s.PGSQL.{self.port}').lstat()
        info = folder.stat()
        if (
            folder != self.directory
            or info.st_mode & (0o027 if console else 0o077)
            or (not console and info.st_uid != os.geteuid())
            or (
                console
                and (
                    info.st_uid == os.geteuid()
                    or info.st_gid not in os.getgroups()
                    or socket.st_gid != info.st_gid
                    or socket.st_mode & 0o007
                )
            )
            or not stat.S_ISSOCK(socket.st_mode)
            or socket.st_uid != info.st_uid
        ):
            raise ValueError('PRIVATE_LOCAL_DATABASE_REQUIRED')
        return dict(
            host=str(folder),
            port=self.port,
            dbname=self.database,
            user='ray_console' if console else pwd.getpwuid(os.geteuid()).pw_name,
            requirepeer=pwd.getpwuid(info.st_uid).pw_name,
            options='-c search_path=' + self.schema + ',pg_catalog -c lock_timeout=1500ms '
            '-c statement_timeout=5000ms -c idle_in_transaction_session_timeout=12000ms',
            application_name='ray-runtime' if self.database == 'ray_runtime' else 'ray-development',
            connect_timeout=3,
            passfile=str(folder / 'unused.pgpass'),
        )


class _Row(tuple):
    def keys(self):
        return self._names

    def __getitem__(self, which):
        return super().__getitem__(self._names.index(which) if isinstance(which, str) else which)


def _tuples(cursor):
    # SUM(bigint)のnumericをJSON出力用に正確な整数へ戻す。端数を丸めない。
    if not any(col.type_code == 1700 for col in cursor.description or ()):
        return tuple

    def make(record):
        return tuple(
            int(v) if isinstance(v, Decimal) and v.is_finite() and v == v.to_integral_value() else v
            for v in record
        )

    return make


def _rows(cursor):
    names = tuple(col.name for col in cursor.description or ())
    build = _tuples(cursor)

    def make(record):
        row = _Row(build(record))
        row._names = names
        return row

    return make


def _failure(exc):
    # 送出側はトランザクションが未確定かつロック待ち失敗のときだけ再試行する。
    if isinstance(exc, psycopg.errors.ReadOnlySqlTransaction):
        return sqlite3.OperationalError('POSTGRES_readonly')
    kind = sqlite3.IntegrityError if isinstance(exc, psycopg.IntegrityError) else sqlite3.OperationalError
    error = kind('POSTGRES_' + (getattr(exc, 'sqlstate', None) or 'UNAVAILABLE'))
    if isinstance(exc, psycopg.errors.LockNotAvailable):
        error.sqlite_errorcode = sqlite3.SQLITE_BUSY
    return error


class Cursor:
    def __init__(self, db):
        self.db = db
        self.row_factory = db.row_factory
        self.raw = db.connection.cursor(row_factory=_tuples)

    def execute(self, statement, params=()):
        self.raw.row_factory = _rows if self.row_factory is sqlite3.Row else _tuples
        self.db.execute(statement, params, _cursor=self.raw)
        return self.raw


class Session:
    """短いストア操作の単位。プロバイダの応答待ち中は貸し出さない。"""

    auxiliary_query = "SELECT coalesce(sum(amount),0)::bigint FROM ray_aux_items WHERE month=?"
    luna_bookings = """SELECT luna_sent AS sent,luna_held AS held,luna_charged AS charged
                        FROM provider_calls WHERE provider='openai' AND attempted=1"""

    def __init__(self, connection):
        self.connection = connection
        self.row_factory = None
        self.total_changes = 0
        self.exclusive = False

    @property
    def in_transaction(self):
        return self.connection.info.transaction_status == psycopg.pq.TransactionStatus.INTRANS

    def cursor(self):
        return Cursor(self)

    def table_exists(self, name):
        return (
            self.execute(
                "SELECT 1 FROM information_schema.tables WHERE table_schema=current_schema() AND table_name=?",
                (name,),
            ).fetchone()
            is not None
        )

    def ledger_index(self, name):
        """PostgreSQL 18 の確定済み索引だけを照合。欠落と同名の異なる定義を区別する。"""
        row = self.execute(
            """SELECT i.indisvalid AND i.indisready AND i.indislive, pg_get_indexdef(i.indexrelid,0,true)
               FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON c.relnamespace=n.oid
               LEFT JOIN pg_catalog.pg_index i ON i.indexrelid=c.oid
               WHERE n.nspname=current_schema() AND c.relname=?""",
            (name,),
        ).fetchone()
        if row is None:
            return None
        # 002_constraints.sql は jsonb と部分索引を使用。SQLite 用の式は実行しない。
        sent = "provider = 'openai'::text AND attempted = 1"
        slot = "(summary::jsonb ->> 'luna_slot'::text)"
        prep = "(summary::jsonb ->> 'ja_news_prep_slot'::text)"
        purpose = "(summary::jsonb ->> 'purpose'::text)"
        expected = {
            'luna_turn_sent': f"(turn_id, {purpose}) WHERE {sent}",
            'luna_news_sent': f"({slot}, (summary::jsonb ->> 'luna_request_sha256'::text)) "
                              f"WHERE {sent} AND {slot} IS NOT NULL",
            'ja_news_bookings': f"({prep}, {purpose}) WHERE attempted = 1 AND {prep} IS NOT NULL",
        }
        return name in expected and row == (True, f'CREATE INDEX {name} ON provider_calls USING btree {expected[name]}')

    def has_column(self, table, column):
        return (
            self.execute(
                """SELECT 1 FROM information_schema.columns WHERE table_schema=current_schema()
               AND table_name=? AND column_name=?""",
                (table, column),
            ).fetchone()
            is not None
        )

    def article_clips(self, turns):
        # 一度の候補選択に対して1往復。送信直前の再照合には結果を持ち越さない。
        if len(turns) > 160:
            raise ValueError('ARTICLE_WINDOW_EXCEEDED')
        clips = {}
        if turns:
            for turn, *clip in self.execute(
                """SELECT turn_id,text,status,duration_seconds,playback_ack_at
                    FROM utterances WHERE turn_id=ANY(?::text[]) ORDER BY turn_id,chunk_index""",
                (turns,),
            ):
                clips.setdefault(turn, []).append(clip)
        return clips

    def execute(self, statement, params=(), *, _cursor=None):
        cur = _cursor or self.connection.cursor(
            row_factory=_rows if self.row_factory is sqlite3.Row else _tuples
        )
        command = statement.upper().strip()
        try:
            if command in ('BEGIN', 'BEGIN IMMEDIATE'):
                if self.exclusive:
                    raise sqlite3.OperationalError('NESTED_BEGIN')
                if command == 'BEGIN IMMEDIATE':
                    # READ COMMITTED で先行予約の確定を待ち、次のSQLで残額を取り直す。
                    self.exclusive = True
                    return cur.execute('SELECT pg_advisory_xact_lock(hashtextextended(current_schema(),0))')
                return cur.execute('SELECT 1')
            if command in ('COMMIT', 'ROLLBACK'):
                self.exclusive = False
            # SQLiteに渡していた整数フラグも同じ値で保存する。
            values = tuple(int(p) if type(p) is bool else p for p in params)
            cur.execute(*bind(statement, values))
            if cur.statusmessage and cur.statusmessage.split()[0] in ('INSERT', 'UPDATE', 'DELETE'):
                self.total_changes += max(0, cur.rowcount)
            return cur
        except psycopg.Error as exc:
            raise _failure(exc) from exc

    def executemany(self, statement, params):
        cur = self.connection.cursor()
        try:
            cur.executemany(translate(statement), params)
        except psycopg.Error as exc:
            raise _failure(exc) from exc
        self.total_changes += max(0, cur.rowcount)
        return cur

    def commit(self):
        self.connection.commit()
        self.exclusive = False

    def rollback(self):
        self.connection.rollback()
        self.exclusive = False


class Client:
    """端末内の通常接続。配信のモデルや開発者会話の処理を読み込まない。"""

    transient = None

    def __init__(self, target, digest, *, readonly=False):
        self.target = target
        self.readonly = readonly
        self._sessions = threading.local()

        def configure(conn):
            with conn.transaction():
                row = conn.execute("""SELECT current_database(),current_schema(),version,sqlite_version,
                    schema_sha256,inet_server_addr() IS NULL,current_setting('transaction_isolation')
                    FROM ray_postgres_meta""").fetchall()
                if row != [(target.database, target.schema, 1, 42, digest, True, 'read committed')]:
                    raise ValueError('POSTGRES_BACKEND_MISMATCH')
            conn.read_only = readonly

        self.pool = ConnectionPool(
            kwargs=target.params(),
            min_size=1,
            max_size=8,
            num_workers=1,
            timeout=2,
            max_waiting=16,
            open=False,
            configure=configure,
            reconnect_timeout=4,
        )
        try:
            self.pool.open(wait=True, timeout=5)
        except BaseException:
            self.pool.close()
            raise

    @contextmanager
    def connect(self):
        try:
            with self.pool.connection() as connection:
                previous = getattr(self._sessions, 'current', None)
                self._sessions.current = Session(connection)
                try:
                    yield self._sessions.current
                finally:
                    self._sessions.current = previous
        except (psycopg.Error, PoolTimeout) as exc:
            raise _failure(exc) from exc

    @contextmanager
    def try_writer(self):
        """番組の終了判断は受信側の書き込みを待たず、競合時は次のフレームで再照合する。"""
        try:
            with self.pool.connection(timeout=0.001) as connection:
                connection.execute("SET LOCAL lock_timeout='1ms'")
                if not connection.execute(
                    'SELECT pg_try_advisory_xact_lock(hashtextextended(current_schema(),0))'
                ).fetchone()[0]:
                    raise PoolTimeout('WRITER_BUSY')
                db = Session(connection)
                db.exclusive = True
                yield db
        except PoolTimeout as exc:
            busy = sqlite3.OperationalError('POSTGRES_WRITER_BUSY')
            busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
            raise busy from exc
        except psycopg.Error as exc:
            raise _failure(exc) from exc

    @contextmanager
    def voice_input_connection(self):
        # SQLite用のWALハンドルを別に開かない。個々の操作がプールから接続を借りる。
        yield

    def close(self):
        self.pool.close()

    def status(self):
        with self.connect() as db:
            versions = [r[0] for r in db.execute('SELECT version FROM schema_migrations ORDER BY version')]
            return dict(
                database='postgresql',
                schema=self.target.schema,
                version=db.execute('SELECT version FROM ray_postgres_meta').fetchone()[0],
                user_version=max(versions, default=0),
                migration_versions=versions,
            )
