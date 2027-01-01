"""本人の発話元の確認を、取消後や異常時に使い回さない。"""
from contextlib import contextmanager
import sqlite3
from types import SimpleNamespace
import unittest

from ravora import voice_source


class Basic(unittest.TestCase):
    def test_sqlite_and_session_without_allowance(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript("""
        CREATE TABLE conversation_turns(turn_id TEXT PRIMARY KEY,status TEXT,source_event_id TEXT);
        CREATE TABLE source_events(id TEXT PRIMARY KEY,is_deleted INTEGER,raw_purged_at REAL);
        INSERT INTO conversation_turns VALUES('one','accepted','event');
        INSERT INTO source_events VALUES('event',0,NULL);
        """)
        store = SimpleNamespace(connect=lambda: db, console_allowance=True)
        self.assertTrue(voice_source.available(store, 'one'))
        db.execute("UPDATE conversation_turns SET status='cancelled'")
        self.assertFalse(voice_source.available(store, 'one'))
        db.execute("DELETE FROM source_events")
        self.assertFalse(voice_source.available(store, 'one'))

        @contextmanager
        def ordinary():
            yield SimpleNamespace(execute=db.execute, voice_source_status=lambda _: self.fail('not a private session'))
        self.assertFalse(voice_source.available(SimpleNamespace(connect=ordinary), 'one'))
