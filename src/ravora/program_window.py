"""本人用音声の番組集計と配信実績。許可と世代は照合のたびに限定ビュー側で確認する。"""

from collections import Counter
import hashlib
import json
import os
import sqlite3
import threading
import time
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from ravora import developer_reference, voice_trace


_STAMP = """SELECT epoch FROM ray_shared.ray_program_window_v1()
            WHERE current_schema()='ray_shared'
              AND to_regclass('ray_console_broadcasts')='ray_shared.ray_console_broadcasts'::regclass
              AND to_regclass('ray_console_results')='ray_shared.ray_console_results'::regclass"""
_ACCEPTED = """ AND EXISTS (
    SELECT 1 FROM developer_inputs WHERE id=? AND session=? AND source_event_id=?
    AND input_state='accepted' AND kind='audio' AND mode='cloud')"""
_TTL = 60
_MAX_BYTES = 16384


class ProgramWindow:
    """1条件につき集計3枠と実績最大3枠。質問、本人履歴、費用、企画、権限は保存しない。"""

    stamp = _STAMP

    def __init__(self, candidates):
        self.cache = candidates.cache
        self.owner = candidates.owner
        self.stats = Counter()
        self.cipher = AESGCM(AESGCM.generate_key(bit_length=256))

    def _epoch(self, db, preview, source_id):
        sql, args = self.stamp, ()
        if preview is not None and source_id is not None:
            sql += _ACCEPTED
            args = (preview.input_id, preview.session, source_id)
        try:
            # 追加関数の撤去中にも元のビュー照会を続けられるよう保存点を置く。
            with db.connection.transaction():
                row = db.execute(sql, args).fetchone()
                return self._version(row) if row else None
        except sqlite3.Error:
            return None

    def _version(self, row):
        return row[0]

    def _address(self, condition, epoch):
        digest = self.cache.opaque(json.dumps([self.owner, condition], separators=(',', ':')))
        # 最大16枠。衝突・遅着・入れ替え時にも条件全体と世代を認証できるものだけを読む。
        return self.cache.prefix + 'program:v1:' + digest[0], epoch.bytes + digest.encode()

    def _read(self, key, aad):
        raw = self.cache.call('program_read', lambda client: client.get(key))
        if not isinstance(raw, bytes) or not 28 < len(raw) <= _MAX_BYTES:
            return None
        try:
            data = self.cipher.decrypt(raw[:12], raw[12:], aad)
        except InvalidTag:
            return None
        started, rows = json.loads(data)
        if 0 <= time.monotonic() - started < _TTL:
            return rows
        return None

    def _save(self, key, aad, started, rows):
        data = json.dumps([started, rows], ensure_ascii=False, separators=(',', ':')).encode()
        if len(data) + 28 <= _MAX_BYTES:
            nonce = os.urandom(12)
            value = nonce + self.cipher.encrypt(nonce, data, aad)
            self.cache.call('program_write', lambda client: client.set(key, value, ex=_TTL))

    def rows(self, db, broadcasts, span, read, preview, source_id):
        started = time.monotonic()
        condition = (broadcasts, tuple(span) if span else None)
        # 先読みの取得、確定、送信前照合で毎回同じ検査を行う。0件の場合も省略しない。
        epoch = self._epoch(db, preview, source_id)
        if preview is not None:
            saved = preview.take_program(self, condition, epoch, source_id)
            if saved is not None:
                self.stats['preview'] += 1
                voice_trace.mark('db_cache', len(saved), round((time.monotonic()-started)*1000, 3), 9)
                return saved
        if epoch is None:
            self.stats['fallback'] += 1
            voice_trace.mark('db_fallback', 0, 0, 8)
            return None

        # Redis のない本人用でも同一発話の再照合には世代を使える。
        # 発話を越えて集計や本文を保存せず、世代が違えば常に限定ビューから取り直す。
        rows = None
        if self.cache is not None:
            key, aad = self._address(condition, epoch)
            rows = self._read(key, aad)
        if rows is None:
            self.stats['direct'] += 1
            rows = list(read())
            if not all(developer_reference.safe(row['text']) for row in rows):
                return rows
            if self.cache is not None:
                self._save(key, aad, started, rows)
        else:
            self.stats['redis'] += 1
            voice_trace.mark('db_cache', len(rows), round((time.monotonic()-started)*1000, 3), 8)
        if preview is not None and source_id is None:
            preview.save_program(self, condition, epoch, started, rows)
        return rows


