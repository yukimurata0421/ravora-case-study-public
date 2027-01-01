"""会話履歴の参照、再生確定、取り消しと記憶の保存。"""

import datetime as dt
import json
import logging
import sqlite3
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar

from ravora import session_window, spoken_taste
from ravora.adapters.errors import ProviderError
from ravora.conversation_context import ConversationContext, sensitive
from ravora.developer_identity import DEVELOPER_PLATFORMS, viewer_key
from ravora.memory import MemoryRepository
from ravora.memory_extraction import acknowledgment, banter_preference
from ravora.persona import asked_listener_in_japanese
from ravora.ray_character import CharacterOpening
from ravora.ray_memory import character_source_allowed, played_hooks
from ravora.relationships import VIEWER_PLATFORMS, Relationships
from ravora.semantic_memory import SemanticMemory
from ravora.storage.usage import UsageLedger
from ravora.viewer_recognition import name_command


class _VoiceConnection:
    """Only synchronous DB operations on this turn's event-loop thread share a handle."""

    def __init__(self, store, db):
        self.store = store
        self.db = db
        self.thread = threading.get_ident()
        self.busy = False

    @contextmanager
    def transaction(self):
        # Re-check on entry: a child task may outlive the turn or nest a read.
        if self.busy or self.db is None or self.thread != threading.get_ident():
            with super(MemoryStore, self.store).connect() as other:
                yield other
            return
        self.busy = True
        try:
            with self.db as db:  # SQLite commits or rolls back each original block.
                yield db
        finally:
            self.busy = False


_voice_connection = ContextVar('voice_connection', default=None)


