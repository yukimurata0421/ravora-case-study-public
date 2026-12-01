"""Check public playback independently before reopening a reconnected scheduled ingest."""
import json
import logging
import os
from pathlib import Path
import time
from time import monotonic

import requests

from ravora.settings import read_env
from ravora.twitch_identity import TwitchError, channel_login, media_generation


RECHECK_SECONDS = 15
FIRST_RETRY_SECONDS = 60
MAX_RETRY_SECONDS = 300


def public_playlist(user_id):
    """Anonymous public player request. Only an explicit missing rendition permits recovery."""
    try:
        client_id = os.environ.get('RAVORA_TWITCH_PLAYER_CLIENT_ID')
        if not client_id:
            client_id = read_env(Path('.env')).get('RAVORA_TWITCH_PLAYER_CLIENT_ID')
        if not client_id:
            return 'unknown'
        channel = channel_login()
    except (OSError, ValueError, TwitchError):
        return 'unknown'
    query = {
        'operationName': 'PlaybackAccessToken',
        'extensions': {'persistedQuery': {'version': 1, 'sha256Hash':
            'ed230aa1e33e07eebb8928504583da78a5173989fadfb1ac94be06a04f3cdbe9'}},
        'variables': {'isLive': True, 'login': channel, 'isVod': False, 'vodID': '',
                      'playerType': 'embed', 'platform': 'site'},
    }
    try:
        with requests.Session() as http:
            http.trust_env = False
            # Public web-player client identifier. No studio or broadcaster credentials.
            reply = http.post('https://gql.twitch.tv/gql', json=query, timeout=2,
                              headers={'Client-ID': client_id}, allow_redirects=False)
            if reply.status_code != 200:
                return 'unknown'
            payload = reply.json()
            if payload.get('errors'):
                return 'unknown'
            token = payload['data']['streamPlaybackAccessToken']
            claims = json.loads(token['value'])
            if (claims['channel'] != channel or str(claims['channel_id']) != user_id
                    or claims['expires'] <= time.time() or not token['signature']):
                return 'unknown'
            with http.get(f'https://usher.ttvnw.net/api/v2/channel/hls/{channel}.m3u8',
                          params={'sig': token['signature'], 'token': token['value'],
                                  'allow_source': 'true', 'supported_codecs': 'h264'},
                          stream=True, timeout=2, allow_redirects=False) as playlist:
                if playlist.status_code not in (200, 404):
                    return 'unknown'
                body = bytearray()
                for chunk in playlist.iter_content(1024):
                    body.extend(chunk)
                    if playlist.status_code == 200 and len(body) >= 7:
                        return 'available' if body.startswith(b'#EXTM3U') else 'unknown'
                    if len(body) > 4096:
                        return 'unknown'
                if playlist.status_code == 404:
                    errors = json.loads(body)
                    # The RAY channel returned this exact response between scheduled slots.
                    # The unexpired signed grant above still identifies the existing broadcaster.
                    if errors == [{'error': 'Can not find channel'}]:
                        return 'offline'
                    if (isinstance(errors, list) and len(errors) == 1 and errors[0].get('type') == 'error'
                            and errors[0].get('error', '').lower() in
                            ('twirp error not_found: transcode does not exist', 'transcode does not exist',
                             'channel is not live', 'stream is offline')):
                        return 'offline'
    except (requests.RequestException, OSError, KeyError, ValueError, TypeError, AttributeError):
        pass
    return 'unknown'


class PlaybackRecovery:
    def __init__(self, transport, user_id, eligible):
        self.transport = transport
        self.user_id = user_id
        self.eligible = eligible
        self.bound_stream = self.bound_generation = None
        self.previous_offline = None
        self.offline_since = None
        self.retry_delay = 0
        self.retry_at = 0

    def observe(self, observed, status, stream, bound, evidence):
        generation = media_generation(evidence)
        if status == 'live':
            if not bound:
                self.bound_stream = self.bound_generation = None
            elif generation:
                if self.retry_delay and public_playlist(self.user_id) == 'available':
                    self.bound_generation = generation
                    self.retry_delay = self.retry_at = 0
                    logging.getLogger(__name__).info('TWITCH_PUBLIC_PLAYBACK_RESTORED generation=%d', generation)
                if stream != self.bound_stream:
                    self.bound_stream = stream
                    # Keep the last confirmed generation if a new Helix ID appears
                    # while the public player still cannot confirm playback.
                    if not self.retry_delay or self.bound_generation is None:
                        self.bound_generation = generation
        if (status != 'offline' or not self.bound_generation or not generation
                or generation <= self.bound_generation
                or generation == evidence.get('public_reconnect_generation')):
            self.previous_offline = None
            return RECHECK_SECONDS if self.retry_delay else None

        previous = self.previous_offline
        self.previous_offline = (generation, observed)
        if previous is None or generation != previous[0] or not 0 <= observed - previous[1] <= 75:
            self.offline_since = observed
        age = observed - (evidence.get('connection_media_started_at') or observed)
        remaining = self.retry_at - monotonic()
        if remaining > 0:
            return min(RECHECK_SECONDS, max(1, remaining))
        if observed - self.offline_since < RECHECK_SECONDS or age < 30:
            return RECHECK_SECONDS
        if not self.eligible(self.bound_stream):
            return
        player = public_playlist(self.user_id)
        logging.getLogger(__name__).warning('TWITCH_POST_RECONNECT_PLAYLIST generation=%d result=%s', generation, player)
        if (player == 'offline' and self.eligible(self.bound_stream) and 0 <= time.time() - observed <= 10
                and self.transport.reopen_offline(generation)):
            self.retry_delay = (min(MAX_RETRY_SECONDS, 2 * self.retry_delay)
                                if self.retry_delay else FIRST_RETRY_SECONDS)
            self.retry_at = monotonic() + self.retry_delay
            logging.getLogger(__name__).warning('TWITCH_PUBLIC_OFFLINE_RECONNECT generation=%d next_retry_seconds=%d',
                                                generation, self.retry_delay)
        return RECHECK_SECONDS
