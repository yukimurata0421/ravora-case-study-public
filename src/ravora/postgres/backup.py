"""運用中の一貫した論理バックアップ。別台帳への切り戻しは rollback.export_sqlite が担当する。"""

from datetime import datetime, timezone
from hashlib import file_digest
import os
from pathlib import Path
import subprocess


def backup(store, destination):
    dest = Path(destination)
    target = store.target
    params = target.params()
    if (
        target.database != 'ray_runtime'
        or target.schema != 'ray_shared'
        or params['user'] == 'ray_console'
        or target.directory.name != 'pg'
        or dest.suffix != '.dump'
    ):
        raise ValueError('POSTGRES_BACKUP_TARGET_REQUIRED')
    admin = target.directory.parent
    engine = admin / 'engine/pg/usr/lib'
    programs = engine / 'postgresql/18/bin'
    for cmd in ('pg_dump', 'pg_restore'):
        tool = programs / cmd
        if tool.resolve(strict=True) != tool or not tool.is_file():
            raise ValueError('BACKUP_TOOL_UNAVAILABLE')
    env = dict(
        LD_LIBRARY_PATH=str(engine / 'x86_64-linux-gnu'),
        LC_ALL='C',
        PGCONNECT_TIMEOUT='4',
        PGREQUIREPEER=params['requirepeer'],
        PGPASSFILE=params['passfile'],
    )
    store.status()
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if dest.parent.resolve() != dest.parent or dest.is_relative_to(admin):
        raise ValueError('BACKUP_PATH_CONFLICT')
    pending = dest.with_suffix('.dump.partial')
    if os.path.lexists(dest):
        raise FileExistsError(dest)
    # 失敗時は未完の出力だけを残し、完了名で不完全なデータを見せない。
    with os.fdopen(os.open(pending, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), 'w+b') as f:
        subprocess.run(
            [
                programs / 'pg_dump',
                '-Fc',
                '-w',
                '--lock-wait-timeout=3s',
                '-h',
                params['host'],
                '-U',
                params['user'],
                '-p',
                str(target.port),
                target.database,
            ],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=f,
            timeout=300,
            check=True,
        )
        os.fsync(f.fileno())
        f.seek(0)
        subprocess.run([programs / 'pg_restore', '-f', '/dev/null'], env=env, stdin=f, timeout=300, check=True)
        f.seek(0)
        result = dict(
            file=dest.name,
            bytes=os.fstat(f.fileno()).st_size,
            sha256=file_digest(f, 'sha256').hexdigest(),
            created_at=datetime.now(timezone.utc).isoformat(),
            format='postgresql-custom',
        )
    os.link(pending, dest, follow_symlinks=False)
    pending.unlink()
    fd = os.open(dest.parent, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    return result
