"""本人用の入力だけを扱う。配信用の投稿キューや投稿者情報には接続しない。

認証済みの端末ごとに発話を直列に処理する。未再生の入力は再起動時に復元しない。
永続化は従来の source_events / developer_inputs / conversation_turns と既存の期限を使う。
"""

import threading
import time
from collections import Counter
from dataclasses import dataclass
from uuid import uuid4


@dataclass
class Pending:
    receipt: str
    session: str
    expires: float
    status: str = 'queued'
    turn: str | None = None


class PrivateInputs:
    """One-use association between the server's turn and the accepted source."""

    def __init__(self, owner):
        self.owner = owner
        self.lock = threading.RLock()
        self.turns = {}

    def __call__(self, store, **options):
        return DeveloperInbox(store, self, **options)

    def consume(self, db, turn, viewer, text, now):
        if viewer == 'voice-draft' and not text:
            return None
        with self.lock:
            pending = self.turns.pop(turn, None)
        if not pending or pending.expires <= now or pending.status != 'processing':
            raise ValueError('UNBOUND_DEVELOPER_TURN')
        source = db.execute(
            """SELECT id,is_deleted,raw_purged_at,stream_id,stream_id,received_at,viewer_key
            FROM source_events WHERE id=? AND stream_id=? AND 'cloud:'||viewer_key=? AND text=?
              AND is_deleted=0 AND raw_purged_at IS NULL AND expires_at>?
              AND ((platform='developer' AND viewer_key=?) OR platform='ray-initiative')""",
            (pending.receipt, pending.session, viewer, text, now, self.owner),
        ).fetchone()
        if not source:
            raise ValueError('INVALID_DEVELOPER_TURN')
        return source


class DeveloperInbox:
    def __init__(
        self, store, inputs, *, scope, ttl=45, capacity=5, relationships_enabled=False, clock=time.time
    ):
        if scope != 'cloud':
            raise ValueError('PRIVATE_CONSOLE_ONLY')
        self.store, self.inputs, self.clock = store, inputs, clock
        self.session = uuid4().hex
        self.ttl, self.capacity = ttl, capacity
        self._active = {}
        self._finished = Counter()
        self._closed = False

    def put(self, comment, **options):
        if not (
            comment.stream_id == self.session
            and (
                (comment.source == 'developer' and comment.viewer == self.inputs.owner)
                or (comment.source == 'ray-initiative' and comment.author_id == 'ray')
            )
        ):
            raise ValueError('UNEXPECTED_PRIVATE_CONSOLE_SOURCE')
        now = self.clock()
        expires = min(now, comment.published_at) + self.ttl
        with self.inputs.lock:
            self._expire(now)
            if self._closed or len(self._active) >= self.capacity or expires <= now:
                return 'dropped'
            with self.store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                if db.execute('SELECT 1 FROM source_events WHERE id=?', (comment.receipt,)).fetchone():
                    return 'duplicate'
                self.store.record_source(db, comment, now)
            self._active[comment.receipt] = Pending(comment.receipt, self.session, expires)
            return 'queued'

    def _expire(self, now):
        for row in tuple(self._active.values()):
            if row.expires <= now and row.status in ('queued', 'claimed'):
                self.finish(row.receipt, 'expired')

    def _source(self, receipt):
        with self.store.connect() as db:
            return db.execute(
                """SELECT platform,text,viewer_key FROM source_events
                WHERE id=? AND stream_id=? AND is_deleted=0 AND raw_purged_at IS NULL AND expires_at>?
                  AND ((platform='developer' AND viewer_key=?) OR platform='ray-initiative')""",
                (receipt, self.session, self.clock(), self.inputs.owner),
            ).fetchone()

    def take(self, *, only_receipt=None, viewer_only=False, **options):
        with self.inputs.lock:
            self._expire(self.clock())
            if viewer_only or any(r.status != 'queued' for r in self._active.values()):
                return None
            for row in tuple(self._active.values()):
                if only_receipt is not None and row.receipt != only_receipt:
                    continue
                data = self._source(row.receipt)
                if not data:
                    self.finish(row.receipt, 'removed')
                    continue
                source, text, viewer = data
                row.status = 'claimed'
                return {
                    'receipt': row.receipt,
                    'source': source,
                    'comment': text,
                    'viewer': viewer,
                    'display_name': 'Ray' if source == 'ray-initiative' else 'Developer',
                }
        return None

    def claim_idle_initiative(self, comment):
        with self.inputs.lock:
            if self._active or comment.source != 'ray-initiative' or self.put(comment) != 'queued':
                return None
            return self.take(only_receipt=comment.receipt)

    def claimed(self, receipt):
        with self.inputs.lock:
            self._expire(self.clock())
            row = self._active.get(receipt)
            if row and row.status == 'claimed':
                source = self._source(receipt)
                if source:
                    return source[1:]
        raise ValueError('COMMENT_NO_LONGER_AVAILABLE')

    def bind(self, receipt, turn_id, *, prefetched=False):
        with self.inputs.lock:
            self._expire(self.clock())
            row = self._active.get(receipt)
            if (
                not row
                or row.status != 'claimed'
                or turn_id in self.inputs.turns
                or not self._source(receipt)
            ):
                return False
            row.turn, row.status = turn_id, 'processing'
            self.inputs.turns[turn_id] = row
            return True

    def playable(self, receipt):
        with self.inputs.lock:
            row = self._active.get(receipt)
            return bool(
                row
                and row.status in ('processing', 'generated')
                and row.expires > self.clock()
                and self._source(receipt)
            )

    def removed_turn(self, turn_id):
        with self.inputs.lock:
            return any(r.turn == turn_id and not self._source(r.receipt) for r in self._active.values())

    def finish(self, receipt, status, reason=None):
        with self.inputs.lock:
            row = self._active.get(receipt)
            if not row:
                return
            row.status = status
            if row.turn:
                self.inputs.turns.pop(row.turn, None)
            if status != 'generated':
                self._active.pop(receipt)
                self._finished[status] += 1

    def requests_attempted(self):
        with self.store.connect() as db:
            return db.execute(
                """SELECT coalesce(sum(p.attempted),0) FROM provider_calls p
                JOIN conversation_turns t ON t.turn_id=p.turn_id WHERE t.usage_session=?""",
                (self.session,),
            ).fetchone()[0]

    def summary(self):
        with self.inputs.lock:
            return dict(self._finished + Counter(r.status for r in self._active.values()))

    def close(self):
        with self.inputs.lock:
            self._closed = True
            for receipt in tuple(self._active):
                self.finish(receipt, 'cancelled')
