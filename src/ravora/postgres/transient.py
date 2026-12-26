"""短期の配信状態。Redisには発話本文、投稿、視聴者の識別子、音声、料金を置かない。"""

from collections import Counter
from pathlib import Path
import hmac
import os
import queue
import secrets
import threading
import time

from redis import Redis, RedisError
from redis.backoff import NoBackoff
from redis.retry import Retry

from ravora.session_window import SessionWindow
from ravora.ray_character import EXPRESSIONS


class Runtime:
    """専用のUnixソケットに限定。障害時はその発話のRedis操作を打ち切る。"""

    def __init__(self, path):
        path = Path(path)
        info = path.parent.stat()
        if (
            path.resolve() != path
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
            or not path.is_socket()
            or path.lstat().st_uid != os.geteuid()
        ):
            raise ValueError('PRIVATE_CACHE_SOCKET_REQUIRED')
        self.client = Redis(
            unix_socket_path=str(path),
            socket_connect_timeout=0.025,
            socket_timeout=0.025,
            retry=Retry(NoBackoff(), 0),
            protocol=2,
            max_connections=10,
        )
        self.key = secrets.token_bytes(32)
        self.prefix = 'ray:' + secrets.token_hex(12) + ':'
        self.stats = Counter()
        self.lock = threading.Lock()
        self.closed = False
        self.retry_at = 0
        self.window = Recent(self)

    def opaque(self, value):
        return hmac.digest(self.key, str(value).encode(), 'sha256').hex()

    def call(self, name, fn):
        with self.lock:
            if self.closed or time.monotonic() < self.retry_at:
                return None
        try:
            result = fn(self.client)
        except (RedisError, OSError):
            with self.lock:
                self.stats['unavailable'] += 1
                self.retry_at = time.monotonic() + 1
            return None
        with self.lock:
            self.stats[name] += 1
        return result

    def queue(self, turn, current):
        return Sentences(self, turn, current)

    def state(self, turn, phase='', emotion='', *, first=False):
        # 遅着した表情・完了通知で次のターンを上書きしない。
        if phase not in (
            '',
            'generating',
            'queued',
            'synthesizing',
            'generated',
            'played',
            'stopped',
            'cancelled',
        ):
            raise ValueError('UNKNOWN_TURN_PHASE')
        if emotion not in EXPRESSIONS and emotion not in ('happy', 'sad', 'smile', 'sleepy', 'shy', 'wink'):
            emotion = ''
        return self.call(
            'state',
            lambda db: db.eval(
                """
            local terminal = {cancelled=true,played=true,stopped=true}
            local old = redis.call('HGET',KEYS[1],'turn')
            if old==ARGV[1] and terminal[redis.call('HGET',KEYS[1],'phase')] then return 0 end
            if ARGV[4]=='1' then
                redis.call('HSET',KEYS[1],'turn',ARGV[1],'emotion','neutral')
            elseif old~=ARGV[1] then return 0 end
            if ARGV[2]~='' then redis.call('HSET',KEYS[1],'phase',ARGV[2]) end
            if ARGV[3]~='' then redis.call('HSET',KEYS[1],'emotion',ARGV[3]) end
            redis.call('EXPIRE',KEYS[1],90)
            return 1
        """,
                1,
                self.prefix + 'state',
                self.opaque(turn),
                phase,
                emotion,
                int(first),
            ),
        )

    def current(self):
        result = self.call('current', lambda db: db.hmget(self.prefix + 'state', 'phase', 'emotion'))
        if result and all(result):
            return tuple(x.decode() for x in result)
        return None

    def cache_vector(self, key, vector):
        # 固定モデルで事前計算した公開番組文だけ。照会したコメントのベクトルは含めない。
        value = vector.astype('<f4', copy=False).tobytes()
        tag = hmac.digest(self.key, key + value, 'sha256')
        self.call('vector_write', lambda db: db.set(self.prefix + 'e5:' + key.hex(), tag + value, ex=480))

    def vector(self, key):
        import numpy as np

        data = self.call('vector_lookup', lambda db: db.get(self.prefix + 'e5:' + key.hex()))
        if (
            not data
            or len(data) != 32 + 384 * 4
            or not hmac.compare_digest(data[:32], hmac.digest(self.key, key + data[32:], 'sha256'))
        ):
            return None
        with self.lock:
            self.stats['vector_hit'] += 1
        return np.frombuffer(data[32:], dtype='<f4')

    def close(self):
        self.window.close()
        self.call('stop', lambda db: db.unlink(self.prefix + 'state'))
        with self.lock:
            self.closed = True
        self.client.close()


