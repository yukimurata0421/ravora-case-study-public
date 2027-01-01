"""開発版の公開特集に限定したJEV接続。呼び出し元の永続台帳で送信前に予約する。"""
from hashlib import sha256
import json
import time

from ravora.jev_models import LTS, STANDARD_RATE
from ravora.adapters.transport import ProviderError, Transport

# 課金される入力はリクエスト上限まで。割引終了直前でも通常料金で予約。
MAX_INPUT = 65536
HOLD_MICRO_USD = (MAX_INPUT * STANDARD_RATE + 999) // 1000


class JevNews:
    """明示した開発用の台帳・認証でのみ送信。再試行も別のモデルへの切替もしない。"""

    def __init__(self, ledger, api_key, *, transport=None, observe=None):
        if not api_key or not all(callable(getattr(ledger, k, None)) for k in ('reserve', 'finish', 'unknown')):
            raise ValueError('JEV_NEWS_BINDING')
        self.ledger = ledger
        self._key = api_key
        self.http = transport if transport is not None else Transport(12, enabled=True)
        self.observe = observe

    def __call__(self, stage, payload):
        if (stage not in ('perspective_match', 'perspective_check') or payload.get('model') != LTS
                or set(payload) != {'model', 'state', 'questions'}
                or not 1 <= len(payload['questions']) <= 24 or not isinstance(payload['state'], str)):
            raise ValueError('INVALID_JEV_NEWS_REQUEST')
        wire = json.dumps(payload, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()
        if len(wire) >= 48000:
            raise ValueError('JEV_NEWS_INPUT_TOO_LARGE')
        key = self.ledger.reserve(stage, LTS, sha256(wire).hexdigest(), HOLD_MICRO_USD)
        start = time.monotonic()
        try:
            with self.http.open('https://api.typesafe.ai/v1/systemone',
                                {'Authorization': 'Bearer ' + self._key}, wire) as response:
                body = response.read(1024*1024 + 1)
                rid = response.headers.get('x-request-id') or response.headers.get('request-id')
            if len(body) > 1024*1024:
                raise ProviderError('JEV_NEWS_OVERSIZE')
            answer = json.loads(body)
            if not isinstance(answer, dict) or answer.get('model') != LTS:
                raise ProviderError('JEV_MODEL_MISMATCH')
            usage = answer.get('usage') or {}
            n, out = usage.get('input_tokens'), usage.get('output_tokens', 0)
            if type(n) is not int or not 0 < n <= MAX_INPUT or type(out) is not int or out < 0:
                raise ProviderError('INVALID_JEV_NEWS_USAGE')
            rid = rid or answer.get('id')
            stats = dict(response_model=LTS, input_tokens=n, output_tokens=out,
                         total_tokens=usage.get('total_tokens', n + out), rpc_attempts=1, provider_id=bool(rid))
            # 応答に提供者のIDがない場合、端末内の照合値を明確に区別する。
            receipt = sha256(rid.encode() if rid else str(key).encode() + b'\n' + body).hexdigest()
            ms = self.ledger.finish(key, stats, start, answer, receipt)
        except BaseException:
            self.ledger.unknown(key, start)
            raise
        if self.observe:
            self.observe(dict(id=key, stage=stage, elapsed=ms, request=payload, response=answer))
        return answer
