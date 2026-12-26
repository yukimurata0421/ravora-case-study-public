"""枠内の放送文だけを一時テーブルに置く。投稿・検索ベクトルは保存しない。"""

import struct

import psycopg
from psycopg.adapt import Dumper
from psycopg.pq import Format


class _Encoded(bytes):
    """pgvectorのバイナリ形式。一般のbyteaパラメータとは型を分ける。"""


def _encoded(vector):
    import numpy as np

    if vector.shape != (384,) or not np.isfinite(vector).all():
        raise ValueError('INVALID_ARTICLE_VECTOR')
    return _Encoded(struct.pack('!HH', 384, 0) + vector.astype('>f4', copy=False).tobytes())


class Vectors:
    """候補は時刻・再生確認で最大160文に絞り、正規化済みベクトルを全件内積で比較する。"""

    def __init__(self, target, *, cache=None):
        self.cache = cache
        # 専用接続内の一時表だけを使う。ここに本文や問い合わせのベクトルを保持しない。
        self.resident = set()
        self.db = psycopg.connect(**target.params(), autocommit=True)
        try:
            (vector_oid,) = self.db.execute("SELECT 'public.vector'::regtype::oid").fetchone()

            class VectorDumper(Dumper):
                oid = vector_oid
                format = Format.BINARY

                def dump(self, value):
                    return value

            self.db.adapters.register_dumper(_Encoded, VectorDumper)
            self.db.execute("""CREATE TEMPORARY TABLE article_vectors (
                key bytea PRIMARY KEY CHECK (octet_length(key)=32),
                embedding public.vector(384) NOT NULL) ON COMMIT PRESERVE ROWS""")
        except BaseException:
            self.db.close()
            raise

    def contains(self, key):
        if key in self.resident:
            return True
        snapshot = self.cache.vector(key) if self.cache is not None else None
        if snapshot is None:
            return False
        self._insert(key, snapshot)
        return True

    def add(self, key, vector):
        self._insert(key, vector)
        if self.cache is not None:
            self.cache.cache_vector(key, vector)

    def _insert(self, key, vector):
        self.db.execute(
            """INSERT INTO pg_temp.article_vectors VALUES (%s,%s::public.vector)
                           ON CONFLICT (key) DO NOTHING""",
            (key, _encoded(vector)),
        )
        self.resident.add(key)

    def lookup(self, keys):
        return self.resident.intersection(keys)

    def scores(self, keys, cached, query):
        if cached != set(keys):
            raise ValueError('INCOMPLETE_ARTICLE_VECTORS')
        rows = self.db.execute(
            """SELECT key,-(embedding OPERATOR(public.<#>) %s::public.vector)
                    FROM pg_temp.article_vectors WHERE key=ANY(%s::bytea[])""",
            (_encoded(query), keys),
        )
        scores = dict(rows)
        if len(scores) != len(cached):
            raise ValueError('INCOMPLETE_ARTICLE_VECTORS')
        return [scores[key] for key in keys]
