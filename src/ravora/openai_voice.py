"""開発用の日本語返答。Responses API の文字列差分だけを RAY の既存検査に渡す。"""
import asyncio
from contextlib import aclosing
from dataclasses import dataclass
from http.client import HTTPSConnection
import json
import os
from pathlib import Path
import re
import select
import stat

MAX_INPUT_BYTES = 64000


@dataclass(frozen=True)
class Profile:
    model: str
    tier: str
    effort: str
    # 1 token 当たりのナノ米ドル。30分書き込み、推論込みの出力。
    input_price: int
    cached_price: int
    output_price: int
    output_limit: int = 400

    def price(self, usage):
        n = usage['input_tokens']
        read = usage['cached_input_tokens']
        write = usage['cache_write_tokens']
        out = usage['output_tokens']
        if not all(type(x) is int and x >= 0 for x in (n, read, write, out)) or read + write > n:
            raise ValueError('INVALID_OPENAI_USAGE')
        return ((n-read-write)*self.input_price + read*self.cached_price +
                write*(5*self.input_price//4) + out*self.output_price)

    def reserve(self, size):
        # 短いテキストのみ。全バイトをtokenとして数え、全て書き込む場合まで確保。
        if not 0 < size <= MAX_INPUT_BYTES:
            raise ValueError('INVALID_OPENAI_SIZE')
        return ((size+1024)*(5*self.input_price//4) + self.output_limit*self.output_price + 999)//1000


PROFILES = {
    'luna': Profile('gpt-6-luna', 'fast', 'none', 200, 20, 1000),
    'terra': Profile('gpt-6.1-terra', 'default', 'none', 1000, 50, 5000),
    'sol': Profile('gpt-6.2-sol', 'default', 'low', 2000, 100, 10000, 1024),
}


def _unit_credential(path, fd, info):
    """Only a root-managed read-only service credential for this UID."""
    import struct
    path = Path(path)
    if (path.name != 'ravora-luna' or path.parent.parent != Path('/run/credentials')
            or str(path.parent) != os.environ.get('CREDENTIALS_DIRECTORY')
            or not path.parent.name.endswith('.service') or path.resolve(strict=True) != path
            or not os.getuid() or info.st_uid or info.st_gid or stat.S_IMODE(info.st_mode) != 0o440
            or not (os.fstatvfs(fd).f_flag & os.ST_RDONLY)):
        return False
    directory = path.parent.stat()
    if directory.st_uid or directory.st_gid or stat.S_IMODE(directory.st_mode) != 0o550:
        return False
    # Linux POSIX ACL: only the owner and this service user may read the file.
    acl = os.getxattr(fd,'system.posix_acl_access')
    any_id = 0xffffffff
    return acl[:4] == struct.pack('<I',2) and list(struct.iter_unpack('<HHI',acl[4:])) == [
        (1,4,any_id), (2,4,os.getuid()), (4,0,any_id), (16,4,any_id), (32,0,any_id)]


def load_key(path: Path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)) as stream:
        info = os.fstat(stream.fileno())
        private = info.st_uid == os.getuid() and not info.st_mode & 0o077
        if (not stat.S_ISREG(info.st_mode) or info.st_size > 16384 or info.st_nlink != 1
                or not (private or _unit_credential(path,stream.fileno(),info))):
            raise ValueError('UNSAFE_OPENAI_ENV')
        lines = [line.strip() for line in stream if line.strip() and not line.lstrip().startswith('#')]
    if len(lines) != 1:
        raise ValueError('EXPECTED_ONE_OPENAI_KEY')
    match = re.fullmatch(r'''(?:export\s+)?OPENAI_API_KEY\s*=\s*(["']?)(sk-[\w-]{20,})\1''', lines[0], re.ASCII)
    if not match:
        raise ValueError('INVALID_OPENAI_ENV')
    return match[2]


def ordered_schema(schema):
    """Gemini固有のpropertyOrderingをJSON Schemaのキー順に変換。"""
    if isinstance(schema, list):
        return [ordered_schema(x) for x in schema]
    if not isinstance(schema, dict):
        return schema
    result = {k: ordered_schema(v) for k, v in schema.items() if k != 'propertyOrdering'}
    if schema.get('type') == 'object':
        props = result['properties']
        keys = schema.get('propertyOrdering', list(props))
        if set(keys) != set(props) or set(result['required']) != set(props):
            raise ValueError('INVALID_VOICE_SCHEMA')
        result['properties'] = {k:props[k] for k in keys}
        result['additionalProperties'] = False
    return result


def payload(profile, prompt, parts, schema):
    if not prompt or not parts or not all(isinstance(p, str) and p for p in parts):
        raise ValueError('INVALID_VOICE_REQUEST')
    data = dict(model=profile.model, store=False, stream=True, service_tier=profile.tier,
                reasoning={'effort': profile.effort}, max_output_tokens=profile.output_limit,
                input=[{'role':'developer', 'content':prompt},
                       {'role':'user', 'content':[{'type':'input_text','text':x} for x in parts]}],
                text={'format':{'type':'json_schema','name':'ray_voice','strict':True,
                                'schema':ordered_schema(schema)}})
    return json.dumps(data, ensure_ascii=False, separators=(',',':')).encode()


class ResponseError(RuntimeError):
    pass


def report_usage(obj, profile, usage):
    model = obj.get('model', '')
    if model != profile.model and not re.fullmatch(re.escape(profile.model)+r'-\d{4}-\d{2}-\d{2}', model):
        raise ResponseError('OPENAI_MODEL_MISMATCH')
    u = obj.get('usage') or {}
    details = u.get('input_tokens_details') or {}
    output = u.get('output_tokens_details') or {}
    tier = obj.get('service_tier')
    usage.update(response_model=model, service_tier=tier, input_tokens=u.get('input_tokens'),
                 output_tokens=u.get('output_tokens'), total_tokens=u.get('total_tokens'),
                 thought_tokens=output.get('reasoning_tokens', 0),
                 cached_input_tokens=details.get('cached_tokens', 0),
                 cache_write_tokens=details.get('cache_write_tokens', 0),
                 cache_write_reported='cache_write_tokens' in details)
    if tier != profile.tier and not (profile.tier == 'fast' and tier == 'priority'):
        raise ResponseError('OPENAI_TIER_MISMATCH')
    usage['cost_nanousd'] = profile.price(usage)
    if (usage['total_tokens'] != usage['input_tokens'] + usage['output_tokens']
            or not 0 <= usage['thought_tokens'] <= usage['output_tokens'] <= profile.output_limit):
        raise ResponseError('OPENAI_BAD_USAGE')


async def decode(events, profile, usage, *, max_chars=3048):
    text = ''
    done = False
    async for event in events:
        kind = event['type']
        if kind == 'response.output_text.delta':
            if done or not isinstance(event['delta'], str):
                raise ResponseError('OPENAI_PROTOCOL')
            if event['delta']:
                text += event['delta']
                if len(text) > max_chars:
                    raise ResponseError('OPENAI_LIMIT')
                yield event['delta']
        elif kind == 'response.output_text.done':
            if done or not text or event['text'] != text:
                raise ResponseError('OPENAI_TEXT_MISMATCH')
            done = True
        elif kind == 'response.completed':
            response = event['response']
            report_usage(response, profile, usage)
            if not done or response.get('status') != 'completed':
                raise ResponseError('OPENAI_INCOMPLETE')
            usage['finish_reason'] = 'STOP'
            return
        elif kind in ('error','response.incomplete','response.failed','response.refusal.delta'):
            raise ResponseError('OPENAI_INCOMPLETE')
    raise ResponseError('OPENAI_TRUNCATED')


class Responses:
    """1試行1要求。リダイレクトや自動リトライは行わず、APIの本文は例外に載せない。"""
    path = '/v1/responses'
    decoder = staticmethod(decode)

    def __init__(self, key):
        self._key = key
        self.connection = None

    def close(self):
        if self.connection:
            self.connection.close()
            self.connection = None

    def connect(self):
        if self.connection and self.connection.sock:
            sock = self.connection.sock
            # アイドル中のEOFや未処理のデータを、新しい要求の応答に混ぜない。
            if sock.pending() or select.select([sock], [], [], 0)[0]:
                self.close()
        if not self.connection:
            self.connection = HTTPSConnection('api.openai.com', timeout=18)
        if self.connection.sock is None:
            self.connection.connect()

    def _post(self, body):
        self.connect()
        self.connection.request('POST', self.path, body,
                                {'Authorization':'Bearer '+self._key, 'Content-Type':'application/json',
                                 'Accept':'text/event-stream'})
        response = self.connection.getresponse()
        if response.status != 200 or response.headers.get_content_type() != 'text/event-stream':
            response.close()
            raise ResponseError('OPENAI_HTTP_'+str(response.status))
        return response

    async def _events(self, body):
        response = await asyncio.to_thread(self._post, body)
        try:
            size = 0
            done = False
            while line := await asyncio.to_thread(response.readline, 262144):
                size += len(line)
                if size > 2000000 or len(line) >= 262144:
                    raise ResponseError('OPENAI_EVENT_LIMIT')
                if done and line.strip():
                    raise ResponseError('OPENAI_EXTRA_EVENT')
                if line.startswith(b'data:'):
                    raw = line[5:].strip()
                    if raw == b'[DONE]':
                        # SSEの終端とHTTP chunkedの終端は別。次の要求の前に両方消費する。
                        done = True
                        continue
                    yield json.loads(raw)
        finally:
            response.close()

    async def generate(self, body, profile, usage, before_send):
        before_send(len(body), profile.output_limit, 1)
        usage['rpc_attempts'] = 1
        try:
            async with asyncio.timeout(25), aclosing(self._events(body)) as events:
                async for delta in self.decoder(events, profile, usage):
                    yield delta
                # HTTPの終端まで読み、接続を次の独立した要求に再利用する。
                async for _ in events:
                    raise ResponseError('OPENAI_EXTRA_EVENT')
        except BaseException:
            self.close()
            raise
