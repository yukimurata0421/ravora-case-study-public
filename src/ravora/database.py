"""RAYの保存先を明示的に選択する。未指定の開発環境では既存のSQLiteを使う。"""
import datetime as dt
from contextlib import closing, contextmanager
import errno
import hashlib
import os
from pathlib import Path
import sqlite3
import stat
from threading import Lock
import time


from ravora import voice_db_trace

MIGRATIONS = Path(__file__).resolve().parent / 'migrations'
SCHEMA_VERSION = max((int(p.name[:3]) for p in MIGRATIONS.glob('[0-9][0-9][0-9]_*.sql')),default=0)
LOGICAL_TABLES = ('source_events','conversation_turns','utterances','memory_items',
                  'memory_sources','action_events','api_usage')


_creation = Lock()


def route(path):
    """配備先を明示したプロセスだけで有効。接続失敗時に別の予算台帳を作らない。"""
    spec = os.environ.get('RAVORA_DATA_BINDING')
    if spec is None:
        return None
    from ravora.postgres.runtime import site
    return site(spec).route(Path(path))


@contextmanager
def reader(path, *, timeout=5, named=False):
    """複数ページにまたがるアーカイブや日報は一つの読み取り時点に固定する。"""
    selected = route(path)
    if selected is None:
        source = Path(path).resolve(strict=True).as_uri() + '?mode=ro'
        with closing(sqlite3.connect(source, uri=True, timeout=timeout)) as db:
            if named:
                db.row_factory = sqlite3.Row
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            yield db
        return
    with selected.connect(readonly=True, timeout=timeout) as db:
        if named:
            db.row_factory = sqlite3.Row
        yield db


def sqlite_metadata(path, *, create_mode=None):
    """既存DBの検査でfdを開閉すると同一プロセスのSQLiteロックも消える。"""
    # 生のfdを取得するのは、自分が排他的に新規作成できた場合だけ。
    with _creation:
        try:
            return path.lstat()
        except FileNotFoundError:
            if create_mode is None:
                raise
        try:
            fd = os.open(path, os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW, create_mode)
        except FileExistsError:
            pass
        else:
            try:
                os.fchmod(fd, create_mode)
            finally:
                os.close(fd)
        return path.lstat()


def _database_file(path, *, create=False):
    info = sqlite_metadata(path, create_mode=0o660 if create else None)
    if stat.S_ISLNK(info.st_mode):
        raise OSError(errno.ELOOP, os.strerror(errno.ELOOP), str(path))
    if not stat.S_ISREG(info.st_mode):
        raise ValueError('DATABASE_REGULAR_FILE_REQUIRED')
    if info.st_mode & 0o007:
        if not create or info.st_uid != os.geteuid():
            raise ValueError('DATABASE_MUST_NOT_BE_WORLD_ACCESSIBLE')
        # 従来DBの移行時は権限を狭めるだけにする。非公開ファイルの権限は維持。
        os.chmod(path, info.st_mode & 0o660, follow_symlinks=False)
        return _database_file(path)
    return info


class Connection:
    """A short transaction on its own connection; settings apply to every reader/writer."""
    def __new__(cls,path,*,readonly=False,timeout=5,identity=None):
        selected = route(path)
        if selected is not None:
            if identity is not None:
                raise ValueError('DATABASE_BACKEND_CHANGED')
            return selected.connect(readonly=readonly, timeout=timeout)
        return super().__new__(cls)

    def __init__(self,path,*,readonly=False,timeout=5,identity=None):
        target=path
        if readonly or identity is not None:
            target=Path(path).absolute().as_uri()+('?mode=ro' if readonly else '?mode=rw')
        self.db=voice_db_trace.sqlite_connection(target,timeout=timeout,uri=readonly or identity is not None)
        try:
            if identity is not None and not os.path.samestat(identity,_database_file(path)):
                raise sqlite3.OperationalError('DATABASE_FILE_CHANGED')
            self.db.execute('PRAGMA foreign_keys=ON')
            self.db.execute('PRAGMA synchronous=FULL')
            self.db.execute('PRAGMA recursive_triggers=ON')
            self.db.execute('PRAGMA secure_delete=ON')
        except BaseException:
            self.db.close();raise

    def __enter__(self):return self.db

    def __exit__(self,kind,*_):
        try:
            if kind:self.db.rollback()
            else:self.db.commit()
        finally:self.db.close()


def statements(script):
    statement=''
    for line in script.splitlines(keepends=True):
        statement+=line
        if sqlite3.complete_statement(statement):
            yield statement;statement=''
    if statement.strip():raise ValueError('INCOMPLETE_MIGRATION')


