"""Decide whether a private conversation can continue from supplied transport facts.

The caller owns observation and shutdown. This module has no access to a
broadcast, process table, scheduler or device driver. Only an operator session
can ask for a second sample. Automated checks retain the strict policy.
"""
from datetime import datetime
import sys
import time

from ravora.safety import age, assess_stream


FIFO = 'fifo_queue_overflows_total'
FIFO_ISSUE = 'FIFO_QUEUE_OVERFLOWS_TOTAL_CHANGED_OR_UNKNOWN'
ACK = 'ack_bytes_observed_total'
PENDING = 'TRANSPORT_NOT_ADVANCING'
# The source normally updates once per second. Duplicate reads never extend the deadline.
NEXT_SAMPLE_SECONDS = 1.6


def read_stream(reader):
    """Treat failing or incomplete observations as unavailable."""
    try:
        value = reader()
        if type(value['transport'].get(ACK)) is int and isinstance(value['runtime'], dict):
            return value
    except (KeyError, TypeError, ValueError, OSError, AttributeError, RuntimeError):
        pass
    return {'transport': {}, 'runtime': {}}


def separate_gpus(snapshot, devices):
    """Require one verified encoder device and a distinct voice device."""
    try:
        encoders, voice = devices(snapshot)
        if not isinstance(encoders, (set, frozenset)) or len(encoders) != 1:
            return False
        video, = encoders
        return (isinstance(video, str) and isinstance(voice, str) and bool(video.strip())
                and bool(voice.strip()) and video.strip() != voice.strip())
    except (KeyError, TypeError, ValueError, OSError, AttributeError, RuntimeError):
        return False


def _valid_observation(snapshot):
    t, r = snapshot['transport'], snapshot['runtime']
    return (all(type(t.get(k)) is int and t[k] >= 0 for k in (
                ACK, FIFO, 'fifo_recovery_failures_total', 'fifo_recovery_reports_total',
                'connection_generation', 'ffmpeg_pid'))
            and t['ffmpeg_pid'] > 0
            and isinstance(r.get('pod_uid'), str) and bool(r['pod_uid'])
            and bool(t.get('ffmpeg_generation')) and t['ffmpeg_generation'] == r.get('ffmpeg_generation'))


class VoiceStreamGuard:
    """Advance the comparison point only after accepting a sample."""

    def __init__(self, baseline, *, interactive=False, reader=None, devices=None):
        self.reader = reader
        self.devices = devices
        self.interactive = interactive
        self.previous = baseline
        self.warning_count = 0
        self.overflow_delta = 0
        self.ack_confirmations = 0
        self.stop_reasons = []
        self.check(baseline, initial=True)

    def _issues(self, snapshot, baseline, error):
        if self.interactive and not _valid_observation(snapshot):
            self._stop(error, ['STREAM_OBSERVATION_INCOMPLETE'])
        issues = assess_stream(snapshot, baseline)
        if self.interactive and baseline:
            before, now = baseline['transport'], snapshot['transport']
            if now['ffmpeg_pid'] != before['ffmpeg_pid']:
                issues.append('FFMPEG_PID_CHANGED')
            if now[FIFO] < before[FIFO]:
                self._stop(error, ['FIFO_COUNTER_RESET'])
        return issues

    def _confirm_ack(self, pending, error):
        """Require progress on the very next observation of the same connection."""
        first = pending['transport']
        remaining = NEXT_SAMPLE_SECONDS - max(0, age(first['observed_at']))
        deadline = time.monotonic() + remaining
        while remaining > 0:
            time.sleep(min(.1, remaining))
            fresh = read_stream(self.reader)
            issues = self._issues(fresh, pending, error)
            now = fresh['transport']
            remaining = deadline - time.monotonic()
            if remaining < 0:
                break
            if now == first and issues == [PENDING]:
                continue
            if issues and issues != [FIFO_ISSUE]:
                self._stop(error, issues)
            interval = datetime.fromisoformat(now['observed_at']) - datetime.fromisoformat(first['observed_at'])
            if not 0 < interval.total_seconds() <= NEXT_SAMPLE_SECONDS:
                self._stop(error, ['ACK_OBSERVATION_TIME_INVALID'])
            if now[ACK] <= first[ACK]:
                self._stop(error, ['ACK_NOT_ADVANCING'])
            return fresh
        self._stop(error, [PENDING, 'ACK_CONFIRMATION_TIMEOUT'])

    def check(self, snapshot, *, initial=False, preparing=False):
        error = 'STREAM_NOT_READY' if initial or preparing else 'STREAM_STATE_CHANGED'
        issues = self._issues(snapshot, None if initial else self.previous, error)
        if not self.interactive:
            if issues:
                self._stop(error, issues)
            return
        t = snapshot['transport']
        recheck = (issues in ([PENDING], [PENDING, FIFO_ISSUE])
                   and t.get('state') == 'TCP_ESTABLISHED' and t.get('fifo_recovering') is False)
        if recheck:
            snapshot = self._confirm_ack(snapshot, error)
            issues = self._issues(snapshot, self.previous, error)
        if issues and issues != [FIFO_ISSUE]:
            self._stop(error, issues)
        before, now = self.previous['transport'], snapshot['transport']
        if recheck or issues:
            if now[ACK] <= before[ACK]:
                self._stop(error, ['ACK_NOT_ADVANCING'])
            if not separate_gpus(snapshot, self.devices):
                self._stop(error, ['GPU_SEPARATION_UNCONFIRMED'])
        if recheck:
            self.ack_confirmations += 1
            print('The next sample confirmed TCP acknowledgement progress on the same connection.', flush=True)
        if issues:
            self.warning_count += 1
            self.overflow_delta += now[FIFO] - before[FIFO]
            print(f'Warning: send queue overflows {before[FIFO]} → {now[FIFO]}. '
                  'Acknowledgements advanced. Video and speech use distinct devices.', flush=True)
        self.previous = snapshot

    def _stop(self, error, reasons):
        self.stop_reasons = reasons
        print('Conversation stopped: ' + ', '.join(reasons), file=sys.stderr, flush=True)
        raise RuntimeError(error)