class SnapshotProgramWindow(ProgramWindow):
    """共有DBに更新フックを足さない本人用。無関係な更新でも読取時点が変われば再検索。"""

    # 表の件数や最終更新時刻ではなく、未確定のトランザクションを含む可視性を比較する。
    # 接続先、起動世代、両ビュー、権限を照合。同じストアの読取専用トランザクションに限定。
    _identity = """concat_ws('|', current_database(),
            extract(epoch FROM pg_postmaster_start_time()),
            'ray_shared.ray_console_broadcasts'::regclass::oid,
            'ray_shared.ray_console_results'::regclass::oid)"""
    stamp = f"""
        SELECT {_identity}, snapshot::text
        FROM pg_catalog.pg_current_snapshot() AS snap(snapshot)
        WHERE current_user='ray_console' AND current_schema()='ray_shared'
          AND current_setting('transaction_isolation')='repeatable read'
          AND current_setting('transaction_read_only')='on' AND NOT pg_is_in_recovery()
          AND to_regclass('ray_console_broadcasts')='ray_shared.ray_console_broadcasts'::regclass
          AND to_regclass('ray_console_results')='ray_shared.ray_console_results'::regclass
          AND has_table_privilege(current_user,'ray_shared.ray_console_broadcasts','SELECT')
          AND has_table_privilege(current_user,'ray_shared.ray_console_results','SELECT')"""

    # 本人用の準備・予約の2取引に限定。プールで再利用した接続の未報告分を
    # 混ぜないよう、同じ取引の書き込み前後を照合。変更表の情報は外へ出さない。
    _ledger = f"""
        SELECT {_identity}, pg_current_xact_id_if_assigned()::text,
               coalesce(sum(n_tup_ins+n_tup_upd) FILTER (WHERE relid='ray_shared.provider_calls'::regclass),0),
               coalesce(sum(n_tup_ins+n_tup_upd) FILTER (WHERE relid='ray_shared.api_usage'::regclass),0),
               array_agg(ARRAY[relid::bigint,n_tup_ins,n_tup_upd,n_tup_del] ORDER BY relid)
                 FILTER (WHERE relid NOT IN ('ray_shared.provider_calls'::regclass,'ray_shared.api_usage'::regclass))
        FROM pg_catalog.pg_stat_xact_user_tables
        WHERE n_tup_ins+n_tup_upd+n_tup_del>0
        HAVING current_user='ray_console' AND current_schema()='ray_shared'
           AND current_setting('track_counts')='on'
           AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_trigger
                WHERE tgrelid IN ('ray_shared.provider_calls'::regclass,'ray_shared.api_usage'::regclass)
                  AND tgdeferrable AND NOT tgisinternal)"""

    def __init__(self, candidates):
        super().__init__(candidates)
        self._lock = threading.Lock()
        self._recent = ()
        self._until = 0

    @classmethod
    def attach_local(cls, store):
        """B3 の未索引ビュー専用。自分で確定を確認した料金取引だけを区別する。"""
        if (not getattr(store, 'owner_b3', False) or getattr(store, 'program_window', None)
                or not getattr(store, 'console_owner', None)
                or getattr(getattr(store, 'empty_documents', None), 'owner', None) != store.console_owner):
            return
        from types import SimpleNamespace
        store.program_window = cls(SimpleNamespace(owner=store.console_owner, cache=None))

    def ledger_start(self, db):
        if time.monotonic() >= self._until:
            return None
        try:
            with db.connection.transaction():
                return db.execute(self._ledger).fetchone()
        except sqlite3.Error:
            # 付加情報を確認できない場合も予約自体の処理はそのまま続ける。
            return None

    def ledger_write(self, db, before):
        if before and before[1] is None:
            after = self.ledger_start(db)
            if (after and after[1] and after[0] == before[0] and after[4] == before[4]
                    and after[2] > before[2] and after[3] > before[3]):
                return after[0], int(after[1])

    def committed(self, receipt):
        if receipt:
            with self._lock:
                self._recent = (*self._recent[-7:], receipt)

    def _version(self, row):
        identity, snapshot = row
        low, high, pending = snapshot.split(':', 2)
        # 未完了の取引を含む時は文字列全体の一致だけを許す。空の可視性範囲でも
        # 直前のXIDから連続して自分で成功を確認した台帳更新だけを遡る。
        with self._lock:
            self._until = time.monotonic() + 8
            if not pending and low == high:
                edge = int(high)
                while (identity, edge - 1) in self._recent:
                    edge -= 1
                snapshot = f'{edge}:{edge}:'
        return UUID(bytes=hashlib.sha256(f'{identity}|{snapshot}'.encode()).digest()[:16])
