"""別ファイルで運用していたニュース・企画の読み取りと、同一トランザクションでの照合。"""

from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
import re

from ravora import database
from ravora.postgres.migration import _check, _digest, _memory, _require


from ravora.postgres.layout import _TABLES


@dataclass(frozen=True)
class Archive:
    group: str
    slot: int | None
    data: object


def paths(directory):
    """想定するファイル名だけ。旧原稿庫、話題、企画の欠落を空の新規DBで補わない。"""
    root = Path(directory).resolve(strict=True)
    yield 'world', None, root / 'world_topics.sqlite3'
    yield 'desk', None, root / 'desk_topics.sqlite3'
    yield 'news', 0, root / 'ja-news-bank.sqlite3'
    for group, name in (
        ('profile', 'developer-profile/notes.sqlite3'),
        ('background', 'ja-reviewed-backgrounds.sqlite3'),
    ):
        path = root / name
        if path.parent.is_symlink() or path.is_symlink():
            raise ValueError('ARCHIVE_SYMLINK')
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        yield group, None, path
    from ravora.twitch_privacy import _private_file

    privacy = root / 'conversation.sqlite3.twitch-privacy.sqlite3'
    try:
        _private_file(privacy)
    except FileNotFoundError:
        pass
    else:
        yield 'privacy', None, privacy
    for path in sorted(root.glob('conversation.sqlite3.luna-news-*.sqlite3')):
        match = re.fullmatch(r'conversation\.sqlite3\.luna-news-([1-9]\d{8,11})\.sqlite3', path.name)
        _require(match, 'UNRECOGNIZED_NEWS_BANK')
        yield 'news', int(match[1]), path


@contextmanager
def archives(directory):
    """各ファイルを読み取り専用で取得する。ファイル間で同時点を要する切替は書込停止後に行う。"""
    captured = []
    with ExitStack() as stack:
        for group, slot, path in paths(directory):
            _require(not path.is_symlink(), 'ARCHIVE_SYMLINK')
            frozen = stack.enter_context(closing(_memory()))
            with database.Database.existing(path).connect() as db:
                db.execute('PRAGMA query_only=ON')
                db.execute('BEGIN')
                db.backup(frozen, pages=128)
            if group == 'world':
                _check(frozen, database.MIGRATIONS / 'world_topics', 3)
            else:
                _require(
                    frozen.execute('PRAGMA user_version').fetchone() == (0,)
                    and frozen.execute('PRAGMA quick_check').fetchall() == [('ok',)],
                    'ARCHIVE_INTEGRITY',
                )
            frozen.execute('PRAGMA query_only=ON')
            captured.append(Archive(group, slot, frozen))
        yield tuple(captured)


def copy_archives(target, snapshots):
    counts = {}
    seen = set()
    for archive in snapshots:
        group, slot, db = archive.group, archive.slot, archive.data
        _require((group, slot) not in seen and group in _TABLES, 'INVALID_ARCHIVE')
        seen.add((group, slot))
        _require(
            (group == 'news' and type(slot) is int and slot >= 0) or (group != 'news' and slot is None),
            'ARCHIVE_BINDING',
        )
        _require(db.execute('PRAGMA query_only').fetchone() == (1,), 'ARCHIVE_READ_ONLY_REQUIRED')
        tables = {
            n
            for (n,) in db.execute(
                "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }
        allowed = _TABLES[group]
        _require(tables == set(allowed) or group == 'news' and tables == set(allowed[:-1]), 'ARCHIVE_TABLES')
        for name in allowed:
            if name not in tables:
                continue
            table = f'{group}_{name}'
            columns = [
                n
                for (n,) in target.execute(
                    """SELECT column_name FROM information_schema.columns
                WHERE table_schema=current_schema() AND table_name=%s ORDER BY ordinal_position""",
                    (table,),
                )
            ]
            info = db.execute(f'PRAGMA table_xinfo({name})').fetchall()
            fields = [row[1] for row in info]
            if table == 'world_sessions':
                fields.append('rowid')
            keys = [row[1] for row in sorted(info, key=lambda r: r[5]) if row[5]]
            _require(keys and columns == fields + (['bank'] if group == 'news' else []), 'ARCHIVE_COLUMNS')
            names = ','.join(fields)
            order = ','.join(keys)
            initial = db.execute(f'SELECT {names} FROM {name} ORDER BY {order}')
            if group == 'news':
                target.execute("SELECT set_config('ray.news_bank',%s,true)", (str(slot),))
            with target.cursor().copy(f'COPY {table} ({names}) FROM STDIN') as writer:
                expected = _digest(initial, writer.write_row)
            clause = 'WHERE bank=%s' if group == 'news' else ''
            params = (slot,) if group == 'news' else ()
            with target.cursor(name='verify_archive') as cursor:
                cursor.execute(f'SELECT {names} FROM {table} {clause} ORDER BY {order}', params)
                _require(_digest(cursor) == expected, 'ARCHIVE_ROW_MISMATCH')
            counts[table] = counts.get(table, 0) + expected[0]
    for name, key in (('world_polls', 'id'), ('world_sessions', 'rowid')):
        if name in counts:
            target.execute(f"""SELECT setval(pg_get_serial_sequence('{name}','{key}'),
                greatest(coalesce(max({key}),0),1), coalesce(max({key}),0)>0) FROM {name}""")
    for table, count in counts.items():
        _require(target.execute(f'SELECT count(*) FROM {table}').fetchone() == (count,), 'ARCHIVE_TOTAL')
        target.execute(f'ANALYZE {table}')
    return counts
