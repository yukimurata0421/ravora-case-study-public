"""Twitch channel evidence and metadata for the scheduled Ray broadcaster."""
from contextlib import contextmanager
import fcntl
import os
import re
import time
from urllib.parse import urlencode

import requests

from ravora.settings import read_env
from ravora.twitch_identity import channel_login
from ravora.twitch_chat import OAUTH, TwitchError, TwitchOAuth, cli_config_path
from ravora.youtube_auth import read_private, save_private

HELIX = 'https://api.twitch.tv/helix/'

METADATA_SCOPE = 'channel:manage:broadcast'
PIN_SCOPES = ('user:write:chat', 'moderator:manage:chat_messages')


def authorize_metadata(directory, *, announce=print):
    authorize_channel(directory/'schedule-oauth.json', (METADATA_SCOPE,), announce=announce)


def authorize_pin(directory):
    authorize_channel(directory/'pin-oauth.json', PIN_SCOPES)


def authorize_channel(path, scopes, *, announce=print):
    requested = ' '.join(scopes)
    client = read_env(cli_config_path())['CLIENTID']
    with requests.Session() as http:
        http.trust_env = False
        def post(endpoint, fields):
            return http.post(OAUTH+endpoint, data=fields, allow_redirects=False, timeout=10)
        response = post('device', {'client_id':client, 'scopes':requested})
        if response.status_code != 200:
            raise TwitchError('TWITCH_DEVICE_START_FAILED')
        device = response.json()
        code = device['user_code']
        if not re.fullmatch('[A-Z0-9-]{4,20}', code):
            raise TwitchError('TWITCH_DEVICE_CODE_INVALID')
        announce('https://www.twitch.tv/activate?' + urlencode({'public':'true','device-code':code}), flush=True)
        wait = max(5, int(device['interval']))
        deadline = time.monotonic() + int(device['expires_in'])
        while time.monotonic() + wait < deadline:
            time.sleep(wait)
            response = post('token', {'client_id':client,'scopes':requested,'device_code':device['device_code'],
                                      'grant_type':'urn:ietf:params:oauth:grant-type:device_code'})
            values = response.json()
            if response.status_code == 200:
                access = TwitchOAuth._token(values, 'access_token')
                refresh = TwitchOAuth._token(values, 'refresh_token')
                check = http.get(OAUTH+'validate', headers={'Authorization':'OAuth '+access},
                                 timeout=6, allow_redirects=False)
                identity = check.json()
                if (check.status_code != 200 or identity.get('client_id') != client
                        or identity.get('login') != channel_login() or not set(scopes).issubset(identity.get('scopes', []))
                        or not re.fullmatch(r'[0-9]{1,32}', str(identity.get('user_id','')))):
                    raise TwitchError('TWITCH_SCHEDULE_AUTHORIZATION_MISMATCH')
                path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
                grant = {'client_id':client,'user_id':identity['user_id'],
                         'access_token':access,'refresh_token':refresh}
                if path.name == 'schedule-oauth.json':
                    with metadata_lock(path):
                        save_private(path, grant)
                else:
                    save_private(path, grant)
                return
            reason = values.get('message') or values.get('error')
            if reason == 'slow_down':
                wait += 5
            elif reason != 'authorization_pending':
                raise TwitchError('TWITCH_DEVICE_AUTHORIZATION_FAILED')
    raise TwitchError('TWITCH_DEVICE_AUTHORIZATION_EXPIRED')


class MetadataAuthorization:
    """Refresh at most once per preflight, including a 401 during the offline wait."""
    def __init__(self, directory, http):
        self.directory = directory
        self.http = http
        self.oauth = metadata_grant(directory, http)
        self.renewed = False

    def request(self, send, endpoint, **options):
        response = send(HELIX + endpoint, headers=headers(self.oauth), **options)
        if response.status_code == 401 and not self.renewed:
            self.renewed = True
            self.oauth = metadata_grant(self.directory, self.http, rejected=self.oauth)
            response = send(HELIX + endpoint, headers=headers(self.oauth), **options)
        return response


def helix_request(send, auth, endpoint, **options):
    options.update(timeout=6, allow_redirects=False)
    if isinstance(auth, MetadataAuthorization):
        return auth.request(send, endpoint, **options)
    return send(HELIX + endpoint, headers=auth, **options)