class Database:
    def __init__(self,path,*,migrations=MIGRATIONS):
        self.path=Path(path)
        self._route=route(self.path)
        if self._route is not None:
            self._route.check(migrations)
            return
        self.path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        _database_file(self.path,create=True)
        self.migrate(Path(migrations))

    @classmethod
    def existing(cls,path,*,readonly=True):
        """Open an existing schema for inspection/backup, without creating or migrating it."""
        instance=cls.__new__(cls);instance.path=Path(path);instance.readonly=readonly
        instance._route=route(instance.path)
        if instance._route is not None:
            return instance
        instance._existing_file=_database_file(instance.path)
        return instance

    def connect(self):
        if getattr(self,'_route',None) is not None:
            return self._route.connect(readonly=getattr(self,'readonly',False))
        identity=getattr(self,'_existing_file',None)
        if identity is not None and not os.path.samestat(identity,_database_file(self.path)):
            raise sqlite3.OperationalError('DATABASE_FILE_CHANGED')
        return Connection(self.path,readonly=getattr(self,'readonly',False),identity=identity)

    def migrate(self,directory):
        if getattr(self,'_route',None) is not None:
            raise ValueError('USE_POSTGRES_MIGRATIONS')
        files=sorted(directory.glob('[0-9][0-9][0-9]_*.sql'))
        if not files:raise ValueError('MIGRATIONS_MISSING')
        with self.connect() as db:
            # SQLite may return BUSY immediately while another connection changes
            # the journal mode, even with busy_timeout. Bound only this local setup retry.
            deadline=time.monotonic()+5
            while True:
                try:
                    if db.execute('PRAGMA journal_mode=WAL').fetchone()[0]!='wal':raise ValueError('WAL_REQUIRED')
                    break
                except sqlite3.OperationalError as exc:
                    if (getattr(exc,'sqlite_errorcode',0)&255) not in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED) or time.monotonic()>=deadline:raise
                    time.sleep(.025)
            # Recheck the version only after acquiring the single writer lock.
            db.execute('BEGIN IMMEDIATE')
            current_version=db.execute('PRAGMA user_version').fetchone()[0]
            db.execute('CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY,name TEXT NOT NULL,sha256 TEXT NOT NULL,applied_at REAL NOT NULL)')
            applied={v:(n,h) for v,n,h in db.execute('SELECT version,name,sha256 FROM schema_migrations')}
            available={int(p.name[:3]) for p in files}
            if set(applied)-available or current_version>max(available):raise ValueError('DATABASE_SCHEMA_NEWER_THAN_SOURCE')
            if current_version!=max(applied,default=0):raise ValueError('DATABASE_MIGRATION_VERSION_MISMATCH')
            if sorted(available)!=list(range(1,len(files)+1)):raise ValueError('MIGRATION_SEQUENCE_INVALID')
            for p in files:
                version=int(p.name[:3]);script=p.read_text();digest=hashlib.sha256(script.encode()).hexdigest()
                if version in applied:
                    if applied[version]!=(p.name,digest):raise ValueError('APPLIED_MIGRATION_CHANGED')
                    continue
                for statement in statements(script):db.execute(statement)
                db.execute('INSERT INTO schema_migrations VALUES(?,?,?,?)',(version,p.name,digest,time.time()))
            db.execute('PRAGMA user_version='+str(max(available)))
            if db.execute('PRAGMA foreign_key_check').fetchone():raise ValueError('MIGRATION_FOREIGN_KEY_FAILURE')

    def status(self):
        if getattr(self,'_route',None) is not None:
            return self._route.status()
        with self.connect() as db:
            result={name:db.execute('PRAGMA '+name).fetchone()[0]
                    for name in ('user_version','journal_mode','foreign_keys','busy_timeout','synchronous')}
            present={row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            result['tables']={name:db.execute('SELECT COUNT(*) FROM '+name).fetchone()[0] if name in present else None for name in LOGICAL_TABLES}
            result['foreign_key_errors']=len(db.execute('PRAGMA foreign_key_check').fetchall())
            result['integrity_check']=[row[0] for row in db.execute('PRAGMA integrity_check')]
            result['migration_versions']=[v for (v,) in db.execute('SELECT version FROM schema_migrations ORDER BY version')] if 'schema_migrations' in present else []
        return result

    def backup(self,destination):
        if getattr(self,'_route',None) is not None:
            if self._route.group!='main':
                raise ValueError('BACKUP_FROM_MAIN_ONLY')
            from ravora.postgres.backup import backup
            return backup(self._route.store(True),destination)
        destination=Path(destination)
        destination.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        fd=os.open(destination,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600);os.close(fd)
        try:
            # Online backup includes committed WAL pages and leaves source journaling alone.
            with self.connect() as source, closing(sqlite3.connect(destination)) as target:
                source.backup(target,pages=128,sleep=.01)
                if target.execute('PRAGMA integrity_check').fetchone()[0]!='ok':raise ValueError('BACKUP_INTEGRITY_FAILED')
                if target.execute('PRAGMA foreign_key_check').fetchone():raise ValueError('BACKUP_FOREIGN_KEY_FAILURE')
        except BaseException:
            # Preserve the failed copy for diagnosis; never overwrite an earlier backup.
            raise
        return {'file':destination.name,'bytes':destination.stat().st_size,
                'sha256':hashlib.sha256(destination.read_bytes()).hexdigest(),
                'created_at':dt.datetime.now(dt.timezone.utc).isoformat()}
