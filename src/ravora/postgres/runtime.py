"""通常の配信・準備・観測から同じデータに接続する。切替設定の欠損を空のSQLiteで補わない。"""

import atexit
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import json
import logging
import os
import re
import stat
import threading

from .layout import FILES, SLOT_BANK, _TABLES
from .client import Target, Session

_WORDS = re.compile(r"'(?:''|[^'])*'|\b[a-z_]+\b", re.I)
_lock = threading.RLock()
_sites = {}


def _read(path):
    meta = path.lstat()
    if (
        path.resolve(strict=True) != path
        or not stat.S_ISREG(meta.st_mode)
        or meta.st_nlink != 1
        or meta.st_uid != os.geteuid()
        or meta.st_mode & 0o077
        or meta.st_size > 4096
    ):
        raise ValueError('PRIVATE_DATA_BINDING_REQUIRED')
    return json.loads(path.read_bytes())


def binding(state, target, redis, *, profile):
    from .migration import schema_digest

    return dict(
        version=1,
        state=str(state.resolve(strict=True)),
        database=target.database,
        schema=target.schema,
        port=target.port,
        postgres=str(target.directory),
        redis=str(redis),
        profile=profile,
        ddl=schema_digest(),
    )


def site(spec):
    with _lock:
        if spec not in _sites:
            selected = Site(_read(Path(spec)))
            _sites[spec] = selected
        return _sites[spec]


def close_sites():
    with _lock:
        for active in _sites.values():
            active.close()
        _sites.clear()


atexit.register(close_sites)


class Site:
    """サーバー、DB名、スキーマ、論理パスを束ね、枠ごとの短期状態だけを分離する。"""

    def __init__(self, doc):
        self.state = Path(doc['state'])
        self.cache = Path(doc['redis'])
        self.target = Target(Path(doc['postgres']), doc['database'], doc['schema'], doc['port'])
        self.profile = doc['profile']
        if (
            self.target.database not in ('ray_dev', 'ray_runtime')
            or not self.state.is_dir()
            or not self.cache.is_absolute()
            or type(self.profile) is not bool
            or doc != binding(self.state, self.target, self.cache, profile=self.profile)
        ):
            raise ValueError('INVALID_DATA_BINDING')
        self._initialize()

    def _initialize(self):
        self.target.params()
        self.regions = {}
        self.stores = {}
        self.pid = os.getpid()
        self.closed = False

    def route(self, path):
        if self.closed or self.pid != os.getpid():
            raise RuntimeError('DATABASE_OWNER_CHANGED')
        path = Path(path)
        if path.name not in {Path(f).name for f in FILES} and not SLOT_BANK.fullmatch(path.name):
            # 送出・チャットの保全用アーカイブは書式も持ち主も別。
            return None
        resolved = path.parent.resolve() / path.name
        if not resolved.is_relative_to(self.state) or path.is_symlink():
            raise ValueError('RAY_DATA_PATH_MISMATCH')
        name = str(resolved.relative_to(self.state))
        match = SLOT_BANK.fullmatch(name)
        group = 'news' if match else FILES.get(name)
        if group is None:
            raise ValueError('RAY_DATA_PATH_MISMATCH')
        with _lock:
            return self.regions.setdefault(name, Route(self, group, int(match[1]) if match else 0))

    def store(self, readonly=False, slot=None):
        with _lock:
            if self.closed or self.pid != os.getpid():
                raise RuntimeError('DATABASE_OWNER_CHANGED')
            key = (readonly, slot)
            if key not in self.stores:
                from .store import Store

                cache = None
                if slot is not None and not readonly:
                    from ravora.postgres.transient import Runtime

                    try:
                        self.cache.lstat()
                    except FileNotFoundError:
                        # 受け渡し自体はメモリ内。必須の台帳は常に同じPostgreSQLを使う。
                        logging.getLogger(__name__).warning('RAY_CACHE_NOT_STARTED')
                    else:
                        cache = Runtime(self.cache)
                try:
                    store = Store(
                        self.target, self.state / 'conversation.sqlite3', readonly=readonly, transient=cache
                    )
                except BaseException:
                    if cache:
                        cache.close()
                    raise
                self.stores[key] = store
            return self.stores[key]

    def close(self):
        with _lock:
            self.closed = True
            for store in self.stores.values():
                if getattr(store, 'transient', None):
                    store.transient.close()
                store.close()
            self.stores.clear()


