"""共有対象だけを定義する。独立した保存用アーカイブには適用しない。"""

import re

_TABLES = {
    'world': ('schema_migrations', 'polls', 'signals', 'details', 'sessions', 'offers', 'feature_completions', 'slot_goals'),
    'desk': ('judge_airtime', 'topics', 'plays', 'signals'),
    'news': ('stories', 'responses', 'feature_decisions'),
    'privacy': ('preferences', 'requests'),
    'profile': ('notes',),
    'background': ('scripts',),
}

FILES = {
    'conversation.sqlite3': 'main',
    'world_topics.sqlite3': 'world',
    'desk_topics.sqlite3': 'desk',
    'ja-news-bank.sqlite3': 'news',
    'ja-reviewed-backgrounds.sqlite3': 'background',
    'conversation.sqlite3.twitch-privacy.sqlite3': 'privacy',
    'developer-profile/notes.sqlite3': 'profile',
}
SLOT_BANK = re.compile(r'conversation\.sqlite3\.luna-news-([1-9][0-9]{8,11})\.sqlite3')
