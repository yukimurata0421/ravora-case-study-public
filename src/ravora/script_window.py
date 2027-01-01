"""準備済み原稿の空振りを省く。候補が残った時は従来の権限付きビューをそのまま照会する。"""

from collections import Counter
from hashlib import blake2b
import os
import sqlite3
import time

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from ravora import voice_trace

# 元の照合対象はPostgreSQLでlowerしたJSONBの文字列。原稿はRedisへ渡さない。
_QUERY = """SELECT left(lower(title||' '||sentences::text),8193)
            FROM ray_console_scripts LIMIT 2049"""
_STAMP = 'SELECT epoch FROM ray_script_window_v1()'
_TTL = 900
_PAGES = 256
_SIZE = 2048


class ScriptWindow:
    """2文字組が原稿全体のどこにもない時だけ除外。同じ位置への衝突は照会が残るだけ。"""

    def __init__(self, candidates):
        self.cache = candidates.cache
        self.cipher = AESGCM(AESGCM.generate_key(bit_length=256))
        self.secret = os.urandom(32)
        self.key = self.cache.prefix + 'scripts:' + self.cache.opaque(candidates.owner)
        self.ready = None
        self.stats = Counter()

    def _address(self, pair):
        raw = blake2b(pair.encode(), key=self.secret, digest_size=4).digest()
        return raw[0], int.from_bytes(raw[1:3], 'big') % _SIZE, 1 << (raw[3] % 8)

    def prepare(self, store):
        try:
            with store.connect() as db:
                db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
                db.execute("SET LOCAL statement_timeout='350ms'")
                db.execute("SET LOCAL lock_timeout='70ms'")
                version = db.execute(_STAMP).fetchone()
                texts = db.execute(_QUERY).fetchall() if version else ()
        except sqlite3.Error:
            self.stats['unavailable'] += 1
            return
        if not texts or len(texts) > 2048:
            return
        lines = [t for t, in texts if t]
        if not lines or max(map(len, lines)) > 8192 or sum(map(len, lines)) > 2_000_000:
            return
        bits = [bytearray(_SIZE) for _ in range(_PAGES)]
        for line in lines:
            for pair in set(line[i:i+2] for i in range(len(line)-1)):
                page, index, mask = self._address(pair)
                bits[page][index] |= mask
        self._save(version[0], bits)

    def _save(self, epoch, pages):
        values = {}
        for i, page in enumerate(pages):
            nonce = os.urandom(12)
            values[i] = nonce + self.cipher.encrypt(nonce, bytes(page), epoch.bytes + bytes([i]))

        def update(db):
            with db.pipeline(transaction=True) as tx:
                tx.delete(self.key)
                tx.hset(self.key, mapping=values)
                tx.expire(self.key, _TTL)
                return tx.execute()[-1]

        if self.cache.call('script_store', update):
            self.ready = (epoch, time.monotonic())
            self.stats['stored'] += 1

    def _read(self, epoch, fields):
        blobs = self.cache.call('script_test', lambda db: db.hmget(self.key, fields))
        if not blobs or len(blobs) != len(fields):
            return
        pages = {}
        for field, raw in zip(fields, blobs, strict=True):
            if not isinstance(raw, bytes) or len(raw) != _SIZE + 28:
                return
            try:
                pages[field] = self.cipher.decrypt(raw[:12], raw[12:], epoch.bytes + bytes([field]))
            except InvalidTag:
                return
        return pages

    def absent(self, db, terms):
        began = time.monotonic()
        ready = self.ready
        if (not ready or began - ready[1] >= _TTL or not terms or len(terms) > 12
                or any(not isinstance(t, str) or len(t) < 2 for t in terms)):
            return False
        # 1語につき最大3点。複数語はORなので、全語で「必ず含まれない」証拠が必要。
        addresses = [[self._address(t[i:i+2]) for i in sorted({0, (len(t)-2)//2, len(t)-2})] for t in terms]
        fields = sorted({p for word in addresses for p, _, _ in word})
        pages = self._read(ready[0], fields)
        if not pages:
            self.stats['fallback'] += 1
            return False
        if any(all(pages[p][i] & mask for p, i, mask in word) for word in addresses):
            self.stats['possible'] += 1
            return False
        # 権限や原稿状態をRedisから推測しない。削除や追加が一つでもあれば原本に戻る。
        try:
            with db.connection.transaction():
                current = db.execute(_STAMP).fetchone()
        except sqlite3.Error:
            current = None
        if not current or current[0] != ready[0]:
            self.stats['stale'] += 1
            self.ready = None
            return False
        self.stats['absent'] += 1
        voice_trace.mark('db_cache', 0, round((time.monotonic()-began)*1000, 3), 2)
        return True


class LocalScriptIndex(ScriptWindow):
    """1プロセス内でしか使わない原稿の不在判定用。原稿、質問、利用者IDは保存しない。"""

    def _save(self, epoch, pages):
        self.pages = tuple(map(bytes, pages))
        self.ready = (epoch, time.monotonic())
        self.stats['stored'] += 1

    def _read(self, epoch, fields):
        return self.pages
