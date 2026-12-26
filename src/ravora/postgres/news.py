"""旧原稿と各日本語枠を分離する。送信済み回答の検証・再利用はLunaBankの手順を共用。"""

from contextlib import contextmanager

from ravora.luna_news import LunaBank
from ravora.postgres.store import Session


class _NewsSession(Session):
    # Bankの二重withの内側。外側のプールに必ず例外を渡してロールバックする。
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, statement, params=(), **kwargs):
        from ravora.llm.news import DECISIONS

        if statement == DECISIONS:
            statement = 'SELECT source,slot,status,choice,audit,reason FROM feature_decisions LIMIT 0'
        elif statement.startswith('INSERT OR REPLACE INTO stories('):
            statement = (
                statement.replace('INSERT OR REPLACE', 'INSERT', 1)
                + """
                ON CONFLICT(bank,slot,pickup) DO UPDATE SET
                    url=excluded.url,revision=excluded.revision,article=excluded.article,status=excluded.status,
                    reason=excluded.reason,listed=excluded.listed,prepared=excluded.prepared,
                    category=excluded.category,deep=0"""
            )
        elif statement.startswith('INSERT INTO stories('):
            statement = statement.replace('ON CONFLICT(slot,pickup)', 'ON CONFLICT(bank,slot,pickup)')
        elif statement.startswith('INSERT OR IGNORE INTO responses VALUES'):
            statement = statement.replace(
                'responses VALUES', 'responses(revision,request,value,created) VALUES'
            )
        return super().execute(statement, params, **kwargs)


class NewsBank(LunaBank):
    def _storage(self, speech_store):
        if speech_store is not self.store:
            raise ValueError('SHARED_HISTORY_REQUIRED')
        self.speech_store = self.store
        self.path = None

    @contextmanager
    def connect(self, *, timeout=30):
        with self.store.connect() as parent:
            db = _NewsSession(parent.connection)
            db.execute("SELECT set_config('ray.news_bank',?,true)", (str(self.slot),))
            yield db