class MemoryStore(UsageLedger, Relationships, ConversationContext, SemanticMemory, MemoryRepository):
    """入力元、確定した発話、記憶、外部要求を同じ台帳で扱う。"""

    @contextmanager
    def voice_input_connection(self):
        """Keep WAL and schema open during recognition. Never hold a transaction across awaits."""
        if getattr(self, '_route', None) is not None:
            yield
            return
        with super().connect() as db:
            scope = _VoiceConnection(self, db)
            token = _voice_connection.set(scope)
            try:
                yield
            finally:
                scope.db = None
                _voice_connection.reset(token)

    def connect(self):
        scope = _voice_connection.get()
        if scope is not None and scope.store is self:
            return scope.transaction()
        return super().connect()

    scheduled_budget = False

    window = None

    def remove_source(self, db, receipt, now):
        super().remove_source(db, receipt, now)
        if self.window:
            self.window.invalidate()

    def delete_memory(self, key, *, reason='user_request'):
        super().delete_memory(key, reason=reason)
        if self.window:
            self.window.invalidate()

    def start(
        self, turn_id, viewer, comment, *, developer_id=None, window_binding=None, usage_session=None
    ):
        """Start a turn and identify the configured developer from its bound input."""
        now = time.time()
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            private = getattr(self, 'private_inputs', None)
            if private is not None:
                source = private.consume(db, turn_id, viewer, comment, now)
            else:
                source = db.execute(
                    """SELECT s.id,s.is_deleted,s.raw_purged_at,i.session,s.stream_id,s.received_at,s.viewer_key
                    FROM source_events s JOIN comment_inbox i ON i.receipt=s.id WHERE i.turn_id=?""",
                    (turn_id,),
                ).fetchone()
            status = (
                'source_removed'
                if source and source[1]
                else 'source_expired'
                if source and source[2] is not None
                else 'running'
            )
            db.execute(
                """INSERT INTO conversation_turns(id,turn_id,source_event_id,viewer,comment,status,started,state,created_at,usage_session)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (
                    turn_id,
                    turn_id,
                    source[0] if source else None,
                    viewer,
                    comment if status == 'running' else '',
                    status,
                    dt.datetime.now(dt.timezone.utc).isoformat(),
                    'SELECTING' if status == 'running' else 'CANCELLED',
                    now,
                    source[3] if source else usage_session,
                ),
            )
            if viewer == 'voice-draft' and status == 'running' and not source:
                ledger = getattr(getattr(self, 'spend_guard', None), 'draft', None)
                if ledger is not None:
                    ledger.note(db, turn_id)
            scope, _, owner = viewer.partition(':')
            platform = owner.partition(':')[0]
            developer_speaker = False
            if window_binding is not None and source and source[6] == owner and platform == 'twitch':
                version = db.execute('SELECT version FROM session_evidence_revision WHERE id=1').fetchone()[
                    0
                ]
                window_binding.update(key=(viewer, source[4]), received=source[5], revision=version)
            if (
                source
                and developer_id
                and scope in ('cloud', 'offline')
                and platform in DEVELOPER_PLATFORMS
                and owner == viewer_key(platform, developer_id)
            ):
                developer_speaker = (
                    db.execute(
                        """SELECT 1 FROM developer_memory_sources d
                    JOIN source_events s ON s.id=d.event_id
                    WHERE d.event_id=? AND d.owner_key=? AND s.viewer_key=d.owner_key AND s.viewer_id=? AND s.expires_at>?""",
                        (source[0], owner, developer_id, now),
                    ).fetchone()
                    is not None
                )
        if status != 'running':
            raise ProviderError('COMMENT_NO_LONGER_AVAILABLE')
        return developer_speaker

    def history(
        self,
        viewer,
        count=4,
        *,
        turn_id=None,
        take=None,
        verbatim=False,
        address_replies=None,
        developer_session=None,
    ):
        if not count:
            return []
        owner = viewer.partition(':')[2]
        where = "t.viewer=? AND t.played=1 AND t.status='completed' AND coalesce(json_extract(t.metrics,'$.cohost_bit'),0)=0"
        args = [viewer]
        if getattr(self, 'console_owner', None) is not None:
            from ravora.developer_identity import PRIVATE_TURN

            if viewer != 'cloud:' + self.console_owner:
                return []
            where += PRIVATE_TURN
        if owner.partition(':')[0] in DEVELOPER_PLATFORMS:
            where += """ AND EXISTS(SELECT 1 FROM developer_memory_sources d JOIN source_events s ON s.id=d.event_id
                WHERE d.event_id=t.source_event_id AND d.owner_key=? AND s.viewer_key=d.owner_key
                  AND s.is_deleted=0 AND s.raw_purged_at IS NULL AND s.expires_at>?)"""
            args.extend((owner, time.time()))
        scope, scope_args = '', []
        if developer_session is not None:
            if turn_id is not None or owner.partition(':')[0] != 'developer' or not developer_session:
                raise ValueError('INVALID_DEVELOPER_HISTORY_SCOPE')
            scope += """ AND t.source_event_id IN (SELECT prior.id FROM source_events prior
                WHERE prior.stream_id=? AND prior.viewer_key=?)"""
            scope_args.extend((developer_session, owner))
        if turn_id is not None:
            # Bind to the persisted source, including the owner and stream. A reconnect starts
            # a new conversation; explicitly relevant older reports go through retrieval.
            scope += """ AND t.source_event_id IN (SELECT prior.id FROM source_events prior JOIN source_events current
                ON current.stream_id=prior.stream_id AND current.viewer_key=prior.viewer_key
                JOIN conversation_turns active ON active.source_event_id=current.id
                WHERE active.turn_id=? AND active.viewer=?
                AND (prior.received_at,prior.rowid)<(current.received_at,current.rowid)
                AND NOT EXISTS(SELECT 1 FROM relationship_events r WHERE r.source_event_id=prior.id
                    AND r.played_at>current.received_at)
                AND prior.is_deleted=0 AND prior.raw_purged_at IS NULL AND prior.expires_at>?)"""
            scope_args.extend((turn_id, viewer, time.time()))
        if take:
            where += """ AND EXISTS(SELECT 1 FROM studio_take_inputs member
                WHERE member.receipt=t.source_event_id AND member.session=? AND member.number=?)"""
            args.extend(take)
        # 開発者は別セッションにも同じ ID で登場する。先に今回の発話元を絞り、
        # 全セッションの過去ターンに対する JSON 展開と権限照合を避ける。
        lookup = 'conversation_turns t'
        if (turn_id is not None or developer_session) and owner.partition(':')[0] in DEVELOPER_PLATFORMS:
            lookup += ' INDEXED BY conversation_source'
        with self.connect() as db:
            prefix = ''
            if (
                getattr(self, 'console_owner', None)
                and scope
                and getattr(type(db), 'owner_history_scope', False) is True
            ):
                # 先に同じ対話の候補を確定し、過去全セッションの応答メトリクスの
                # JSON展開を避ける。権限・削除・再生の判定と並びは元のまま。
                prefix = (
                    'WITH local_turns AS MATERIALIZED (SELECT t.* FROM conversation_turns t '
                    'WHERE true' + scope + ') '
                )
                lookup = 'local_turns t'
                args = scope_args + args
            else:
                where += scope
                args.extend(scope_args)
            rows = db.execute(
                prefix
                + 'SELECT t.comment,t.reply FROM '
                + lookup
                + ' WHERE '
                + where
                + ' ORDER BY t.rowid DESC LIMIT ?',
                (*args, count * 4 if turn_id or developer_session else count),
            ).fetchall()
        if getattr(self, 'console_owner', None) is not None:
            from ravora.developer_reference import safe

            rows = [(q, a) for q, a in rows if safe(q) and safe(a)]
        if turn_id is not None or developer_session:
            viewer_chat = owner.partition(':')[0] in VIEWER_PLATFORMS
            eligible = []
            eligible_seen = 0
            for index, (question, answer) in enumerate(rows):
                if sensitive(question) or (viewer_chat and name_command(question)[0]):
                    continue
                eligible_seen += 1
                # The first eligible pair always counts, even for a backchannel.
                keep = verbatim or not eligible or not acknowledgment(question)
                check_address = address_replies is not None and index < 2 * 4 and eligible_seen <= 2
                if keep or check_address:
                    reply = '' if sensitive(answer) else answer
                    if check_address and reply:
                        address_replies.append(('model', reply))
                    if keep and len(eligible) < count:
                        eligible.append((question, reply))
                if len(eligible) == count and (
                    address_replies is None or eligible_seen >= 2 or index >= 2 * 4 - 1
                ):
                    break
            rows = eligible
            if not verbatim:
                # Preserve who said what while avoiding repeated assistant lines as style examples.
                seen = set()
                unique = []
                for question, reply in rows[:count]:
                    key = ' '.join(reply.casefold().split())
                    unique.append((question, '' if key in seen else reply))
                    seen.add(key)
                rows = unique
        return [
            (role, text)
            for comment, reply in reversed(rows[:count])
            for role, text in [('user', comment), ('model', reply)]
            if text
        ]

    def followup_exchange(self, turn, owner, scope, *, opening=None):
        """Only replayable Ray speech from the exact acknowledged, still-available source."""
        try:
            with self.connect() as db:
                row = db.execute(
                    """SELECT t.comment,t.reply FROM conversation_turns t
                    JOIN source_events s ON s.id=t.source_event_id
                    WHERE t.turn_id=? AND t.viewer=? AND t.played=1 AND t.status='completed'
                    AND coalesce(json_extract(t.metrics,'$.cohost_bit'),0)=0
                    AND s.viewer_key=? AND s.is_deleted=0 AND s.raw_purged_at IS NULL AND s.expires_at>?
                    AND ((? IS NULL AND s.platform!='ray-initiative') OR
                         (s.platform='ray-initiative' AND s.text=? AND t.comment=s.text))""",
                    (turn, scope + ':' + owner, owner, time.time(), opening, opening),
                ).fetchone()
        except sqlite3.Error:
            return None
        if row and all(text and len(text) <= 1000 and character_source_allowed(text) for text in row):
            return row
        return None

    def followup_history(self, thread, scope):
        if isinstance(thread, CharacterOpening):
            history = []
            for ref in thread.previous[-2:]:
                source = self.followup_exchange(
                    ref.turn, ref.owner, scope, opening=CharacterOpening(ref.topic).message
                )
                if source:
                    history.extend(
                        [
                            (
                                'user',
                                'Earlier on-air opening by Ray. Use a different premise and first phrase this time.',
                            ),
                            ('model', source[1][:160]),
                        ]
                    )
            return history
        source = self.followup_exchange(thread.turn, thread.owner, scope)
        if not source:
            raise ProviderError('FOLLOWUP_SOURCE_UNAVAILABLE')
        return [('user', 'Earlier public remark by Ray follows.'), ('model', source[1])]

    def can_initiate(self, thread, scope):
        return isinstance(thread, CharacterOpening) or bool(
            thread and self.followup_exchange(thread.turn, thread.owner, scope)
        )

    def opening_history(self, character, epoch, scope):
        ref = character.opening_reference(epoch) if character else None
        if ref is None:
            return []
        source = self.followup_exchange(
            ref.turn, ref.owner, scope, opening=CharacterOpening(ref.topic).message
        )
        return [('user', 'Ray opened this conversation.'), ('model', source[1])] if source else []

    def finish(self, turn_id, reply, status, metrics):
        with self.connect() as db:
            db.execute(
                """UPDATE conversation_turns SET
            reply=CASE WHEN status IN ('source_removed','source_expired','cancelled') THEN '' ELSE ? END,
            state=CASE WHEN status IN ('source_removed','source_expired','cancelled') THEN 'CANCELLED' WHEN ?='completed' THEN 'GENERATED' ELSE upper(?) END,
            closed_at=CASE WHEN ?='completed' THEN closed_at ELSE COALESCE(closed_at,?) END,
            status=CASE WHEN status IN ('source_removed','source_expired','cancelled') THEN status ELSE ? END,
            metrics=? WHERE id=?""",
                (reply, status, status, status, time.time(), status, json.dumps(metrics), turn_id),
            )

    def played(self, turn_id, **kwargs):
        capture = []
        result = self._played(turn_id, capture=capture, **kwargs)
        if result and capture:
            self.window.remember(*capture[0])
        return result

    def _played(
        self,
        turn_id,
        *,
        capture,
        scope='offline',
        memory_enabled=True,
        memory_ttl_days=30,
        memory_capacity=16,
        memory_policy=None,
        memory_model=None,
        memory_min_confidence=0.7,
        relationship_enabled=True,
        developer_id=None,
        program_latency=None,
        unspoken_hooks=None,
        remember_tastes=False,
        completed_chunks=None,
        skipped_chunks=(),
        voice_cut=None,
    ):
        now = time.time()
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if voice_cut is not None:
                heard, key, path = voice_cut
                if (
                    scope != 'cloud'
                    or completed_chunks is not None
                    or not memory_enabled
                    or not heard.record(db, turn_id, key, developer_id, path, now)
                ):
                    return False
            if completed_chunks is not None:
                # This transaction closes the turn, acknowledges only fully aired
                # clips, and commits that exact text to SQLite and the session window.
                if not db.execute(
                    "SELECT 1 FROM conversation_turns WHERE turn_id=? AND status='completed' AND played=0",
                    (turn_id,),
                ).fetchone():
                    return False
                for index, reason in dict(skipped_chunks).items():
                    db.execute(
                        "UPDATE utterances SET status='cancelled' WHERE turn_id=? AND chunk_index=? AND playback_ack_at IS NULL",
                        (turn_id, index),
                    )
                rows = db.execute(
                    "SELECT chunk_index,text FROM utterances WHERE turn_id=? AND status='claimed' ORDER BY chunk_index",
                    (turn_id,),
                ).fetchall()
                if {r[0] for r in rows} != completed_chunks:
                    raise ValueError('INCOMPLETE_EXTENSION_PLAYBACK')
                db.execute(
                    "UPDATE utterances SET status='playback_acknowledged',playback_ack_at=? WHERE turn_id=? AND status='claimed'",
                    (now, turn_id),
                )
                heard = db.execute(
                    'SELECT text FROM utterances WHERE turn_id=? AND playback_ack_at IS NOT NULL ORDER BY chunk_index',
                    (turn_id,),
                ).fetchall()
                db.execute(
                    "UPDATE conversation_turns SET reply=?,metrics=json_set(metrics,'$.extension.skipped',json(?)) WHERE turn_id=?",
                    (' '.join(r[0] for r in heard), json.dumps(dict(skipped_chunks)), turn_id),
                )
            row = db.execute(
                "UPDATE conversation_turns SET played=1,state='COMPLETED',closed_at=COALESCE(closed_at,?) WHERE id=? AND status='completed' AND played=0 RETURNING source_event_id,viewer,comment,reply,json_extract(metrics,'$.cohost_bit')",
                (now, turn_id),
            ).fetchone()
            if row:
                if (
                    row[0]
                    and asked_listener_in_japanese(row[3])
                    and db.execute('PRAGMA user_version').fetchone()[0] >= 24
                ):
                    db.execute(
                        """UPDATE chat_candidates SET asked=1 WHERE receipt=?
                        AND reply_kind='individual' AND lane!='continuation'""",
                        (row[0],),
                    )
                if row[4]:
                    # Preserve the playout transcript, never turn a comic premise into a fact or hook.
                    memory_enabled = relationship_enabled = False
                    unspoken_hooks = () if unspoken_hooks is not None else None
                if row[1].partition(':')[2].startswith('audience:'):
                    memory_enabled = relationship_enabled = False
                    unspoken_hooks = None
                if (
                    row[1].partition(':')[2].partition(':')[0] in VIEWER_PLATFORMS
                    and name_command(row[2])[0]
                ):
                    memory_enabled = False
                if program_latency is not None:
                    db.execute(
                        "UPDATE conversation_turns SET metrics=json_set(metrics,'$.live_program',json(?)) WHERE turn_id=?",
                        (json.dumps(program_latency), turn_id),
                    )
                if unspoken_hooks is not None:
                    db.execute('SAVEPOINT played_dialogue_hooks')
                    try:
                        played_hooks(
                            db,
                            turn_id,
                            row[0],
                            scope,
                            row[1].partition(':')[2],
                            row[2],
                            row[3],
                            unspoken_hooks,
                            now,
                        )
                    except sqlite3.Error:
                        db.execute('ROLLBACK TO played_dialogue_hooks')
                        logging.getLogger(__name__).warning('dialogue_hook_save_unavailable')
                    finally:
                        db.execute('RELEASE played_dialogue_hooks')
                source = db.execute(
                    'SELECT platform,stream_id,viewer_key FROM source_events WHERE id=?', (row[0],)
                ).fetchone()
                if self.window and source and source[0] == 'twitch' and row[1] == scope + ':' + source[2]:
                    ver, generated = db.execute(
                        """SELECT version,json_extract(t.metrics,'$.session_window.revision')
                            FROM session_evidence_revision, conversation_turns t WHERE t.turn_id=?""",
                        (turn_id,),
                    ).fetchone()
                    if generated is None or generated == ver:
                        capture.append(
                            (
                                (row[1], source[1]),
                                session_window.Exchange(row[0], turn_id, now, row[2], row[3], ver),
                            )
                        )
                if source and source[0] == 'ray-initiative':
                    memory_enabled = False
                    relationship_enabled = False
                if relationship_enabled:
                    self.record_relationship_played(db, turn_id, scope, now)
                db.execute(
                    "UPDATE utterances SET status='playback_acknowledged',playback_ack_at=COALESCE(playback_ack_at,?) WHERE turn_id=? AND status='claimed'",
                    (now, turn_id),
                )
                # 本人専用の会話は、必要な時に再生確認済みの音声片から口調を集計する。
                # 配信と旧版で使う特徴表には本人用ロールの書き込み権限がない。
                if (
                    memory_enabled
                    and source
                    and source[0] in ('developer', 'developer-local')
                    and getattr(self, 'console_allowance', None) is None
                ):
                    from ravora import ray_spoken_history

                    ray_spoken_history.record(db, ray_spoken_history.developer, turn_id)
                if (
                    remember_tastes
                    and memory_enabled
                    and source
                    and row[1] == scope + ':' + source[2]
                    and source[0] in ('twitch', 'youtube')
                ):
                    spoken_taste.remember(
                        db, turn_id, row[0], scope, source[2], row[2], now, memory_ttl_days
                    )
                if (
                    memory_enabled
                    and developer_id
                    and banter_preference(row[2])
                    and row[1].partition(':')[0] == scope
                    and self.save_banter_feedback(
                        db, row[0], row[1].partition(':')[2], scope, developer_id, memory_ttl_days, now
                    )
                ):
                    return True
                if memory_enabled:
                    options = {'policy': memory_policy} if memory_policy else {}
                    self.enqueue_memory_job(
                        db,
                        turn_id,
                        scope=scope,
                        ttl_seconds=memory_ttl_days * 86400,
                        capacity=memory_capacity,
                        model=memory_model,
                        min_confidence=memory_min_confidence,
                        **options,
                    )
            return bool(
                db.execute(
                    "SELECT 1 FROM conversation_turns WHERE id=? AND status='completed' AND played=1",
                    (turn_id,),
                ).fetchone()
            )

    def cancel_turn(self, turn_id):
        with self.connect() as db:
            db.execute(
                "UPDATE conversation_turns SET status='cancelled',state='CANCELLED',closed_at=COALESCE(closed_at,?) WHERE turn_id=? AND played=0 AND status IN ('running','completed')",
                (time.time(), turn_id),
            )
            db.execute(
                "UPDATE utterances SET status='cancelled' WHERE turn_id=? AND playback_ack_at IS NULL AND status NOT IN ('source_removed','source_expired')",
                (turn_id,),
            )