@dataclass(frozen=True)
class Route:
    site: Site
    group: str
    bank: int = 0

    def store(self, readonly=False):
        return self.site.store(readonly)

    def japanese(self, slot, policy, *, readonly=False):
        from .store import JapaneseProgram
        from .migration import check_auxiliary
        from ravora.luna_brief import brief
        from ravora.luna_budget import usage
        from ravora.llm.ledger import require_current
        import time

        if self.group != 'main' or slot.arm != 'ja-19':
            raise ValueError('LUNA_LEDGER_MISMATCH')
        store = self.site.store(readonly, slot.start)
        store.news_encoder = brief
        with store.connect() as db:
            require_current(db)
            check_auxiliary(db)
            usage(db, time.time(), policy.limits)
        return JapaneseProgram(store, slot, policy, allow_article_text=True)

    def status(self):
        return dict(self.store(True).status(), area=self.group)

    def check(self, migrations):
        from ravora.database import MIGRATIONS

        expected = MIGRATIONS / 'world_topics' if self.group == 'world' else MIGRATIONS
        if self.group not in ('world', 'main') or Path(migrations).resolve() != expected.resolve():
            raise ValueError('DATABASE_WRONG_SCHEMA')
        self.store()

    @contextmanager
    def connect(self, *, readonly=False, timeout=5):
        store = self.store(readonly)
        if timeout == 0 and not readonly:
            if self.group != 'main':
                raise ValueError('NONBLOCKING_WRITER_REQUIRES_LEDGER')
            with store.try_writer() as db:
                yield db
            return
        with store.connect() as db:
            if readonly:
                db.connection.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            if timeout < 1.5:
                db.connection.execute(
                    "SELECT set_config('lock_timeout',%s,true)", (f'{max(1, int(timeout * 1000))}ms',)
                )
            if self.group == 'main':
                yield db
            elif self.group == 'news':
                from ravora.postgres.news import _NewsSession

                db.execute("SELECT set_config('ray.news_bank',?,true)", (str(self.bank),))
                yield _NewsSession(db.connection)
            else:
                yield _Sources(db.connection, self.group)


class _Sources(Session):
    """話題、企画、保存設定、個人メモを混同しない。SQL中の文字列や引数の値は変換しない。"""

    def __init__(self, conn, group):
        super().__init__(conn)
        self.group = group
        names = _TABLES[group] + (('attention_history',) if group == 'world' else ())
        self.tables = {n: f'{group}_{n}' for n in names}

    def table_exists(self, name):
        return name in self.tables and super().table_exists(self.tables[name])

    def _sql(self, statement):
        if self.group == 'world':
            if statement.strip().upper() == 'PRAGMA USER_VERSION':
                return 'SELECT max(version) FROM world_schema_migrations'
            if statement.startswith('INSERT OR REPLACE INTO details'):
                statement = (
                    statement.replace('INSERT OR REPLACE INTO', 'INSERT INTO', 1)
                    + """
                   ON CONFLICT(language,term) DO UPDATE SET attempted=excluded.attempted,
                         checked=excluded.checked,outcome=excluded.outcome,fact=excluded.fact"""
                )
            statement = statement.replace('MAX(signals.safety_hold,', 'greatest(signals.safety_hold,')
        if self.group == 'desk':
            statement = statement.replace('sum(min(15,', 'sum(least(15,')
        return _WORDS.sub(lambda m: self.tables.get(m[0], m[0]), statement)

    def execute(self, statement, params=(), **kwargs):
        return super().execute(self._sql(statement), params, **kwargs)

    def executemany(self, statement, params):
        return super().executemany(self._sql(statement), params)
