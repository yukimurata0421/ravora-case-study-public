"""Per-run Twitch transport diagnostics. File I/O stays off the media and ACK threads."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import logging
import os
import threading
import time


JST = timezone(timedelta(hours=9))
INTERVAL = 1.0
logger = logging.getLogger(__name__)


def _write_batch(output, rows, session, previous):
    for row in rows:
        row['studio_session'] = session
        row['at_jst'] = datetime.fromtimestamp(row['timestamp'], JST).isoformat(timespec='milliseconds')
        row['mux_bps'] = None
        if row['event'] != 'overflow':
            if previous is not None and previous['attempt'] == row['attempt']:
                seconds = row['monotonic'] - previous['monotonic']
                if seconds > 0:
                    row['mux_bps'] = round((row['muxed_bytes'] - previous['muxed_bytes']) * 8 / seconds)
            previous = row
        output.write(json.dumps(row, separators=(',', ':'), allow_nan=False) + '\n')
    output.flush()
    return previous


def _record(transport, path, session, stop):
    try:
        with open(path, 'x', encoding='utf-8',
                  opener=lambda name, flags: os.open(name, flags, 0o600)) as output:
            previous = None
            while True:
                due = time.monotonic() + INTERVAL
                final = stop.is_set()
                rows = transport.history_batch(final=final)
                previous = _write_batch(output, rows, session, previous)
                if final:
                    return
                stop.wait(max(0, due - time.monotonic()))
    except Exception:
        # Diagnostics are optional. Don't log native exceptions or retry on a full disk.
        logger.warning('TWITCH_TRANSPORT_HISTORY_UNAVAILABLE')


@contextmanager
def transport_history(transport, run_dir, session):
    stop = threading.Event()
    worker = threading.Thread(target=_record, args=(transport, run_dir / 'transport.jsonl', session, stop),
                              name='ray-transport-history', daemon=True)
    try:
        worker.start()
    except RuntimeError:
        logger.warning('TWITCH_TRANSPORT_HISTORY_UNAVAILABLE')
        yield
        return
    try:
        yield
    finally:
        stop.set()
        worker.join(timeout=1)
        if worker.is_alive():
            logger.warning('TWITCH_TRANSPORT_HISTORY_FLUSH_TIMEOUT')
