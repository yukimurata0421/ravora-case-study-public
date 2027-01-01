"""開発比較用のLuna Fast。接続先を固定し、暗黙の再接続・再送を行わない。"""
import asyncio
from contextlib import aclosing
from dataclasses import dataclass, replace
from typing import Callable
import json
import logging
import secrets
import threading
import time

from ravora import voice_trace
from ravora.adapters.errors import ProviderError
from ravora.openai_voice import PROFILES, Responses, ResponseError, decode, payload, report_usage

PROFILE = PROFILES['luna']
OWNER_LOW = replace(PROFILE, effort='low', output_limit=1024)
TIER_PROFILE = replace(PROFILE, output_limit=1200)
EXTENSION_PROFILE = replace(PROFILE, output_limit=240)
REVIEW_PROFILE = replace(PROFILE, output_limit=128)
ROUTES = ('responses', 'chat', 'ws')

# 本人用B3の発話だけ。直近の完了176要求のうち175件は最初の本文が1.7秒以内。
# 送信済みの要求は期限を越えても自動再送しない。接続、予約処理、再接続とは別枠。
OWNER_TEXT_WAIT = 3.5
OWNER_RECEIVE_LIMIT = 7.0


def require_websocket():
    """実際に要求を送るPython環境で、接続に必要な機能を通信なしで確認する。"""
    from inspect import signature
    from ravora.settings import SettingsError
    try:
        from websockets.asyncio.client import connect
        from websockets.protocol import State
        options = signature(connect).parameters
        if (isinstance(connect,type) and callable(getattr(connect,'process_redirect',None))
                and hasattr(State,'OPEN') and {'proxy','additional_headers','open_timeout',
                       'close_timeout','compression','max_size','logger'} <= options.keys()):
            return
    except (ImportError,OSError,TypeError,ValueError):
        pass
    raise SettingsError('LUNA_WEBSOCKETS_UNAVAILABLE')


def encode(route, prompt, parts, output, *, profile=PROFILE):
    """3経路で同じ指示、入力、出力制約、推論量と保存設定を使う。"""
    raw = payload(profile, prompt, parts, output)
    if route == 'responses':
        return raw
    data = json.loads(raw)
    if route == 'ws':
        del data['stream']
        data['type'] = 'response.create'
    elif route == 'chat':
        data['messages'] = [
            {'role': 'developer', 'content': prompt},
            {'role': 'user', 'content': [{'type': 'text', 'text': s} for s in parts]}]
        del data['input']
        data['max_completion_tokens'] = data.pop('max_output_tokens')
        data['reasoning_effort'] = data.pop('reasoning')['effort']
        fmt = data.pop('text')['format']
        data['response_format'] = {'type': fmt.pop('type'), 'json_schema': fmt}
        data['stream_options'] = {'include_usage': True}
    else:
        raise ValueError('UNKNOWN_VOICE_ROUTE')
    return json.dumps(data, ensure_ascii=False, separators=(',', ':')).encode()


