"""Operator notices to Discord.

The webhook URL is read from ``RAVORA_DISCORD_WEBHOOK_URL`` in the optional notification file named by RAVORA_NOTIFICATION_FILE. Without
it nothing is sent and the notice is only logged, so jobs behave the same either way.
A notice never raises: a failed post must not turn a finished job into a failed one.
"""
import json
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

ENV = None
KEY = 'RAVORA_DISCORD_WEBHOOK_URL'
LIMIT = 1900  # Discord rejects content over 2000 characters.


def webhook(env=ENV):
    if env is None:
        import os
        env = os.environ.get('RAVORA_NOTIFICATION_FILE')
        if not env:
            return None
    try:
        lines = Path(env).read_text().splitlines()
    except OSError:
        return None
    for line in lines:
        name, sep, value = line.strip().partition('=')
        if sep and name.strip().removeprefix('export ').strip() == KEY:
            url = value.strip().strip('"\'')
            parts = urlsplit(url)
            if (parts.scheme == 'https' and parts.hostname in ('discord.com', 'discordapp.com')
                    and re.fullmatch(r'/api/webhooks/\d+/[\w-]+', parts.path)):
                return url
            return None
    return None


def notify(text, env=ENV, post=None):
    """Send ``text``; returns True only when Discord accepted it."""
    url = webhook(env)
    if url is None:
        print('RAVORA_NOTIFY not sent (no webhook configured): ' + text.replace('\n', ' | ')[:300], file=sys.stderr)
        return False
    body = json.dumps({'content': text[:LIMIT], 'allowed_mentions': {'parse': []}}).encode()
    request = Request(url, body, {'Content-Type': 'application/json', 'User-Agent': 'ravora-notify'})
    try:
        if post is not None:
            post(request)
        else:
            with urlopen(request, timeout=10) as response:
                response.read()
    except Exception as exc:
        print(f'RAVORA_NOTIFY failed: {type(exc).__name__}', file=sys.stderr)
        return False
    return True
