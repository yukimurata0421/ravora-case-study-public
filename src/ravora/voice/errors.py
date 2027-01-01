"""音声会話で外部へ返せる固定エラーコードを選ぶ。"""

from ravora.adapters.errors import EdgeError
from ravora.adapters.errors import ProviderError
from ravora.ray_character import CharacterError


def error_code(exc):
    if isinstance(exc, (EdgeError, ProviderError, CharacterError)):
        return str(exc)
    code = getattr(exc, 'code', None)
    if isinstance(code, int):
        return 'PROVIDER_HTTP_' + str(code)
    return {
        'TimeoutError': 'TURN_DEADLINE',
        'DeadlineExceeded': 'PROVIDER_DEADLINE',
        'ServiceUnavailable': 'PROVIDER_CONNECTION_FAILED',
        'CancelledError': 'TURN_CANCELLED',
    }.get(type(exc).__name__, 'VOICE_PIPELINE_FAILED')