def query(http, headers, endpoint, params):
    response = helix_request(http.get, headers, endpoint, params=params)
    if response.status_code != 200:
        raise TwitchError(f'TWITCH_HELIX_HTTP_{response.status_code}')
    try:
        data = response.json()
    except ValueError:
        raise TwitchError('TWITCH_HELIX_INVALID_DATA') from None
    if not isinstance(data, dict) or not isinstance(data.get('data'), list):
        raise TwitchError('TWITCH_HELIX_INVALID_DATA')
    return data


def headers(oauth):
    return {'Client-Id':oauth.client_id, 'Authorization':'Bearer '+oauth.access}


@contextmanager
def metadata_lock(path):
    # The refresh token can be single-use. Keep a stable lock across atomic file replacement.
    fd = os.open(path.with_suffix('.lock'), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def metadata_grant(directory, http, *, rejected=None):
    path = directory/'schedule-oauth.json'
    if not path.is_file():
        raise TwitchError('TWITCH_CHANNEL_AUTHORIZATION_REQUIRED')
    with metadata_lock(path):
        return channel_grant(path, http, (METADATA_SCOPE,), rejected=rejected)


def channel_grant(path, http, scopes, *, rejected=None):
    if not path.is_file():
        raise TwitchError('TWITCH_CHANNEL_AUTHORIZATION_REQUIRED')
    grant = read_private(path)
    oauth = TwitchOAuth(cli_config_path(), path, http, channel_grant=grant)
    if grant.get('client_id') != oauth.client_id or not grant.get('user_id'):
        raise TwitchError('TWITCH_SCHEDULE_AUTHORIZATION_MISMATCH')
    if rejected is not None and (oauth.user_id, oauth.client_id) != (rejected.user_id, rejected.client_id):
        raise TwitchError('TWITCH_SCHEDULE_AUTHORIZATION_MISMATCH')
    if rejected is not None and oauth.access == rejected.access:
        oauth._refresh()
    identity = oauth.validate(scope=scopes[0], refresh_on_401=rejected is None)
    if identity.get('login') != channel_login() or not set(scopes).issubset(identity.get('scopes', [])):
        raise TwitchError('TWITCH_SCHEDULE_AUTHORIZATION_MISMATCH')
    return oauth


def category_id(http, auth):
    rows = query(http, auth, 'games', {'name':'Just Chatting'})['data']
    if len(rows) != 1 or rows[0].get('name') != 'Just Chatting' or not re.fullmatch(r'[0-9]+',rows[0].get('id','')):
        raise TwitchError('TWITCH_JUST_CHATTING_UNAVAILABLE')
    return rows[0]['id']


def offline(http, auth, identity, previous=None, until=0, stop=None):
    seen_offline = False
    while True:
        if stop is not None and stop.is_set():
            raise TwitchError('TWITCH_SLOT_RESTART_CANCELLED')
        rows = query(http, auth, 'streams', {'user_id':identity})['data']
        if not rows:
            if not previous or seen_offline:
                return
            seen_offline = True
        else:
            if not previous or len(rows) != 1 or rows[0].get('id') != previous or rows[0].get('user_id') != identity:
                raise TwitchError('TWITCH_CHANNEL_ALREADY_LIVE')
            seen_offline = False
        if time.time() + 4 >= until:
            raise TwitchError('TWITCH_SLOT_EXPIRED')
        if stop is None:
            time.sleep(4)
        else:
            stop.wait(4)


def channel_data(http, auth, identity):
    rows = query(http, auth, 'channels', {'broadcaster_id':identity})['data']
    if len(rows)!=1 or rows[0].get('broadcaster_id')!=identity or rows[0].get('broadcaster_login')!=channel_login():
        raise TwitchError('TWITCH_SCHEDULE_AUTHORIZATION_MISMATCH')
    return rows[0]


def fresh_channel(directory, language, stop):
    channel = prepare_channel(directory,language,update=False,independent_chat=True,stop=stop)
    if channel.get('offline') is not True:
        raise TwitchError('TWITCH_OFFLINE_UNCONFIRMED')
    if not channel['matches_slot']:
        raise TwitchError('TWITCH_CHANNEL_UPDATE_UNCONFIRMED')
    return channel


def transient_read(exc):
    if isinstance(exc, requests.exceptions.SSLError):
        return False
    if isinstance(exc, (requests.ConnectionError, requests.Timeout)):
        return True
    return isinstance(exc, TwitchError) and str(exc) in {
        prefix+str(status) for status in (429,500,502,503,504)
        for prefix in ('TWITCH_HELIX_HTTP_','TWITCH_CHAT_VALIDATE_HTTP_')
    }


def retryable_start(code):
    return transient_read(TwitchError(code)) or code in {
        'TWITCH_NETWORK_UNAVAILABLE', 'TWITCH_HELIX_HTTP_401', 'TWITCH_METADATA_HTTP_401',
        'TWITCH_CHAT_VALIDATE_HTTP_401',
        'TWITCH_METADATA_HTTP_429', 'RAY_PUBLISHER_ALREADY_RUNNING',
        'TWITCH_CHANNEL_ALREADY_LIVE', 'TWITCH_SLOT_EXPIRED', 'TWITCH_OFFLINE_UNCONFIRMED',
        'TWITCH_HELIX_INVALID_DATA',
    }


def recovery_channel(directory, language, previous, until, stop):
    # Long outages can affect Helix too. Only repeat the read-only preflight.
    while not stop.is_set() and time.time() < until:
        try:
            return prepare_channel(directory,language,update=False,previous=previous,until=until,
                                   independent_chat=True,stop=stop)
        except (requests.RequestException,TwitchError) as exc:
            if not transient_read(exc):
                raise
        stop.wait(min(4,max(0,until-time.time())))
    raise TwitchError('TWITCH_SLOT_RESTART_CANCELLED' if stop.is_set() else 'TWITCH_SLOT_EXPIRED')


def prepare_channel(directory, language, *, update, previous=None, until=0, independent_chat=False, stop=None):
    """Verify the channel, optionally match the chat grant, and reconcile the metadata update."""
    with requests.Session() as http:
        http.trust_env = False
        auth = MetadataAuthorization(directory, http)
        meta = auth.oauth
        if not independent_chat:
            chat = TwitchOAuth(cli_config_path(), directory/'oauth.json', http)
            if chat.validate().get('login') != channel_login() or chat.user_id != meta.user_id:
                raise TwitchError('TWITCH_CHAT_ACCOUNT_MISMATCH')
        offline(http,auth,meta.user_id,previous,until,stop)
        category = category_id(http,auth)
        current = channel_data(http,auth,meta.user_id)
        def matches(row):
            return (row.get('game_id') == category and row.get('broadcaster_language') == language
                    and any(t.casefold() == 'vtuber' for t in row.get('tags',[])))
        if update and not matches(current):
            body = {'game_id':category,'broadcaster_language':language}
            tags = current.get('tags',[])
            if not any(t.casefold() == 'vtuber' for t in tags):
                if len(tags)>=10:
                    raise TwitchError('TWITCH_TAG_SLOTS_FULL')
                body['tags'] = [*tags,'VTuber']
            write_unknown = True
            try:
                response = helix_request(http.patch,auth,'channels',params={'broadcaster_id':meta.user_id},
                                         json=body)
                if response.status_code not in (204,) and response.status_code < 500:
                    raise TwitchError(f'TWITCH_METADATA_HTTP_{response.status_code}')
                write_unknown = response.status_code != 204
            except requests.RequestException:
                pass  # Outcome may be unknown. Reconcile with GET, without another PATCH.
            for delay in (0, 1, 2):
                time.sleep(delay)
                try:
                    current = channel_data(http,auth,meta.user_id)
                except (requests.RequestException, TwitchError) as exc:
                    if not write_unknown:
                        raise
                    if transient_read(exc):
                        continue
                    raise TwitchError('TWITCH_CHANNEL_UPDATE_UNCONFIRMED') from exc
                if matches(current):
                    break
            else:
                raise TwitchError('TWITCH_CHANNEL_UPDATE_UNCONFIRMED')
        return {'broadcaster':channel_login(), 'offline':True, 'metadata_authorized':True, 'matches_slot':matches(current),
                **({'user_id':meta.user_id,'client_id':meta.client_id} if independent_chat else {})}