class Sentences(queue.Queue):
    """2件まで。順番をRedisで管理し、音声合成に必要なオブジェクトは作成元だけが保持する。

    送信結果が不明なら、その場で同じ発話の再送を止め、未消費のオブジェクト順で続ける。
    別のターンやプロセスは古いキューを取得できない。
    """

    def __init__(self, runtime, turn, current):
        super().__init__(maxsize=2)
        self.runtime, self.turn, self.current = runtime, turn, current
        self.channel = runtime.prefix + 'queue:' + secrets.token_hex(16)
        self.detached = not current() or not runtime.state(turn, 'generating', first=True)
        self.closed = False

    def _init(self, maxsize):
        # 順序付き辞書にオブジェクトを一度だけ持ち、Redisから得たチケットと照合する。
        self.queue = {}

    def _put(self, value):
        if self.closed or not self.current():
            return
        ticket = secrets.token_bytes(16)
        self.queue[ticket] = value
        if not self.detached:
            depth = self.runtime.call(
                'queued',
                lambda db: db.eval(
                    """
                if redis.call('LLEN',KEYS[1])>=2 then return -1 end
                local n=redis.call('RPUSH',KEYS[1],ARGV[1])
                redis.call('EXPIRE',KEYS[1],90)
                return n
            """,
                    1,
                    self.channel,
                    ticket,
                ),
            )
            self.detached = depth != len(self.queue)
        if value is not None and not self.detached:
            self.runtime.state(self.turn, 'queued')

    def _get(self):
        expected = next(iter(self.queue))
        ticket = None
        if not self.detached and self.current():
            ticket = self.runtime.call('dequeued', lambda db: db.lpop(self.channel))
            self.detached = ticket != expected
        value = self.queue.pop(expected if self.detached or not ticket else ticket)
        if not self.current() or self.closed:
            return None
        if value is not None and not self.detached:
            self.runtime.state(self.turn, 'synthesizing', getattr(value, 'expression', ''))
        return value

    def close(self):
        with self.mutex:
            if self.closed:
                return
            self.closed = True
            self.queue.clear()
            self.not_full.notify_all()
        self.runtime.call('queue_closed', lambda db: db.unlink(self.channel))


class Recent(SessionWindow):
    """視聴者・枠単位の直近4往復。本文はプロセス内、Redisは10分の参照だけ。
    既存のvalidated()でPostgreSQLの削除・期限・再生・訂正を必ず再照合する。
    """

    def __init__(self, runtime):
        super().__init__()
        self.runtime = runtime
        self.generation = 0

    def _key(self, key):
        return self.runtime.prefix + 'recent:' + self.runtime.opaque((self.generation, key))

    def remember(self, key, item):
        with self.lock:
            super().remember(key, item)
            entry = self.entries.get(key)
            if not entry or item not in entry[1]:
                return
            values = b''.join(bytes.fromhex(self.runtime.opaque(row.turn)) for row in entry[1])
            self.runtime.call('remember', lambda db: db.set(self._key(key), values, ex=int(self.idle)))

    def previous(self, key, as_of, *, touch=False):
        with self.lock:
            rows = super().previous(key, as_of, touch=touch)
            if not rows:
                return ()
            tokens = self.runtime.call(
                'previous',
                lambda db: db.getex(self._key(key), ex=int(self.idle)) if touch else db.get(self._key(key)),
            )
            if tokens is None:
                return rows
            allowed = {tokens[i : i + 32] for i in range(0, len(tokens), 32)}
            return tuple(row for row in rows if bytes.fromhex(self.runtime.opaque(row.turn)) in allowed)

    def invalidate(self):
        with self.lock:
            keys = tuple(self._key(k) for k in self.entries)
            super().invalidate()
            self.generation += 1
        if keys:
            self.runtime.call('forgotten', lambda db: db.unlink(*keys))

    def close(self):
        with self.lock:
            keys = tuple(self._key(k) for k in self.entries)
            super().close()
        if keys:
            self.runtime.call('forgotten', lambda db: db.unlink(*keys))
