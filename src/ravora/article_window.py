"""隔離開発用。放送済み記事の先頭を会話の開始前だけRedisに準備する。"""

from collections import Counter
import json
import math
import os
import sqlite3
import struct
import time

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from ravora import developer_reference, voice_trace

# 専用プロセスごとに最大6 MiB。暗号文も含めた上限。平常時の直近128件は約1 MiB。
SLOTS = 128
MAX_BYTES = 48 * 1024
TTL = 900
_BATCH = 24
_STAMP = 'SELECT epoch,checked_at,valid_through FROM ray_article_window_v1()'
_RECENT = """SELECT spoken,title,passage,lower(title||' '||passage)
             FROM ray_console_articles ORDER BY spoken DESC LIMIT ?"""


class ArticleWindow:
    """同じ発話時刻が複数あるときは原本を使う。発話、検索語、本人の履歴は保存しない。"""

    def __init__(self, candidates):
        self.candidates = candidates
        self.cache = candidates.cache
        self.cipher = AESGCM(AESGCM.generate_key(bit_length=256))
        self.stats = Counter()
        self.key = self.cache.prefix + 'articles:' + self.cache.opaque(candidates.owner)
        self.ready = None

    def _field(self, clock):
        return self.cache.opaque(struct.pack('!d', clock))

    def prepare(self, store):
        # 読み取りのトランザクションを閉じてから長い文の検査と暗号化を行う。
        try:
            with store.connect() as db:
                db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
                db.execute("SET LOCAL statement_timeout='350ms'")
                db.execute("SET LOCAL lock_timeout='70ms'")
                stamp = db.execute(_STAMP).fetchone()
                records = db.execute(_RECENT, (SLOTS + 1,)).fetchall() if stamp else ()
        except sqlite3.Error:
            self.stats['unavailable'] += 1
            return
        if stamp:
            self._save(stamp, records)

    def _save(self, stamp, records):
        epoch, checked, expiry = stamp
        counts = Counter(row[0] for row in records)
        values = {}
        for at, title, text, folded in records[:SLOTS]:
            if (not math.isfinite(at) or counts[at] != 1 or not isinstance(title, str)
                    or not isinstance(text, str) or not isinstance(folded, str)):
                continue
            raw = json.dumps([title, text, folded], ensure_ascii=False, separators=(',', ':')).encode()
            if (len(raw) + 28 > MAX_BYTES or not developer_reference.safe(title)
                    or (text and not developer_reference.safe(text))):
                continue
            field = self._field(at)
            nonce = os.urandom(12)
            values[field] = nonce + self.cipher.encrypt(nonce, raw, epoch.bytes + field.encode())

        if not values:
            return

        def update(db):
            # スロットを使い回す。書き込み拒否時も読み出しは必ず原本に戻る。
            with db.pipeline(transaction=True) as tx:
                tx.delete(self.key)
                tx.hset(self.key, mapping=values)
                tx.expire(self.key, TTL)
                return tx.execute()[-1]

        if self.cache.call('article_body_write', update):
            self.ready = (epoch, checked, expiry, time.monotonic(), frozenset(values))
            self.stats['stored'] += len(values)

    def rows(self, db, condition, read):
        ready = self.ready
        if not ready or time.monotonic() - ready[3] >= TTL:
            return read(self.candidates.select(db, condition))
        # 原本の権限・索引世代・時刻を候補と同じSQL文で確認する。権限をキャッシュしない。
        found = self.candidates.resolve(db, condition, window=True)
        if found is None:
            self.stats['fallback'] += 1
            return read()
        clocks, epoch, checked = found
        _, start, end, _, available = ready
        if epoch != ready[0] or checked < start or (end is not None and checked >= end):
            self.stats['stale'] += 1
            self.ready = None
            return read(clocks)
        if not clocks or len(clocks) > _BATCH:
            self.stats['outside'] += 1
            return read(clocks)
        fields = [self._field(at) for at in clocks]
        if not available.issuperset(fields):
            self.stats['outside'] += 1
            return read(clocks)
        began = time.monotonic()
        blobs = self.cache.call('article_body_read', lambda client: client.hmget(self.key, fields))
        if not blobs or len(blobs) != len(fields) or not all(blobs):
            self.stats['miss'] += 1
            return read(clocks)
        rows = []
        for at, field, raw in zip(clocks, fields, blobs, strict=True):
            if not isinstance(raw, bytes) or not 28 < len(raw) <= MAX_BYTES:
                self.stats['invalid'] += 1
                return read(clocks)
            try:
                payload = self.cipher.decrypt(raw[:12], raw[12:], epoch.bytes + field.encode())
            except InvalidTag:
                self.stats['invalid'] += 1
                return read(clocks)
            title, text, folded = json.loads(payload)
            # lower() は準備時に従来と同じDBで行う。2文字組の順違い・衝突をここで除く。
            if not condition.terms or any(term in folded for term in condition.terms):
                rows.append((at, title, text))
        # 個別のRedis読取に加え、照合を終えて実際に使えた場合だけを記録する。
        self.stats['reused'] += 1
        voice_trace.mark('db_cache', len(rows), round((time.monotonic()-began)*1000, 3), 4)
        return sorted(rows, reverse=True)
