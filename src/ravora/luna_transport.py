"""開発比較用のLuna Fast。接続先を固定し、暗黙の再接続・再送を行わない。"""
import asyncio
from contextlib import aclosing
from dataclasses import replace
import json
import logging
import time

from ravora.openai_voice import PROFILES, Responses, ResponseError, decode, payload, report_usage

PROFILE = PROFILES['luna']
TIER_PROFILE = replace(PROFILE, output_limit=1200)
EXTENSION_PROFILE = replace(PROFILE, output_limit=240)
REVIEW_PROFILE = replace(PROFILE, output_limit=128)
ROUTES = ('responses', 'chat', 'ws')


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


def encode(route, prompt, parts, output):
    """3経路で同じ指示、入力、出力制約、推論量と保存設定を使う。"""
    raw = payload(PROFILE, prompt, parts, output)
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


class WebSocket:
    """接続だけ再利用。各要求は独立しており、処理中の接続を他の発話に貸さない。"""
    def __init__(self, key):
        self._key = key
        self.connection = None
        self.busy = False
        self.opened = 0.
        self.connections = 0
        self.requests = 0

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
                max_size=262144, open_timeout=8, close_timeout=2)
            self.opened = time.monotonic()
            self.connections += 1
            self.requests = 0

    async def close(self):
        ws, self.connection = self.connection, None
        if ws:
            await ws.close()

    async def _events(self, stream_id):
        size = 0
        response_id = None
        while True:
            raw = await self.connection.recv()
            size += len(raw)
            if size > 2_000_000:
                raise ResponseError('OPENAI_EVENT_LIMIT')
            event = json.loads(raw)
            if event.get('stream_id', stream_id) != stream_id:
                raise ResponseError('WS_STREAM_MISMATCH')
            if event.get('type') == 'error':
                code = (event.get('error') or {}).get('code')
                if code in ('websocket_stream_limit_reached', 'websocket_connection_limit_reached',
                            'rate_limit_exceeded', 'insufficient_quota'):
                    raise ResponseError(code.upper())
                raise ResponseError('WS_ERROR')
            current = (event.get('response') or {}).get('id') or event.get('response_id')
            if response_id and current and current != response_id:
                raise ResponseError('WS_RESPONSE_MISMATCH')
            response_id = response_id or current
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
        elif profile not in (PROFILE, TIER_PROFILE, EXTENSION_PROFILE, REVIEW_PROFILE):
            raise ResponseError('WS_NOT_AVAILABLE')
        self.busy = True
        try:
            async with asyncio.timeout(25):
                await self.connect()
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
                before_send(len(wire.encode()), profile.output_limit, 1)
                self.requests += 1
                usage.update(rpc_attempts=1, connection_number=self.connections,
                             connection_request=self.requests)
                await self.connection.send(wire)
                async with aclosing(self._events(stream_id)) as events:
                    async for item in decode(events, profile, usage, max_chars=8*limit if news else 3048):
                        yield item
        except BaseException:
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
