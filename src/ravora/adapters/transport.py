"""HTTP送信、リダイレクト拒否、応答の上限。"""

import json
import ssl
import time
import urllib.error
import urllib.request

from ravora.adapters.errors import ProviderError as ProviderError


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        raise ProviderError('PROVIDER_REDIRECT_REJECTED')


def inquiry_payload(prompt, data, schema, limit, temperature):
    return {
        'systemInstruction': {'parts': [{'text': prompt}]},
        'contents': [{'role': 'user', 'parts': [{'text': json.dumps(data, ensure_ascii=False)}]}],
        'generationConfig': {
            'responseMimeType': 'application/json',
            'responseJsonSchema': schema,
            'maxOutputTokens': limit,
            'temperature': temperature,
        },
    }


def compact_inquiry_body(prompt, data, schema, limit, temperature):
    return json.dumps(
        inquiry_payload(prompt, data, schema, limit, temperature), ensure_ascii=False, separators=(',', ':')
    ).encode('utf-8')


class Transport:
    allowed_origins = (
        'https://generativelanguage.googleapis.com/',
        'https://texttospeech.googleapis.com/',
        'https://api.typesafe.ai/',
    )

    def __init__(self, timeout=10, *, enabled=False):
        self.timeout = timeout
        self.enabled = enabled
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            NoRedirect(),
            urllib.request.HTTPSHandler(context=ssl.create_default_context()),
        )

    def open(self, url, headers, payload=None):
        if not self.enabled:
            raise ProviderError('API_DISABLED')
        if not url.startswith(self.allowed_origins):
            raise ProviderError('UNSUPPORTED_PROVIDER_ORIGIN')
        body = payload if payload is None or isinstance(payload, bytes) else json.dumps(payload).encode()
        request = urllib.request.Request(
            url, data=body, headers={'Content-Type': 'application/json', **headers}
        )
        try:
            return self.opener.open(request, timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            exc.close()
            raise ProviderError('PROVIDER_HTTP_' + str(exc.code)) from None
        except (OSError, urllib.error.URLError):
            raise ProviderError('PROVIDER_CONNECTION_FAILED') from None

    def json(self, url, headers, payload=None):
        with self.open(url, headers, payload) as response:
            data = response.read(12 * 1024 * 1024 + 1)
        if len(data) > 12 * 1024 * 1024:
            raise ProviderError('PROVIDER_RESPONSE_TOO_LARGE')
        try:
            return json.loads(data)
        except (ValueError, UnicodeError):
            raise ProviderError('INVALID_PROVIDER_JSON') from None


def sse_events(response, deadline):
    data = []
    total = 0
    for raw in response:
        if time.monotonic() > deadline:
            raise ProviderError('GENERATION_DEADLINE')
        total += len(raw)
        if total > 256 * 1024:
            raise ProviderError('GENERATION_RESPONSE_TOO_LARGE')
        try:
            line = raw.decode('utf-8').rstrip('\r\n')
        except UnicodeError:
            raise ProviderError('INVALID_SSE_ENCODING') from None
        if not line:
            if data:
                try:
                    yield json.loads('\n'.join(data))
                except ValueError:
                    raise ProviderError('INVALID_SSE_JSON') from None
                data = []
        elif line.startswith('data:'):
            data.append(line[5:].lstrip())
    if data:
        try:
            yield json.loads('\n'.join(data))
        except ValueError:
            raise ProviderError('INVALID_SSE_JSON') from None
