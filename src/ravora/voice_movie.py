"""Record an explicitly requested clip of the current local session only."""

from __future__ import annotations

import asyncio
import hmac
import json
import re
import time
from threading import Event

LIMIT_MS = 120_000
RAY_BYTES_MS = 48 * 2
MAX_BODY = LIMIT_MS * RAY_BYTES_MS + 8192


class Clip:
    def __init__(self, identifier, journal):
        self.identifier = identifier
        self.start = time.monotonic() * 1000
        self.cursor = journal.sequence
        self.inputs = {}
        self.samples = 0
        self.timer = None
        self.encoding = False
        self.stopped = Event()
        self.invalid = False

    def mic(self, flow, data, captured_ms):
        # Only accepted host PCM can enter the clip. Trim pre-roll by capture time.
        if self.encoding or self.invalid or flow is None:
            return
        end = (time.monotonic() * 1000 if captured_ms is None else captured_ms) - self.start
        if end <= 0 or end > LIMIT_MS:
            return
        self.samples += len(data) // 2
        if self.samples > (LIMIT_MS + 1000) * 16 or len(self.inputs) > 200:
            self.invalid = True
            return
        if flow.number not in self.inputs:
            self.inputs[flow.number] = [flow.zero - self.start, bytearray(), end]
        entry = self.inputs[flow.number]
        entry[1].extend(data)
        # Account for batches of initial frames and subsequent scheduling delays.
        entry[2] = min(entry[2], end - len(entry[1]) / 32)

    def snapshot(self, journal, duration, signals):
        if self.invalid:
            raise ValueError
        mic = bytearray(duration * 32)
        for _, block, start in self.inputs.values():
            offset = round(start * 16) * 2
            lo, hi = max(0, offset), min(len(mic), offset + len(block))
            if hi > lo:
                mic[lo:hi] = block[lo - offset : hi - offset]
        events = []
        # Include only known timing events for inputs heard in the selected interval.
        latest = journal.sequence
        while self.cursor < latest:
            page = journal.read(self.cursor)
            if self.cursor != page['start'] or page['cursor'] <= self.cursor:
                raise ValueError
            for n, elapsed, kind, branch, x, y, z in page['events']:
                if n not in self.inputs:
                    continue
                stamp = self.inputs[n][0] + elapsed
                if 0 <= stamp <= duration:
                    events.append((stamp, n, kind, branch, x, y))
            self.cursor = page['cursor']

        for n, at in signals:
            if type(n) is not int or type(at) not in (int, float) or not 0 <= at <= duration:
                raise ValueError
            if n in self.inputs:
                events.append((at, n, 'signal', 0, 0, 0))
        return mic, sorted(events)


def capture(session, data, source, captured_ms):
    if getattr(session, 'movie', None) is not None and source == 'dell' and not session.mic_muted:
        try:
            row = session.evaluation.rows.get(session.key)
            if row and not row.get('capture_closed') and not session.evaluation.errors and not session.evaluation.limit:
                session.movie.mic(session.flow, data, captured_ms)
        except Exception:
            # Capture errors invalidate the clip without terminating the conversation.
            session.movie.invalid = True


def available():
    try:
        from ravora.voice_movie_render import ready
    except ImportError:
        return False
    return ready()


def clear(session, clip):
    if session.movie is clip:
        session.movie = None
    if clip:
        clip.stopped.set()
        if clip.timer:
            clip.timer.cancel()


async def request(server, action, headers, reader, timeout):
    """Require a matching origin, bearer, session and clip ID for every action."""
    blank = b'{}', 'application/json'
    if not hmac.compare_digest(headers.get('authorization', ''), 'Bearer ' + server.secret):
        return 401, *blank
    if headers.get('origin') != server.origin:
        return 403, *blank
    binding, session = server.conversation_session(), server.session
    if not binding or headers.get('x-ray-session') != binding or server.default_input != 'dell':
        return 409, *blank
    identifier = headers.get('x-ray-clip', '')
    length = headers.get('content-length', '')
    if (
        not re.fullmatch('[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}', identifier)
        or not re.fullmatch('[0-9]{1,8}', length)
        or 'transfer-encoding' in headers
        or (action != 'finish' and length != '0')
    ):
        return 400, *blank
    clip = session.movie
    if action == 'start':
        if (
            clip
            or server.movie_busy
            or server.evaluation.errors
            or getattr(server.evaluation, 'limit', None)
            or not available()
        ):
            return 409, *blank
        clip = session.movie = Clip(identifier, session.observer)
    if not clip or clip.identifier != identifier or clip.encoding:
        return 409, *blank
    if action == 'cancel':
        clear(session, clip)
        return 200, *blank
    if action in ('start', 'ping'):
        if clip.timer:
            clip.timer.cancel()
        lease = min(12, (clip.start + LIMIT_MS + 5000) / 1000 - time.monotonic())
        clip.timer = asyncio.get_running_loop().call_later(max(0, lease), clear, session, clip)
        return 200, json.dumps(dict(start=clip.start)).encode(), 'application/json'
    if (
        action != 'finish'
        or headers.get('content-type') != 'application/octet-stream'
        or not 4 < int(length) <= MAX_BODY
    ):
        return 400, *blank
    clip.encoding = server.movie_busy = True
    clip.timer.cancel()
    try:
        timeout.reschedule(asyncio.get_running_loop().time() + 20)
        data = await reader.readexactly(int(length))
        size = int.from_bytes(data[:4], 'little')
        if not 0 < size <= 8188 or session is not server.session or session.movie is not clip:
            return 409, *blank
        meta = json.loads(data[4 : 4 + size])
        duration = meta['duration']
        ray = memoryview(data)[4 + size :]
        if (
            type(duration) is not int
            or not 3000 <= duration <= LIMIT_MS
            or len(ray) != duration * RAY_BYTES_MS
            or duration > time.monotonic() * 1000 - clip.start + 100
            or not isinstance(meta['signals'], list)
            or len(meta['signals']) > 200
        ):
            return 400, *blank
        mic, events = clip.snapshot(session.observer, duration, meta['signals'])
        if mic.count(0) == len(mic) or data.count(0, 4 + size) == len(ray):
            return 422, *blank
        from ravora.voice_movie_render import encode

        timeout.reschedule(asyncio.get_running_loop().time() + 200)
        # Encode off the input loop. Recheck the session before returning the result.
        movie = await asyncio.to_thread(encode, mic, ray, events, duration, clip.stopped)
        if (
            session is not server.session
            or session.movie is not clip
            or binding != server.conversation_session()
        ):
            return 409, *blank
        return 200, movie, 'video/mp4'
    except (ValueError, TypeError, KeyError, RecursionError):
        return 400, *blank
    except Exception:
        return 503, *blank
    finally:
        clear(session, clip)
        server.movie_busy = False
