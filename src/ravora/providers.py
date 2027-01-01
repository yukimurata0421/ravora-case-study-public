"""既存の呼び出し元に同じクラスを公開し、試験と実APIの組み合わせを選ぶ。"""

import select as select

from ravora.adapters.fixtures import FixtureReaction, FixtureSpeech, FixtureText
from ravora.adapters.gemini import GeminiStreamConnection, GeminiText
from ravora.adapters.jev import JevFinalConnection, JevReaction
from ravora.adapters.transport import (
    NoRedirect,
    ProviderError,
    Transport,
    compact_inquiry_body,
    inquiry_payload,
    sse_events,
)
from ravora.adapters.wavenet import ConfiguredSpeechRate, WaveNetSpeech

__all__ = [
    'ConfiguredSpeechRate',
    'FixtureReaction',
    'FixtureSpeech',
    'FixtureText',
    'GeminiStreamConnection',
    'GeminiText',
    'JevFinalConnection',
    'JevReaction',
    'NoRedirect',
    'ProviderError',
    'Transport',
    'WaveNetSpeech',
    'adapters',
    'compact_inquiry_body',
    'inquiry_payload',
    'sse_events',
]


def adapters(settings):
    settings.require_ready()
    if settings.mode == 'offline':
        return FixtureText(), FixtureReaction(), FixtureSpeech()
    return GeminiText(settings), JevReaction(settings), WaveNetSpeech(settings)