def structured(profile, prompt, data, schema):
    """番組用の単発要求。予約した出力上限をそのまま送る。"""
    content = json.dumps(data, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
    body = json.loads(payload(profile, prompt, [content], schema))
    del body['stream']
    body['type'] = 'response.create'
    return json.dumps(body, ensure_ascii=False, separators=(',', ':')).encode()


async def chat_stream(events, profile, usage):
    done = False
    count = 0
    model = tier = request = None
    async for event in events:
        if 'error' in event or 'choices' not in event:
            raise ResponseError('CHAT_FAILED')
        for field, expected in [('id', request), ('service_tier', tier), ('model', model)]:
            if expected and event.get(field) and event[field] != expected:
                raise ResponseError('CHAT_MIXED_STREAM')
        request = request or event.get('id')
        model = model or event.get('model')
        tier = tier or event.get('service_tier')
        choices = event['choices']
        if choices:
            if done or len(choices) != 1 or choices[0].get('index') != 0:
                raise ResponseError('CHAT_CHOICES')
            choice = choices[0]
            delta = choice.get('delta') or {}
            if delta.get('refusal') or delta.get('tool_calls') or delta.get('function_call'):
                raise ResponseError('CHAT_REFUSED')
            text = delta.get('content')
            if text:
                if not isinstance(text, str) or count + len(text) > 3048:
                    raise ResponseError('CHAT_SIZE')
                count += len(text)
                yield text
            if choice.get('finish_reason') is not None:
                if choice['finish_reason'] != 'stop' or not count:
                    raise ResponseError('CHAT_INCOMPLETE')
                done = True
        u = event.get('usage')
        if u is not None:
            if not done or not model:
                raise ResponseError('CHAT_USAGE_ORDER')
            mapped = dict(input_tokens=u.get('prompt_tokens'), output_tokens=u.get('completion_tokens'),
                          total_tokens=u.get('total_tokens'), input_tokens_details=u.get('prompt_tokens_details'),
                          output_tokens_details=u.get('completion_tokens_details'))
            report_usage(dict(model=model, service_tier=tier, usage=mapped), profile, usage)
            usage['finish_reason'] = 'STOP'
            return
    raise ResponseError('CHAT_TRUNCATED')


class Chat(Responses):
    path = '/v1/chat/completions'
    decoder = staticmethod(chat_stream)


@dataclass(frozen=True)
class VoiceReservation:
    """本人用。DB取引だけを分離し、通知・重複記録と送信はイベントループに残す。"""
    reserve: Callable
    publish: Callable
    # 発声再開後の作り直し、または照合で旧案を棄却した確定要求だけが指定する。
    discarded_draft: bool = False

    def __call__(self, *args):
        self.reserve(*args)
        self.publish(*args)


@dataclass(frozen=True)
class CheckedDispatch:
    """接続後に照合と予算予約を完了する。取り消し時も取引完了を確認してから戻る。"""
    verify: Callable[[], None]
    send: Callable
    reserve: Callable | None = None

    def __call__(self, *args):
        # 同期の転送実装でも検証を飛ばさない。
        self.verify()
        if self.reserve is not None:
            self.reserve(*args)
            self.verify()
        self.send(*args)

    async def authorize(self, *args):
        if self.reserve is None:
            await asyncio.to_thread(self.verify)
        else:
            cancelled = threading.Event()
            def allow():
                self.verify()
                if cancelled.is_set():
                    return
                self.reserve(*args)
                # 台帳のロック待ち中にも元の発言や資料は削除・失効し得る。
                # 予約は残し、再照合が通った場合だけ送信する。
                if not cancelled.is_set():
                    self.verify()
            work = asyncio.create_task(asyncio.to_thread(allow))
            try:
                await asyncio.wait((work,))
            except asyncio.CancelledError:
                cancelled.set()
                # スレッドはキャンセルできない。未精算の予約を上書きしない。
                while not work.done():
                    try:
                        await asyncio.wait((work,))
                    except asyncio.CancelledError:
                        continue
                if not work.cancelled():
                    work.exception()
                raise
            work.result()
        self.send(*args)


class PreviewExpired(ProviderError):
    """下書きが外部送信前に失効。確定済みの予約があれば台帳に残す。"""


class VoiceLinkError(ProviderError):
    """本人用の通信区間だけを表す。例外本文や応答データを記録に渡さない。"""
    def __init__(self, code, stage, recoverable, **details):
        super().__init__(code)
        self.recoverable = recoverable
        self.details = dict(code=code, stage=stage, incident=secrets.token_hex(6),
                            recoverable=recoverable, **details)


def voice_link_error(exc, stage, started, channel, chunks):
    from websockets.exceptions import ConnectionClosed, InvalidStatus
    from ssl import SSLCertVerificationError
    if stage not in ('connect', 'send', 'receive') or not isinstance(exc, Exception):
        return None
    http = close = number = None
    retry = False
    if isinstance(exc, InvalidStatus):
        http = exc.response.status_code
        code, retry = 'HTTP', 500 <= http < 600 or http == 408
    elif isinstance(exc, ConnectionClosed):
        close = exc.rcvd.code if exc.rcvd else 1006
        code, retry = 'CLOSED', close in (1000,1001,1005,1006,1011,1012,1013,1014)
    elif isinstance(exc, TimeoutError):
        code, retry = 'TIMEOUT', True
    elif isinstance(exc, SSLCertVerificationError):
        code = 'TLS_VERIFY'
    elif isinstance(exc, OSError):
        number = exc.errno if type(exc.errno) is int else None
        code, retry = 'IO', True
    elif isinstance(exc, json.JSONDecodeError):
        code, retry = 'BAD_JSON', True
    elif isinstance(exc, ResponseError):
        # ホストから受けた任意のエラー文は通さない。拒否、認証、料金、検査失敗は停止。
        transient = {'WS_ERROR', 'OPENAI_TRUNCATED', 'WS_SERVER_ERROR',
                     'WEBSOCKET_STREAM_LIMIT_REACHED','WEBSOCKET_CONNECTION_LIMIT_REACHED'}
        known = transient | {'RATE_LIMIT_EXCEEDED','INSUFFICIENT_QUOTA','WS_REQUEST_REJECTED',
                             'WS_STREAM_MISMATCH','WS_RESPONSE_MISMATCH','OPENAI_MODEL_MISMATCH',
                             'OPENAI_BAD_USAGE','OPENAI_TIER_MISMATCH','OPENAI_INCOMPLETE',
                             'OPENAI_PROTOCOL','OPENAI_LIMIT','OPENAI_TEXT_MISMATCH','OPENAI_EVENT_LIMIT'}
        code = str(exc) if str(exc) in known else 'PROTOCOL'
        retry = code in transient
    else:
        code = 'UNEXPECTED'
    return VoiceLinkError('LUNA_'+stage.upper()+'_'+code, stage, retry,
        elapsed_ms=round((time.monotonic()-started)*1000), connection=channel.connections,
        request=channel.requests, chunks=chunks, http=http, close=close, errno=number)


class WebSocket:
    """接続だけ再利用。各要求は独立しており、処理中の接続を他の発話に貸さない。"""
    def __init__(self, key):
        self._key = key
        self.connection = None
        self.busy = False
        self.opened = 0.
        self.connections = 0
        self.requests = 0
        self.retire_on_cancel = False
        self.owner_deadline = False
        self._retiring = set()

    async def connect(self):
        from websockets.asyncio.client import connect
        from websockets.protocol import State

        class Direct(connect):
            def process_redirect(self, exc):
                return exc

        if self.connection and time.monotonic() - self.opened >= 59 * 60:
            await self.close()
        if not self.connection or self.connection.state != State.OPEN:
            log = logging.Logger('private-voice', level=logging.CRITICAL + 1)
            self.connection = await Direct(
                'wss://api.openai.com/v1/responses', proxy=None, compression=None,
                additional_headers={'Authorization': 'Bearer ' + self._key}, logger=log,
                max_size=262144, open_timeout=4 if self.owner_deadline else 8, close_timeout=2)
            self.opened = time.monotonic()
            self.connections += 1
            self.requests = 0

    async def close(self):
        ws, self.connection = self.connection, None
        try:
            if ws:
                await ws.close()
        finally:
            if self._retiring:
                await asyncio.gather(*self._retiring, return_exceptions=True)

    def closing_tasks(self):
        return tuple(task for task in self._retiring if not task.done())

    def _retire(self):
        # 取り消した応答は接続ごと切り離す。次の発話で再利用せず、終了通知を待つのは裏側だけ。
        ws, self.connection = self.connection, None
        if ws is None:
            return

        async def finish():
            try:
                await ws.close()
            except Exception:
                logging.getLogger(__name__).warning('LUNA_RETIRED_CONNECTION_CLOSE_FAILED')

        task = asyncio.create_task(finish())
        self._retiring.add(task)
        task.add_done_callback(self._retiring.discard)

    async def _events(self, stream_id):
        size = 0
        response_id = None
        first_frame = first_text = True
        bounded = self.owner_deadline and stream_id == 'ray_voice'
        if bounded:
            now = asyncio.get_running_loop().time
            remaining = OWNER_RECEIVE_LIMIT
            progress = OWNER_TEXT_WAIT
        while True:
            if bounded:
                # recv のみに期限を適用し、呼び出し側の検査・精算をキャンセルしない。
                wait = min(progress, remaining)
                if wait <= 0:
                    raise TimeoutError
                start = now()
                async with asyncio.timeout(wait):
                    raw = await self.connection.recv()
                spent = now() - start
                progress -= spent
                remaining -= spent
            else:
                raw = await self.connection.recv()
            if first_frame:
                voice_trace.mark('model_received', self.connections, self.requests)
                first_frame = False
            size += len(raw)
            if size > 2_000_000:
                raise ResponseError('OPENAI_EVENT_LIMIT')
            event = json.loads(raw)
            if event.get('stream_id', stream_id) != stream_id:
                raise ResponseError('WS_STREAM_MISMATCH')
            if event.get('type') == 'error' or (self.retire_on_cancel and event.get('type') == 'response.failed'):
                error = event.get('error') or (event.get('response') or {}).get('error') or {}
                code = error.get('code')
                if code in ('websocket_stream_limit_reached', 'websocket_connection_limit_reached',
                            'rate_limit_exceeded', 'insufficient_quota'):
                    raise ResponseError(code.upper())
                if self.retire_on_cancel:
                    if code in ('server_error','internal_error','service_unavailable') or error.get('type') == 'server_error':
                        raise ResponseError('WS_SERVER_ERROR')
                    if code or error.get('type'):
                        raise ResponseError('WS_REQUEST_REJECTED')
                raise ResponseError('WS_ERROR')
            current = (event.get('response') or {}).get('id') or event.get('response_id')
            if response_id and current and current != response_id:
                raise ResponseError('WS_RESPONSE_MISMATCH')
            response_id = response_id or current
            if event.get('type') == 'response.output_text.delta' and event.get('delta'):
                # 接続確認や空差分、進捗通知だけでは待機時間を延ばさない。
                if bounded:
                    progress = OWNER_TEXT_WAIT
                if first_text:
                    voice_trace.mark('model_text')
                    first_text = False
            yield event
            if event.get('type') == 'response.completed':
                return

    async def generate(self, body, profile, usage, before_send):
        if self.busy:
            raise ResponseError('WS_NOT_AVAILABLE')
        data = json.loads(body)
        news = data.get('text', {}).get('format', {}).get('name') == 'ray_news'
        if news:
            from ravora.luna_news import LIVE_MAX_OUTPUT
            limit = data.get('max_output_tokens')
            if (type(limit) is not int or not 16 <= limit <= LIVE_MAX_OUTPUT
                    or profile != replace(PROFILE, output_limit=limit)):
                raise ResponseError('WS_NOT_AVAILABLE')
        elif profile not in (PROFILE, OWNER_LOW, TIER_PROFILE, EXTENSION_PROFILE, REVIEW_PROFILE):
            raise ResponseError('WS_NOT_AVAILABLE')
        self.busy = True
        authorizing = False
        started, stage, chunks = time.monotonic(), 'connect', 0
        try:
            async with asyncio.timeout(25):
                connections = self.connections
                voice_trace.mark('model_link')
                await self.connect()
                stage = 'authorize'
                voice_trace.mark('model_ready', int(self.connections != connections), self.connections)
                # 1接続で別名は32個まで。同時実行は1件、履歴を継ぐIDは使わない。
                stream_id = 'ray_news' if news else 'ray_voice'
                if (data.get('model') != profile.model or data.get('service_tier') != profile.tier
                        or data.get('max_output_tokens') != profile.output_limit
                        or data.get('reasoning') != {'effort':profile.effort}
                        or data.get('type') != 'response.create' or data.get('store') is not False
                        or 'previous_response_id' in data or 'conversation' in data):
                    raise ResponseError('WS_UNEXPECTED_CONTEXT')
                wire = json.dumps(dict(data, stream_id=stream_id), ensure_ascii=False,
                                  separators=(',', ':'))
                if isinstance(before_send, CheckedDispatch):
                    authorizing = True
                    await before_send.authorize(len(wire.encode()), profile.output_limit, 1)
                    authorizing = False
                else:
                    before_send(len(wire.encode()), profile.output_limit, 1)
                self.requests += 1
                usage.update(rpc_attempts=1, connection_number=self.connections,
                             connection_request=self.requests)
                voice_trace.mark('model_wire', self.connections, self.requests)
                stage = 'send'
                if self.owner_deadline and not news:
                    async with asyncio.timeout(OWNER_TEXT_WAIT):
                        await self.connection.send(wire)
                else:
                    await self.connection.send(wire)
                stage = 'receive'
                voice_trace.mark('model_written')
                async with aclosing(self._events(stream_id)) as events:
                    async for item in decode(events, profile, usage, max_chars=8*limit if news else 3048):
                        chunks += 1
                        yield item
        except BaseException as exc:
            # 本人用の照合・予約中に話し直した場合、ローカル取引は既に回収済み。
            # 未送信なので応答は残らず、接続の終了待ちで次の発話を塞ぐ必要もない。
            # send 開始後は失敗・取消を含め、必ず元の接続を切り離す。
            if authorizing and (self.retire_on_cancel or isinstance(exc, PreviewExpired)):
                raise
            if self.retire_on_cancel:
                failure = voice_link_error(exc, stage, started, self, chunks)
                if failure:
                    self._retire()
                    raise failure from exc
            if self.retire_on_cancel and isinstance(exc, (asyncio.CancelledError, GeneratorExit)):
                self._retire()
            else:
                await self.close()
            raise
        finally:
            self.busy = False


class Routes:
    """HTTPSとWebSocketを別々に保持。発話前に接続しても生成要求は発生しない。"""
    def __init__(self, key):
        self.entries = {'responses': Responses(key), 'chat': Chat(key), 'ws': WebSocket(key)}

    async def warm(self, name):
        start = time.monotonic()
        entry = self.entries[name]
        if isinstance(entry, WebSocket):
            await entry.connect()
        else:
            await asyncio.to_thread(entry.connect)
        return round((time.monotonic() - start) * 1000, 2)

    async def close(self):
        self.entries['responses'].close()
        self.entries['chat'].close()
        await self.entries['ws'].close()
