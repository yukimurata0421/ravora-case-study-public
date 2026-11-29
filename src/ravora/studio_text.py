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


def submit(program, identifier, text):
    try:
        value = clean(text, 1000)
    except ValueError:
        raise RequestError('INVALID_COMMENT_TEXT') from None
    inbox = program.pipeline.inbox
    comment = host_comment(inbox, identifier, value)
    with program.lock:
        prior = existing(inbox, comment)
        if prior is None:
            if program.stopped.is_set() or program.slot_draining:
                raise RequestError('PROGRAM_STOPPED', 409)
            if program.pipeline.paused_reason:
                raise RequestError('CONVERSATION_PAUSED', 409)
            admission = inbox.put(comment)
            if admission == 'queued':
                program.next_check = 0
                return {'status': 'queued'}
            prior = existing(inbox, comment)
        if prior is None or prior[2] != value:
            raise RequestError('INPUT_ID_REUSED', 409)
        if prior[0] == 'dropped':
            code = 'HOST_COMMENT_BUSY' if prior[1] == 'viewer_already_pending' else 'HOST_COMMENT_QUEUE_FULL'
            raise RequestError(code, 409)
        return {'status': prior[0], 'reason': prior[1]}
