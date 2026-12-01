"""Read-only per-input timings for the authenticated studio display."""
from functools import lru_cache
from pathlib import Path
import math
import re
import sqlite3
import subprocess
import time

from ravora.database import Connection


def checkout_revision():
    root = Path(__file__).resolve().parents[2]
    # An installed wheel can live inside an unrelated Git checkout.
    if not (root / '.git').exists():
        return None
    try:
        result = subprocess.run(['git', '-C', str(root), 'rev-parse', '--short=12', 'HEAD'],
                                capture_output=True, text=True, timeout=1, check=True)
        head = result.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return head if re.fullmatch('[0-9a-f]{7,40}', head) else None


@lru_cache(maxsize=1)
def checkout_hardware():
    def read(path):
        try:
            return path.read_text().strip()
        except OSError:
            return ''
    host = read(Path('/sys/class/dmi/id/product_name'))
    gpus = []
    for path in sorted(Path('/proc/driver/nvidia/gpus').glob('*/information')):
        match = re.search(r'^Model:\s*([^\n]+)', read(path), re.M)
        if match and match[1] not in gpus:
            gpus.append(match[1])
    return {'checkout': checkout_revision(),
            'hardware': ' / '.join(filter(None, [host, *gpus])) or None}


def elapsed(value):
    return round(value, 1) if isinstance(value, (int, float)) and math.isfinite(value) and value >= 0 else None


def live_events(program, turn):
    if turn:
        pending = program.pipeline.prepared
        for bridge in (program.bridge, getattr(pending, 'bridge', None)):
            if bridge is not None:
                batch = bridge.poll(0)
                if (batch['token'] or {}).get('turn_id') == turn:
                    return batch['events']
    return ()


def snapshot(program):
    clock_in = time.time()*1000
    inbox = program.pipeline.inbox
    meta = {**checkout_hardware(), 'release': getattr(program, '_turn_playout_release', None)}
    with Connection(inbox.store.path, readonly=True) as db:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN')
        session = db.execute('SELECT started FROM studio_sessions WHERE session=?', (inbox.session,)).fetchone()
        meta['started'] = session[0] if session else None
        row = db.execute("""SELECT i.receipt,i.source,i.status,i.received,i.turn_id,i.first_written,i.ready_at,i.played_at, b.message_id,
                        json_extract(t.metrics,'$.clock_started_at') AS origin,
                        json_extract(t.metrics,'$.host_timing.budget_end') AS dispatch_at,
                        json_extract(t.metrics,'$.host_recorded') AS recorded,
                        json_extract(t.metrics,'$.first_text_ms') AS llm_ms,
                        json_extract(t.metrics,'$.first_pcm_ms') AS pcm_ms,
                        json_extract(t.metrics,'$.first_audio_ready_ms') AS audio_ms
                    FROM studio_inputs i LEFT JOIN comment_inbox b ON b.receipt=i.receipt LEFT JOIN conversation_turns t ON t.turn_id=i.turn_id
                    WHERE i.session=? AND i.source IN ('twitch','youtube','live-host')
                    ORDER BY i.received DESC,i.rowid DESC LIMIT 1""", (inbox.session,)).fetchone()
        primary = None
        if row and row['turn_id']:
            primary = db.execute("""SELECT p.id,p.attempted,p.code FROM api_usage a JOIN provider_calls p ON p.id=a.id
                        WHERE a.turn_id=? AND a.provider='gemini' AND p.operation='generate'
                          AND json_extract(p.summary,'$.comment_characters') IS NOT NULL
                        ORDER BY a.created_at LIMIT 1""", (row['turn_id'],)).fetchone()
    data = {'observed': time.time(), 'meta': meta, 'turn': None}
    if row is None:
        data['clock_ms'] = [clock_in, time.time()*1000]
        return data
    received = row['received']
    llm = elapsed(row['llm_ms']) if primary and primary['attempted'] else None
    pcm = elapsed(row['pcm_ms'])
    audio = elapsed(row['audio_ms'])
    origin = row['origin']
    dispatch_at = row['dispatch_at']
    for event in live_events(program, row['turn_id']):
        if origin is None:
            origin = event.get('clock_started_at')
        if (dispatch_at is None and primary and primary['attempted'] and event['kind']=='call_dispatched'
                and event.get('call_id')==primary['id'] and origin is not None):
            dispatch_at = origin + event['elapsed_ms']/1000
        if (llm is None and primary and primary['attempted'] and event['kind'] == 'call_response_received'
                and event.get('call_id') == primary['id']):
            llm = elapsed(event.get('elapsed_ms'))
        if audio is None and event['kind'] == 'audio' and event.get('index') == 0:
            audio = elapsed(event.get('elapsed_ms'))
    written, ready = row['first_written'], row['ready_at']
    play_us = round((written - received) * 1_000_000) if written is not None and written >= received else None
    turn = {'key': row['receipt'], 'source': row['source'], 'status': row['status'], 'received': received,
            'llm_ms': llm, 'authored': bool(primary and primary['code'] == 'AUTHORED_PUBLIC_REPLY'),
            'audio_ms': pcm if pcm is not None else audio, 'audio_kind': 'pcm' if pcm is not None else 'chunk',
            'play_ms': play_us / 1000 if play_us is not None else None,
            'within_target': play_us <= 1_800_000 if play_us is not None else None}
    if turn['audio_ms'] is None and ready is not None:
        turn.update(audio_ms=elapsed((ready-received)*1000), audio_kind='buffer')
    def since_receipt(stamp):
        return elapsed((stamp-received)*1000) if stamp is not None else None

    def generation_phase(ms):
        return since_receipt(origin+ms/1000) if origin is not None and ms is not None else None

    input_id = row['message_id'] or ''
    typed = row['source']=='live-host' and re.fullmatch(r'text:[0-9a-f]{32}', input_id)
    audio_elapsed = generation_phase(pcm if pcm is not None else audio)
    turn.update(input_id=input_id[5:] if typed else None, recorded=bool(row['recorded']),
                receipt_llm_ms=generation_phase(llm), receipt_dispatch_ms=since_receipt(dispatch_at),
                receipt_audio_ms=audio_elapsed if audio_elapsed is not None else since_receipt(ready),
                receipt_audio_kind=turn['audio_kind'] if audio_elapsed is not None else 'buffer',
                receipt_played_ms=since_receipt(row['played_at']), client_ms=None,
                client_error_ms=None, client_total_ms=None)
    sample = getattr(program,'host_client_clocks',{}).get(row['receipt']) if typed else None
    if sample:
        sent, error = sample
        transit = received*1000 - sent
        if -error <= transit <= 60000:
            turn['client_ms'] = round(max(0, transit), 3)
            turn['client_error_ms'] = error
            if play_us is not None:
                turn['client_total_ms'] = round(turn['client_ms']+turn['play_ms'], 3)
    data['clock_ms'] = [clock_in, time.time()*1000]
    data['turn'] = turn
    return data
