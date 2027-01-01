"""配信元の投稿を正規化し、メッセージ単位の識別子を決める。保存処理は呼ばない。"""

import datetime as dt
import hashlib
import json
from dataclasses import dataclass

from ravora.developer_identity import viewer_key


@dataclass(frozen=True)
class Comment:
    source: str
    stream_id: str
    message_id: str
    author_id: str
    display_name: str
    text: str
    published_at: float
    reply_parent: str | None = None

    @property
    def receipt(self):
        return hashlib.sha256(
            json.dumps([self.source, self.stream_id, self.message_id]).encode()
        ).hexdigest()

    @property
    def viewer(self):
        # Same display names do not share memory; fixture/live namespaces stay separate.
        # Channel IDs are stable across streams. Version the key without reassigning old history.
        return viewer_key(self.source, self.author_id)


def timestamp(value):
    if not isinstance(value, str):
        raise ValueError('INVALID_PUBLISHED_AT')
    parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('PUBLISHED_AT_REQUIRES_TIMEZONE')
    return parsed.timestamp()


def clean(value, limit):
    if (
        not isinstance(value, str)
        or not value
        or len(value) > limit
        or any(ord(c) < 32 and c not in '\n\r\t' for c in value)
    ):
        raise ValueError('INVALID_COMMENT_FIELD')
    result = ' '.join(value.split())
    if not result:
        raise ValueError('INVALID_COMMENT_FIELD')
    return result


def provider_name(*values):
    for value in values:
        try:
            return clean(value, 100)
        except ValueError:
            continue
    return ''


def normalize_youtube(item, chat_id, source='youtube'):
    if not isinstance(item, dict):
        raise ValueError('INVALID_YOUTUBE_ITEM')
    snippet = item.get('snippet', {})
    kind = snippet.get('type')
    if snippet.get('liveChatId') != chat_id:
        raise ValueError('YOUTUBE_CHAT_ID_MISMATCH')
    if kind == 'tombstone':
        return {'delete': clean(item.get('id'), 1024)}
    if kind == 'chatEndedEvent':
        return {'end': True}
    if kind == 'userBannedEvent':
        return {
            'ban': clean(
                snippet.get('userBannedDetails', {}).get('bannedUserDetails', {}).get('channelId'), 128
            )
        }
    if kind != 'textMessageEvent':
        return None
    author = item.get('authorDetails') or {}
    author_id = clean(author.get('channelId') or snippet.get('authorChannelId'), 128)
    if snippet.get('authorChannelId') and author_id != snippet['authorChannelId']:
        raise ValueError('YOUTUBE_AUTHOR_ID_MISMATCH')
    return Comment(
        source,
        chat_id,
        clean(item.get('id'), 1024),
        author_id,
        provider_name(author.get('displayName')),
        clean(snippet.get('textMessageDetails', {}).get('messageText'), 1000),
        timestamp(snippet.get('publishedAt')),
    )
