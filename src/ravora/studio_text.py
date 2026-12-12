"""Typed public host turns from the authenticated STT console."""
import re
import time

from ravora.comments import Comment, clean
from ravora.developer_http import RequestError


def host_comment(inbox, identifier, text=''):
    if not isinstance(identifier, str) or not re.fullmatch('[0-9a-f]{32}', identifier):
        raise RequestError('INVALID_INPUT_ID')
    return Comment('live-host', inbox.session, 'text:' + identifier, 'host', 'Host', text, time.time())


def existing(inbox, comment):
    with inbox.store.connect() as db:
        return db.execute('SELECT status,reason,text FROM comment_inbox WHERE session=? AND receipt=?',
                          (inbox.session, comment.receipt)).fetchone()


def status(program, identifier):
    inbox = program.pipeline.inbox
    row = existing(inbox, host_comment(inbox, identifier))
    if row is None:
        raise RequestError('HOST_COMMENT_NOT_FOUND', 404)
    return {'status': row[0], 'reason': row[1]}


def client_sample(value):
    import math
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        sent, error = map(float, value.split(','))
    except ValueError:
        return None
    if math.isfinite(sent) and math.isfinite(error) and 0 <= error <= 2500 and abs(time.time()*1000-sent) <= 60000:
        return sent, error
    return None


def submit(program, identifier, text, *, client_clock=None):
    # The authenticated HTTP handler has read the entire comment. Include local admission waits.
    received_at = time.time()
    try:
        value = clean(text, 1000)
    except ValueError:
        raise RequestError('INVALID_COMMENT_TEXT') from None
    inbox = program.pipeline.inbox
    comment = host_comment(inbox, identifier, value)
    with program.lock:
        lock_acquired = time.time()
        prior = existing(inbox, comment)
        if prior is None:
            if program.stopped.is_set() or program.slot_draining:
                raise RequestError('PROGRAM_STOPPED', 409)
            if program.pipeline.paused_reason:
                raise RequestError('CONVERSATION_PAUSED', 409)
            admission = inbox.put(comment, received_at=received_at)
            if admission == 'queued':
                sample = client_sample(client_clock)
                if sample is not None:
                    cache = getattr(program, 'host_client_clocks', None)
                    if cache is None:
                        cache = program.host_client_clocks = {}
                    cache[comment.receipt] = sample
                    if len(cache) > 64:
                        del cache[next(iter(cache))]
                program.last_host_admission = (comment.receipt, lock_acquired, time.time())
                program.next_check = 0
                return {'status': 'queued'}
            prior = existing(inbox, comment)
        if prior is None or prior[2] != value:
            raise RequestError('INPUT_ID_REUSED', 409)
        if prior[0] == 'dropped':
            code = 'HOST_COMMENT_BUSY' if prior[1] == 'viewer_already_pending' else 'HOST_COMMENT_QUEUE_FULL'
            raise RequestError(code, 409)
        return {'status': prior[0], 'reason': prior[1]}
