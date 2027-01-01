"""本人用Lunaの送信後精算。入力処理・音声・発話の有無に依存しない。

送信前に既存の上限検査とPostgreSQL予約が必須。再送、予約の返却、
結果不明の補完はしない。未精算の明細は永続化し、PGコミット後だけ除く。
"""
import asyncio
from collections import Counter, deque
from contextlib import contextmanager
from contextvars import copy_context
from hashlib import sha256
import fcntl
import hmac
import json
import math
import os
from pathlib import Path
import re
import stat
import tempfile
from threading import Event, Thread
import time

from ravora import luna_budget
from ravora.luna_transport import PROFILE
from ravora.adapters.errors import ProviderError

_FIELDS = ('response_model', 'service_tier', 'rpc_attempts', 'cache_write_reported', 'input_tokens',
           'cached_input_tokens', 'cache_write_tokens', 'output_tokens', 'total_tokens', 'cost_nanousd')


def require(ok, code):
    if not ok:
        raise ValueError(code)


def packed(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('ascii')


def receipt(call, usage, received=None):
    """モデルの応答本文、利用者の情報、任意の追加項目を仮台帳に入れない。"""
    require(isinstance(call, str) and re.fullmatch('[a-f0-9]{32}', call), 'INVALID_RECEIPT_ID')
    v = {k: usage.get(k) for k in _FIELDS}
    if usage.get('thought_tokens') is not None:
        v['thought_tokens'] = usage['thought_tokens']
    require(all(type(v[k]) is int and v[k] >= 0 for k in _FIELDS[4:])
            and type(v['rpc_attempts']) is int and v['rpc_attempts'] == 1
            and v['cache_write_reported'] is True
            and v['service_tier'] in (PROFILE.tier, 'priority')
            and type(v['response_model']) is str
            and re.fullmatch(re.escape(PROFILE.model)+r'(?:-\d{4}-\d{2}-\d{2})?', v['response_model'])
            and v['total_tokens'] == v['input_tokens'] + v['output_tokens']
            and v['output_tokens'] <= PROFILE.output_limit
            and type(v.get('thought_tokens', 0)) is int
            and 0 <= v.get('thought_tokens', 0) <= v['output_tokens']
            and 0 < v['cost_nanousd'] == PROFILE.price(v), 'INVALID_RECEIPT')
    received = time.time() if received is None else received
    require(type(received) in (int, float) and math.isfinite(received) and received > 0, 'INVALID_TIME')
    return dict(call=call, usage=v, at=received)


def checked(event):
    require(event == receipt(event['call'], event['usage'], event['at']), 'INVALID_RECEIPT')
    return event


def _require_owner(store):
    require(not getattr(store, 'readonly', False) and not store.scheduled_budget
            and isinstance(getattr(store, 'console_allowance', None), luna_budget.ConsoleLimits)
            and getattr(store, 'console_owner', None) and getattr(store, 'luna_only', False) is True,
            'OWNER_LEDGER_REQUIRED')


def persist(store, event):
    """同じ予約と同じ利用明細の再取込は無害。異なる明細は保全して照合対象にする。"""
    from ravora.storage.turns import MemoryStore
    from ravora.postgres.client import Session

    _require_owner(store)
    checked(event)
    key, v = event['call'], event['usage']
    digest = sha256(packed(v)).hexdigest()
    charged = (v['cost_nanousd'] + 999) // 1000
    with store.connect() as db:
        require(isinstance(db, Session) and (db.in_transaction or not db.connection.autocommit),
                'PG_TRANSACTION_REQUIRED')
        db.execute('BEGIN IMMEDIATE')
        require(db.in_transaction, 'PG_TRANSACTION_REQUIRED')
        row = db.execute("""SELECT p.state, a.status, p.summary, a.created_at, a.model, a.response_model,
                        a.input_tokens,a.cached_input_tokens,a.output_tokens,a.total_tokens
                FROM provider_calls p JOIN api_usage a USING(id,turn_id,provider)
                WHERE p.id=? AND p.provider='openai' AND p.operation='stream_generate'
                  AND p.attempted=1 AND a.attempted=1 AND a.mode='cloud' FOR UPDATE OF p,a""", (key,)).fetchone()
        require(row and row[0] == row[1] and row[4] == PROFILE.model, 'NO_HOLD')
        details = json.loads(row[2])
        held = details.get('openai_reserved_microusd')
        require(details.get('luna_account') == 'owner_voice_v1'
                and details.get('purpose') in luna_budget.VOICE_ACTIONS
                and details.get('route') == 'ws' and details.get('service_tier') == PROFILE.tier
                and type(held) is int and 0 < charged <= held
                and row[3] <= details.get('luna_sent_at', 0) <= event['at'], 'NO_HOLD')
        if row[0] == 'accepted':
            require(details.get('luna_receipt_v1') == digest
                    and details.get('luna_settled_microusd') == charged
                    and details.get('luna_cost_nanousd') == v['cost_nanousd']
                    and row[5:] == tuple(v[k] for k in ('response_model','input_tokens','cached_input_tokens',
                                                         'output_tokens','total_tokens')), 'RECEIPT_CONFLICT')
            return 'duplicate'
        require(row[0] == 'dispatched' and 'luna_settled_microusd' not in details
                and 'luna_receipt_v1' not in details, 'STATE_CONFLICT')

        class Unit:
            # 既存の明細検査・精算SQLを同一トランザクション内で使う。
            scheduled_budget = False
            call_usage = MemoryStore.call_usage
            call_state = MemoryStore.call_state
            _call_state = staticmethod(MemoryStore._call_state)

            @contextmanager
            def connect(self):
                yield Session(db.connection)

        unit = Unit()
        unit.call_usage(key, v)
        unit.call_state(key, 'response_received')
        luna_budget.accept(unit, key, v, settle=True)
        db.execute("UPDATE provider_calls SET summary=json_set(summary,'$.luna_receipt_v1',?) WHERE id=?",
                   (digest, key))
        db.execute('UPDATE api_usage SET latency_ms=? WHERE id=?', ((event['at'] - row[3])*1000, key))
    return 'accepted'


class Signed:
    def __init__(self, secret):
        require(type(secret) is bytes and len(secret) >= 32, 'RECEIPT_KEY_REQUIRED')
        self._secret = secret

    def seal(self, event):
        body = packed(checked(event))
        sign = hmac.digest(self._secret, b'ray-luna-receipt-v1/'+body, 'sha256').hex()
        return sign.encode()+b':'+body

    def open(self, key, raw):
        require(type(raw) is bytes and 65 < len(raw) < 2048 and raw[64] == 58, 'BAD_RECEIPT')
        expected = hmac.digest(self._secret, b'ray-luna-receipt-v1/'+raw[65:], 'sha256').hex()
        require(hmac.compare_digest(expected.encode(), raw[:64]), 'BAD_RECEIPT')
        event = checked(json.loads(raw[65:]))
        require(event['call'] == key, 'BAD_RECEIPT')
        return event


class RedisReceipts(Signed):
    """専用の永続Redis。TTLやキー追い出しを使わない。"""
    key = 'ray:luna:owner:pending:v1'

    def __init__(self, client, secret):
        super().__init__(secret)
        self.client = client
        self._check()

    def _check(self):
        expected = {'appendonly':'yes', 'appendfsync':'always', 'maxmemory-policy':'noeviction',
                    'no-appendfsync-on-rewrite':'no', 'port':'0'}
        require(self.client.config_get(*expected) == expected and
                self.client.ttl(self.key) in (-1, -2), 'DURABLE_REDIS_REQUIRED')

    def put(self, event):
        raw = self.seal(event)
        key = event['call']
        self._check()
        if not self.client.hsetnx(self.key, key, raw):
            stored = self.client.hget(self.key, key)
            if stored is not None:
                require(self.open(key, stored)['usage']==event['usage'], 'RECEIPT_CONFLICT')
            # 並行回収で既に削除された場合も改めて残し、正本で照合する。
            else:
                require(self.client.hsetnx(self.key, key, raw), 'RECEIPT_CONFLICT')

    def items(self):
        for key,raw in self.client.hscan_iter(self.key):
            yield key.decode('ascii', 'replace'), raw

    def ack(self, key, raw):
        self.client.eval("""
            if redis.call('HGET',KEYS[1],ARGV[1])==ARGV[2] then
                return redis.call('HDEL',KEYS[1],ARGV[1])
            end
            return 0
        """, 1, self.key, key, raw)


async def _wait_receipt(work):
    # 取消が重なっても受領は一度だけ。退避先と正本の両方が失敗したら
    # その例外を優先し、予約を残した状態で呼び出し側へ伝える。
    cancelled = None
    while not work.done():
        try:
            await asyncio.wait((work,))
        except asyncio.CancelledError as exc:
            cancelled = exc
    result = work.result()
    if cancelled is not None:
        raise cancelled
    return result


def handoff(store, call, usage):
    """本人用の完了明細を引き渡す。以降、発話の取消と費用の確定を分ける。"""
    worker = getattr(store, 'owner_settlement', None)
    require(type(worker) is Settlement and worker.store is store, 'INVALID_LUNA_VOICE_BINDING')
    _require_owner(store)
    require(usage.get('finish_reason') == 'STOP', 'INCOMPLETE_LUNA_RECEIPT')
    event = receipt(call, usage)
    work = asyncio.get_running_loop().run_in_executor(None, copy_context().run, worker._accept, event)
    return _wait_receipt(work)


class Settlement:
    """起動時、受領時、定期確認、終了時に回収。DBの接続は実行スレッドで取得する。"""
    def __init__(self, store, pending, interval=.2):
        _require_owner(store)
        require(.01 <= interval <= 60, 'INVALID_INTERVAL')
        self.store, self.pending, self.interval = store, pending, interval
        self.stop, self.wake = Event(), Event()
        self.thread = Thread(target=self._run, name='luna-settlement')
        self.errors, self.counts = deque(maxlen=32), Counter()

    def accept(self, call, usage):
        return self._accept(receipt(call, usage))

    def _accept(self, event):
        require(self.thread.is_alive() and not self.stop.is_set(), 'SETTLEMENT_CLOSED')
        try:
            self.pending.put(event)
        except ValueError:
            raise
        except Exception as exc:
            # 確認応答だけの消失もある。正本での同額照合だけで解決し、モデルには送らない。
            self.errors.append(type(exc).__name__)
            status = persist(self.store, event)
            self.counts['direct'] += 1
            return status
        self.wake.set()
        return 'queued'

    def health(self):
        pending = bad = 0
        oldest = 0
        for key,raw in self.pending.items():
            pending += 1
            try:
                oldest = max(oldest, time.time() - self.pending.open(key,raw)['at'])
            except (ValueError,KeyError,TypeError):
                bad += 1
        return dict(pending=pending, invalid=bad, oldest_seconds=oldest,
                    counts=self.counts.copy(), errors=tuple(self.errors.copy()))

    def drain(self):
        for key,raw in self.pending.items():
            try:
                event = self.pending.open(key,raw)
                status = persist(self.store, event)
            except (ValueError, KeyError, TypeError, ProviderError) as exc:
                self.errors.append(type(exc).__name__)
                continue
            self.counts[status] += 1
            self.pending.ack(key,raw)

    def _run(self):
        while True:
            self.wake.clear()
            closing = self.stop.is_set()
            try:
                self.drain()
            except Exception as exc:
                self.errors.append(type(exc).__name__)
            if closing:
                return
            self.wake.wait(self.interval)

    def __enter__(self):
        from ravora.postgres.client import Session
        with self.store.connect() as db:
            require(isinstance(db, Session) and db.execute("""SELECT
                    current_setting('transaction_read_only')='off'
                    AND has_table_privilege('api_usage','UPDATE')
                    AND has_table_privilege('provider_calls','UPDATE')
                    AND has_table_privilege('api_usage','SELECT')
                    AND has_table_privilege('provider_calls','SELECT')""").fetchone()==(True,),
                    'WRITABLE_PG_REQUIRED')
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.stop.set()
        self.wake.set()
        self.thread.join(10)
        require(not self.thread.is_alive(), 'SETTLEMENT_NOT_STOPPED')


class FileReceipts(Signed):
    """専用ディレクトリで比較する置換式JSONと追記式JSONL。いずれもfsync後に戻る。"""
    def __init__(self, directory, secret, mode='jsonl'):
        super().__init__(secret)
        require(mode in ('json', 'jsonl'), 'INVALID_FORMAT')
        self.folder = Path(directory)
        require(self.folder.resolve(strict=True) == self.folder, 'PRIVATE_DIRECTORY_REQUIRED')
        self.mode = mode
        self._prefix, self._pending = b'', {}
        self.path = self.folder / ('receipts.'+mode)
        with self._locked():
            self._read()

    @contextmanager
    def _locked(self):
        folder = os.open(self.folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            attrs = os.fstat(folder)
            require(attrs.st_uid == os.getuid() and not attrs.st_mode & 0o077, 'PRIVATE_DIRECTORY_REQUIRED')
            fcntl.flock(folder, fcntl.LOCK_EX)
            other = self.folder / ('receipts.jsonl' if self.mode=='json' else 'receipts.json')
            require(not other.exists(), 'EXISTING_LEDGER_FORMAT')
            yield folder
        finally:
            os.close(folder)

    def _signed(self, value):
        raw = packed(value)
        tag = hmac.digest(self._secret, b'ray-pending-'+self.mode.encode()+b'/'+raw, 'sha256').hex()
        return packed([tag,value])

    def _verified(self, data):
        tag,value = json.loads(data)
        require(type(tag) is str and hmac.compare_digest(data, self._signed(value)), 'BAD_JOURNAL')
        return value

    def _read(self):
        try:
            fd = os.open(self.path, os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        except FileNotFoundError:
            return {}, 0
        with os.fdopen(fd, 'rb') as stream:
            a = os.fstat(fd)
            require(stat.S_ISREG(a.st_mode) and a.st_nlink == 1 and not a.st_mode & 0o077
                    and a.st_uid == os.getuid(), 'PRIVATE_FILE_REQUIRED')
            data = stream.read()
        if self.mode == 'json':
            return {k:v.encode() for k,v in self._verified(data).items()}, 0
        # 破損・切断した末尾を読み捨てて追記しない。予約は正本上で維持。
        require(not data or data.endswith(b'\n'), 'TRUNCATED_LEDGER')
        # 同じ鍵で検査済みのバイト列と完全一致する先頭部分だけ再利用する。
        # 末尾が増えた時は追加行だけを認証し、置換・改変時は先頭から検査。
        reusable = data.startswith(self._prefix)
        rows = self._pending.copy() if reusable else {}
        tail = data[len(self._prefix):] if reusable else data
        for line in tail.splitlines():
            key,raw = self._verified(line)
            if raw is None:
                require(key in rows, 'INVALID_ACK')
                del rows[key]
            else:
                require(key not in rows, 'DUPLICATE_LEDGER_ENTRY')
                rows[key] = raw.encode()
        self._prefix, self._pending = data, rows.copy()
        return rows, len(data)

    def _write(self, folder, rows, size, key, raw):
        if self.mode == 'jsonl' and size < 65536:
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW
            with os.fdopen(os.open(self.path, flags, 0o600), 'ab') as stream:
                stream.write(self._signed([key,raw.decode() if raw is not None else None])+b'\n')
                stream.flush()
                os.fsync(stream.fileno())
            if not size:
                os.fsync(folder)
            return
        # JSONLは小さな区間で圧縮し、未精算分だけを次の区間に引き継ぐ。
        fd, tmp = tempfile.mkstemp(dir=self.folder)
        try:
            with os.fdopen(fd, 'wb') as stream:
                if self.mode == 'json':
                    stream.write(self._signed({k:v.decode() for k,v in rows.items()}))
                else:
                    for k,v in rows.items():
                        stream.write(self._signed([k,v.decode()])+b'\n')
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, self.path)
            os.fsync(folder)
        finally:
            Path(tmp).unlink(missing_ok=True)

    def put(self, event):
        raw = self.seal(event)
        key = event['call']
        with self._locked() as folder:
            rows,size = self._read()
            if key in rows:
                require(self.open(key,rows[key])['usage']==event['usage'], 'RECEIPT_CONFLICT')
            else:
                rows[key] = raw
                self._write(folder,rows,size,key,raw)

    def items(self):
        with self._locked():
            rows,_ = self._read()
        return rows.items()

    def ack(self, key, raw):
        with self._locked() as folder:
            rows,size = self._read()
            if rows.get(key) == raw:
                del rows[key]
                self._write(folder,rows,size,key,None)
