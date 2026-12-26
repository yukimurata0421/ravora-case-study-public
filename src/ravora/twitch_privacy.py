"""Private Twitch preferences and authenticated deletion requests. No chat transcripts."""
from contextlib import closing
import hashlib
import os
import re
import sqlite3
import stat
import unicodedata

from ravora.database import sqlite_metadata
from ravora.gemini_memory import SOURCE_OPTOUT
from ravora.public_privacy import contact_details

COMMANDS = ('!ray-off', '!ray-on', '!ray-delete')
_REFUSE = re.compile(
    r'(?:保存|記録|記憶|保管|メモ)(?:は|を)?(?:しないで|しないように|しないこと|不要|禁止|しなくて|しないほうが)|'
    r'(?:残さ|覚え|覚えておか|覚えとか)ないで|覚えてほしくない|忘れて|オフレコ|ここだけの話|内緒|'
    r'(?:履歴|ログ|記録)(?:に|を)?残さないで|保存拒否')


def normalized(text):
    text = unicodedata.normalize('NFKC', text).casefold().replace('’', "'")
    return ' '.join(''.join(c for c in text if unicodedata.category(c) != 'Cf').split())


def private_message(text):
    value = normalized(text)
    return (contact_details(value) or bool(SOURCE_OPTOUT.search(value))
            or bool(_REFUSE.search(value.replace(' ', ''))) or value.startswith(COMMANDS))


def preferences_path(store):
    return store.path.with_name(store.path.name + '.twitch-privacy.sqlite3')


def _private_file(path, *, create=False):
    info = sqlite_metadata(path, create_mode=0o600 if create else None)
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid()
            or info.st_mode & 0o077):
        raise OSError('INVALID_TWITCH_PRIVACY_FILE')


SCHEMA = """CREATE TABLE IF NOT EXISTS preferences(
            viewer TEXT PRIMARY KEY, disabled INTEGER NOT NULL, published REAL NOT NULL);
CREATE TABLE IF NOT EXISTS requests(
            viewer TEXT, channel TEXT, requested REAL NOT NULL, received REAL NOT NULL,
            completed REAL, PRIMARY KEY(viewer,channel,requested));
"""


def _update(path, owner, channel, command, published, received):
    # Separate state keeps the shared conversation schema readable by previous releases.
    _private_file(path, create=True)
    with closing(sqlite3.connect(path, timeout=2)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        for statement in SCHEMA.strip().split(";"):
            if statement.strip():
                db.execute(statement)
        if command == '!ray-delete':
            db.execute("""INSERT OR IGNORE INTO requests(viewer,channel,requested,received)
                SELECT ?,?,?,? WHERE NOT EXISTS(SELECT 1 FROM requests WHERE viewer=? AND channel=?
                  AND completed IS NULL)""", (owner,channel,published,received,owner,channel))
        db.execute("""INSERT INTO preferences VALUES(?,?,?) ON CONFLICT(viewer) DO UPDATE SET
            disabled=excluded.disabled, published=excluded.published
            WHERE excluded.published>published OR (excluded.published=published AND excluded.disabled=1)""",
            (owner, int(command != '!ray-on'), published))
        return db.execute('SELECT disabled,published FROM preferences WHERE viewer=?', (owner,)).fetchone()


def preferences_for(store, viewers):
    """Read the affected accounts once under the inbox writer lock."""
    if getattr(store, '_route', None) is not None:
        store = store._route.store(readonly=True)
    if hasattr(type(store),'privacy_preferences'):
        return store.privacy_preferences(viewers)
    path = preferences_path(store)
    try:
        _private_file(path)
    except FileNotFoundError:
        return {}
    with closing(sqlite3.connect(path.absolute().as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
        placeholders = ','.join('?' for _ in viewers)
        rows = db.execute(f'SELECT viewer,disabled,published FROM preferences WHERE viewer IN ({placeholders})',
                          tuple(viewers))
        return {viewer: (disabled, stamp) for viewer, disabled, stamp in rows}


def held(store, comment, received, ttl, *, live, preferences=None):
    """Called under the inbox writer lock, before admission, moderation and archiving."""
    value = normalized(comment.text)
    if value in COMMANDS:
        # No parameters, display-name lookup, alternate owner or startup history.
        if (live and re.fullmatch('[0-9]+', comment.author_id) and re.fullmatch('[0-9]+', comment.stream_id)
                and -5 <= received - comment.published_at < ttl):
            args = (comment.viewer,comment.stream_id,value,comment.published_at,received)
            if getattr(store, '_route', None) is not None:
                store = store._route.store(readonly=False)
            if hasattr(type(store),'privacy_command'):
                current = store.privacy_command(*args)
            else:
                current = _update(preferences_path(store),*args)
            if preferences is not None:
                preferences[comment.viewer] = current
        return True
    if private_message(value) or contact_details(comment.display_name):
        return True
    if not live:
        return False
    if preferences is None:
        preferences = preferences_for(store, [comment.viewer])
    pref = preferences.get(comment.viewer)
    return bool(pref and (pref[0] or comment.published_at <= pref[1]))


def request_id(viewer, channel, requested):
    return hashlib.sha256(f'{viewer}/{channel}/{requested}'.encode()).hexdigest()[:24]
