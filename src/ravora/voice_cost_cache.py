"""開発試験専用の料金集計。PostgreSQLが指定した期間・世代だけ、3つの整数を再読する。"""
import hmac
import os
from pathlib import Path
import secrets
import struct
import time

from ravora import voice_db_trace


class TrialCosts:
    ttl = 300

    def __init__(self, socket):
        from redis import Redis, RedisError
        from redis.backoff import NoBackoff
        from redis.retry import Retry
        path = Path(socket)
        parent = path.parent
        if (path.resolve(strict=True)!=path or parent.parent!=Path('/dev/shm')
                or not parent.name.startswith('ray-cost-') or path.name!='cache.sock'
                or parent.stat().st_uid!=os.geteuid() or parent.stat().st_mode & 0o077
                or not path.is_socket() or path.stat().st_uid!=os.geteuid() or path.stat().st_mode & 0o077):
            raise ValueError('PRIVATE_BUDGET_SOCKET_REQUIRED')
        self.errors = (OSError,RedisError)
        self.client = Redis(unix_socket_path=str(path),socket_connect_timeout=.025,socket_timeout=.025,
                            retry=Retry(NoBackoff(),0),protocol=2,max_connections=2)
        self._secret = secrets.token_bytes(32)
        self._retry_at = 0
        self._closed = False

    def _key(self, parts):
        return b'month:'+hmac.digest(self._secret, repr(parts).encode(), 'sha256').hex().encode()

    def _call(self,op,run):
        if self._closed or time.monotonic() < self._retry_at:
            voice_db_trace.cache(op)
            return None
        start=time.monotonic_ns()
        try:
            result=run()
        except self.errors:
            self._retry_at=time.monotonic()+1
            voice_db_trace.cache(op,start,failed=True)
            return None
        voice_db_trace.cache(op,start,value=result)
        return result

    def get(self,parts):
        key = self._key(parts)
        raw = self._call('meter_read',lambda:self.client.getrange(key,0,56))
        if (not raw or len(raw)!=56
                or not hmac.compare_digest(raw[:32],hmac.digest(self._secret,key+raw[32:],'sha256'))):
            return None
        return struct.unpack('>QQQ',raw[32:])

    def put(self,parts,values):
        if not all(type(x) is int and 0<=x<2**64 for x in values):
            return
        key = self._key(parts)
        value = struct.pack('>QQQ',*values)
        signed = hmac.digest(self._secret,key+value,'sha256')+value
        self._call('meter_write',lambda:self.client.set(key,signed,ex=self.ttl))

    def close(self):
        self._closed=True
        self.client.close()
