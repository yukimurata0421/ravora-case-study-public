"""Sentence-at-a-time speech controller, bounded queues, and local SQLite memory."""
from contextlib import contextmanager
from contextvars import ContextVar
from copy import copy
from dataclasses import replace
from functools import partial
from ravora import conversation_grounding, studio_take, viewer_subject, ray_self_disclosure, session_window, spoken_taste, twitch_viewer_role, viewer_dialogue
import datetime as dt
import json
import logging
from pathlib import Path
import queue
import random
import re
import threading
import time
import uuid
import sqlite3

from ravora import gemini_budget
from ravora.reply_generation import ReplyGeneration, SentenceBuffer, host_greeting_reply as host_greeting_reply
from ravora.turn_audio import synthesize
from ravora.turn_providers import TurnProviders
from ravora.twitch_language_hint import reply_language as clear_reply_language
from .spoken_language import explicit_content_pace, supports_pace
# The scheduled playout check probes these bindings on the conversation module.
from .spoken_language import RecordedReply as RecordedReply, japanese_reply_parts as japanese_reply_parts
from ravora.providers import ProviderError, JevReaction, adapters
from .providers import GeminiText, GeminiStreamConnection
from ravora.database import Connection as closing_connection
from ravora.developer_identity import DEVELOPER_PLATFORMS, viewer_key
from ravora.memory import MemoryRepository
from ravora.memory_worker import MemoryWorker
from ravora.conversation_context import ConversationContext, sensitive
from ravora.memory_extraction import acknowledgment, banter_preference
from ravora.relationships import viewer_details_supplied
from ravora.persona import JAPANESE_QUESTION_WINDOW, asked_listener_in_japanese, japanese_question_direction
from ravora.relationships import Relationships,relationship_text,VIEWER_PLATFORMS
from ravora.viewer_recognition import name_command
from ravora.semantic_memory import SemanticMemory, speech_background
from ravora import twitch_recall, viewer_recall as viewer_recall_search
from ravora.ray_character import CharacterError, CharacterOpening, CharacterRuntime
from ravora.dialogue_router import DialogueRoute
from ravora.ray_memory import character_source_allowed, claim_hook, played_hooks


JA_PREWRITE_MICROUSD = 200_000
JA_FOLLOWUP_MICROUSD = 68_400
# Pre-slot Japanese news bank, per slot. A finished call is settled to its measured cost
# (settle_reply), so these are actual spend plus the reservation of any call in flight.
JA_NEWS_PREP_MICROUSD = gemini_budget.NEWS_SLOT
# Short stories stop here so the deep dives, written after them, always keep the rest.
JA_NEWS_PREP_SHORT_MICROUSD = 150_000
JA_NEWS_PREP_SHORT_PURPOSES = ('ja_news_write','ja_news_review')
JA_FOLLOWUP_PURPOSES = ('ja_followup_question','ja_followup_write','ja_followup_review')


def check_news_reservation(db, slot, purpose, reservation):
    """同じ枠の短報・深掘り費は生成元の切り替えでも引き継ぐ。"""
    if not db.in_transaction or type(reservation) is not int or reservation <= 0:
        raise ProviderError('INVALID_REPLY_BUDGET_RESERVATION')
    total, short, invalid = db.execute("""WITH prep AS (
        SELECT json_extract(summary,'$.reply_reserved_microusd') AS amount,
               json_extract(summary,'$.purpose') AS kind
        FROM provider_calls WHERE attempted=1 AND json_extract(summary,'$.ja_news_prep_slot')=?)
        SELECT COALESCE(SUM(amount),0), COALESCE(SUM(amount) FILTER (WHERE kind IN (?,?)),0),
               COUNT(*) FILTER (WHERE typeof(amount)!='integer' OR amount<=0) FROM prep""",
        (slot, *JA_NEWS_PREP_SHORT_PURPOSES)).fetchone()
    if invalid or total + reservation > JA_NEWS_PREP_MICROUSD:
        raise ProviderError('JA_NEWS_PREP_SLOT_LIMIT')
    if purpose in JA_NEWS_PREP_SHORT_PURPOSES and short + reservation > JA_NEWS_PREP_SHORT_MICROUSD:
        raise ProviderError('JA_NEWS_PREP_SHORT_LIMIT')


def reply_reservation(input_bytes, output_tokens, attempts=1):
    return attempts * ((3*(input_bytes+256)+9)//10 + (5*output_tokens+1)//2)


def reply_cost(usage):
    """Measured Flash-Lite cost in microdollars, same prices as the reservation; None if unmeasured."""
    tokens = [usage.get(name) for name in ('input_tokens', 'output_tokens')]
    thought = usage.get('thought_tokens') or 0
    if any(type(t) is not int or t < 0 for t in tokens) or type(thought) is not int or thought < 0:
        return None
    return (3*tokens[0]+9)//10 + (5*(tokens[1]+thought)+1)//2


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


class MemoryStore(Relationships,ConversationContext,SemanticMemory,MemoryRepository):
    @contextmanager
    def voice_input_connection(self):
        """Keep WAL and schema open during recognition. Never hold a transaction across awaits."""
        if getattr(self,'_route',None) is not None:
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
        super().remove_source(db,receipt,now)
        if self.window:
            self.window.invalidate()

    def delete_memory(self, key, *, reason='user_request'):
        super().delete_memory(key, reason=reason)
        if self.window:
            self.window.invalidate()

    def start(self,turn_id,viewer,comment,*,developer_id=None,window_binding=None,usage_session=None):
        """Start a turn and identify the configured developer from its bound input."""
        now=time.time()
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            private = getattr(self,'private_inputs',None)
            if private is not None:
                source=private.consume(db,turn_id,viewer,comment,now)
            else:
                source=db.execute('''SELECT s.id,s.is_deleted,s.raw_purged_at,i.session,s.stream_id,s.received_at,s.viewer_key
                    FROM source_events s JOIN comment_inbox i ON i.receipt=s.id WHERE i.turn_id=?''',(turn_id,)).fetchone()
            status='source_removed' if source and source[1] else 'source_expired' if source and source[2] is not None else 'running'
            db.execute('''INSERT INTO conversation_turns(id,turn_id,source_event_id,viewer,comment,status,started,state,created_at,usage_session)
                VALUES(?,?,?,?,?,?,?,?,?,?)''',(turn_id,turn_id,source[0] if source else None,viewer,
                comment if status=='running' else '',status,dt.datetime.now(dt.timezone.utc).isoformat(),
                'SELECTING' if status=='running' else 'CANCELLED',now,source[3] if source else usage_session))
            scope,_,owner=viewer.partition(':')
            platform=owner.partition(':')[0]
            developer_speaker=False
            if window_binding is not None and source and source[6]==owner and platform=='twitch':
                version = db.execute('SELECT version FROM session_evidence_revision WHERE id=1').fetchone()[0]
                window_binding.update(key=(viewer,source[4]), received=source[5],revision=version)
            if (source and developer_id and scope in ('cloud','offline') and platform in DEVELOPER_PLATFORMS
                    and owner==viewer_key(platform,developer_id)):
                developer_speaker=db.execute('''SELECT 1 FROM developer_memory_sources d
                    JOIN source_events s ON s.id=d.event_id
                    WHERE d.event_id=? AND d.owner_key=? AND s.viewer_key=d.owner_key AND s.viewer_id=? AND s.expires_at>?''',
                    (source[0],owner,developer_id,now)).fetchone() is not None
        if status!='running':raise ProviderError('COMMENT_NO_LONGER_AVAILABLE')
        return developer_speaker

    def history(self,viewer,count=4,*,turn_id=None,take=None,verbatim=False,address_replies=None,developer_session=None):
        if not count:return []
        owner=viewer.partition(':')[2]
        where="t.viewer=? AND t.played=1 AND t.status='completed' AND coalesce(json_extract(t.metrics,'$.cohost_bit'),0)=0"
        args=[viewer]
        if getattr(self,'console_owner',None) is not None:
            from ravora.developer_identity import PRIVATE_TURN
            if viewer != 'cloud:'+self.console_owner:
                return []
            where += PRIVATE_TURN
        if owner.partition(':')[0] in DEVELOPER_PLATFORMS:
            where+=''' AND EXISTS(SELECT 1 FROM developer_memory_sources d JOIN source_events s ON s.id=d.event_id
                WHERE d.event_id=t.source_event_id AND d.owner_key=? AND s.viewer_key=d.owner_key
                  AND s.is_deleted=0 AND s.raw_purged_at IS NULL AND s.expires_at>?)'''
            args.extend((owner,time.time()))
        if developer_session is not None:
            if turn_id is not None or owner.partition(':')[0] != 'developer' or not developer_session:
                raise ValueError('INVALID_DEVELOPER_HISTORY_SCOPE')
            where+=''' AND t.source_event_id IN (SELECT prior.id FROM source_events prior
                WHERE prior.stream_id=? AND prior.viewer_key=?)'''
            args.extend((developer_session,owner))
        if turn_id is not None:
            # Bind to the persisted source, including the owner and stream. A reconnect starts
            # a new conversation; explicitly relevant older reports go through retrieval.
            where+=''' AND t.source_event_id IN (SELECT prior.id FROM source_events prior JOIN source_events current
                ON current.stream_id=prior.stream_id AND current.viewer_key=prior.viewer_key
                JOIN conversation_turns active ON active.source_event_id=current.id
                WHERE active.turn_id=? AND active.viewer=?
                AND (prior.received_at,prior.rowid)<(current.received_at,current.rowid)
                AND NOT EXISTS(SELECT 1 FROM relationship_events r WHERE r.source_event_id=prior.id
                    AND r.played_at>current.received_at)
                AND prior.is_deleted=0 AND prior.raw_purged_at IS NULL AND prior.expires_at>?)'''
            args.extend((turn_id,viewer,time.time()))
        if take:
            where += ''' AND EXISTS(SELECT 1 FROM studio_take_inputs member
                WHERE member.receipt=t.source_event_id AND member.session=? AND member.number=?)'''
            args.extend(take)
        # 開発者は別セッションにも同じ ID で登場する。先に今回の発話元を絞り、
        # 全セッションの過去ターンに対する JSON 展開と権限照合を避ける。
        lookup = 'conversation_turns t'
        if (turn_id is not None or developer_session) and owner.partition(':')[0] in DEVELOPER_PLATFORMS:
            lookup += ' INDEXED BY conversation_source'
        with self.connect() as db:
            rows=db.execute('SELECT t.comment,t.reply FROM '+lookup+' WHERE '+where+
                            ' ORDER BY t.rowid DESC LIMIT ?',(*args,count*4 if turn_id or developer_session else count)).fetchall()
        if getattr(self,'console_owner',None) is not None:
            from ravora.developer_reference import safe
            rows = [(q,a) for q,a in rows if safe(q) and safe(a)]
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
                check_address = address_replies is not None and index < 2*4 and eligible_seen <= 2
                if keep or check_address:
                    reply = '' if sensitive(answer) else answer
                    if check_address and reply:
                        address_replies.append(('model', reply))
                    if keep and len(eligible) < count:
                        eligible.append((question, reply))
                if len(eligible) == count and (address_replies is None or eligible_seen >= 2 or index >= 2*4-1):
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
        return [(role,text) for comment,reply in reversed(rows[:count])
                for role,text in [('user',comment),('model',reply)] if text]

    def followup_exchange(self,turn,owner,scope,*,opening=None):
        """Only replayable Ray speech from the exact acknowledged, still-available source."""
        try:
            with self.connect() as db:
                row = db.execute("""SELECT t.comment,t.reply FROM conversation_turns t
                    JOIN source_events s ON s.id=t.source_event_id
                    WHERE t.turn_id=? AND t.viewer=? AND t.played=1 AND t.status='completed'
                    AND coalesce(json_extract(t.metrics,'$.cohost_bit'),0)=0
                    AND s.viewer_key=? AND s.is_deleted=0 AND s.raw_purged_at IS NULL AND s.expires_at>?
                    AND ((? IS NULL AND s.platform!='ray-initiative') OR
                         (s.platform='ray-initiative' AND s.text=? AND t.comment=s.text))""",
                    (turn,scope+':'+owner,owner,time.time(),opening,opening)).fetchone()
        except sqlite3.Error:
            return None
        if row and all(text and len(text)<=1000 and character_source_allowed(text) for text in row):
            return row
        return None

    def followup_history(self,thread,scope):
        if isinstance(thread,CharacterOpening):
            history = []
            for ref in thread.previous[-2:]:
                source = self.followup_exchange(ref.turn,ref.owner,scope,opening=CharacterOpening(ref.topic).message)
                if source:
                    history.extend([('user','Earlier on-air opening by Ray. Use a different premise and first phrase this time.'),
                                    ('model',source[1][:160])])
            return history
        source = self.followup_exchange(thread.turn,thread.owner,scope)
        if not source:
            raise ProviderError('FOLLOWUP_SOURCE_UNAVAILABLE')
        return [('user','Earlier public remark by Ray follows.'),('model',source[1])]

    def can_initiate(self,thread,scope):
        return isinstance(thread,CharacterOpening) or bool(thread and self.followup_exchange(thread.turn,thread.owner,scope))

    def opening_history(self,character,epoch,scope):
        ref = character.opening_reference(epoch) if character else None
        if ref is None:
            return []
        source = self.followup_exchange(ref.turn,ref.owner,scope,opening=CharacterOpening(ref.topic).message)
        return [('user','Ray opened this conversation.'),('model',source[1])] if source else []

    def finish(self,turn_id,reply,status,metrics):
        with self.connect() as db:db.execute("""UPDATE conversation_turns SET
            reply=CASE WHEN status IN ('source_removed','source_expired','cancelled') THEN '' ELSE ? END,
            state=CASE WHEN status IN ('source_removed','source_expired','cancelled') THEN 'CANCELLED' WHEN ?='completed' THEN 'GENERATED' ELSE upper(?) END,
            closed_at=CASE WHEN ?='completed' THEN closed_at ELSE COALESCE(closed_at,?) END,
            status=CASE WHEN status IN ('source_removed','source_expired','cancelled') THEN status ELSE ? END,
            metrics=? WHERE id=?""",(reply,status,status,status,time.time(),status,json.dumps(metrics),turn_id))

    def played(self, turn_id, **kwargs):
        capture = []
        result = self._played(turn_id, capture=capture, **kwargs)
        if result and capture:
            self.window.remember(*capture[0])
        return result

    def _played(self,turn_id,*,capture,scope='offline',memory_enabled=True,memory_ttl_days=30,memory_capacity=16,
               memory_policy=None,memory_model=None,memory_min_confidence=.7,relationship_enabled=True,developer_id=None,program_latency=None,
               unspoken_hooks=None, remember_tastes=False, completed_chunks=None, skipped_chunks=()):
        now=time.time()
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if completed_chunks is not None:
                # This transaction closes the turn, acknowledges only fully aired
                # clips, and commits that exact text to SQLite and the session window.
                if not db.execute("SELECT 1 FROM conversation_turns WHERE turn_id=? AND status='completed' AND played=0",(turn_id,)).fetchone():
                    return False
                for index, reason in dict(skipped_chunks).items():
                    db.execute("UPDATE utterances SET status='cancelled' WHERE turn_id=? AND chunk_index=? AND playback_ack_at IS NULL",
                               (turn_id,index))
                rows=db.execute("SELECT chunk_index,text FROM utterances WHERE turn_id=? AND status='claimed' ORDER BY chunk_index",(turn_id,)).fetchall()
                if {r[0] for r in rows} != completed_chunks:
                    raise ValueError('INCOMPLETE_EXTENSION_PLAYBACK')
                db.execute("UPDATE utterances SET status='playback_acknowledged',playback_ack_at=? WHERE turn_id=? AND status='claimed'",(now,turn_id))
                heard=db.execute("SELECT text FROM utterances WHERE turn_id=? AND playback_ack_at IS NOT NULL ORDER BY chunk_index",(turn_id,)).fetchall()
                db.execute("UPDATE conversation_turns SET reply=?,metrics=json_set(metrics,'$.extension.skipped',json(?)) WHERE turn_id=?",
                           (' '.join(r[0] for r in heard),json.dumps(dict(skipped_chunks)),turn_id))
            row=db.execute("UPDATE conversation_turns SET played=1,state='COMPLETED',closed_at=COALESCE(closed_at,?) WHERE id=? AND status='completed' AND played=0 RETURNING source_event_id,viewer,comment,reply,json_extract(metrics,'$.cohost_bit')",(now,turn_id)).fetchone()
            if row:
                if row[0] and asked_listener_in_japanese(row[3]) and db.execute('PRAGMA user_version').fetchone()[0]>=24:
                    db.execute("""UPDATE chat_candidates SET asked=1 WHERE receipt=?
                        AND reply_kind='individual' AND lane!='continuation'""",(row[0],))
                if row[4]:
                    # Preserve the playout transcript, never turn a comic premise into a fact or hook.
                    memory_enabled = relationship_enabled = False
                    unspoken_hooks = () if unspoken_hooks is not None else None
                if row[1].partition(':')[2].startswith('audience:'):
                    memory_enabled = relationship_enabled = False
                    unspoken_hooks = None
                if row[1].partition(':')[2].partition(':')[0] in VIEWER_PLATFORMS and name_command(row[2])[0]:
                    memory_enabled = False
                if program_latency is not None:
                    db.execute("UPDATE conversation_turns SET metrics=json_set(metrics,'$.live_program',json(?)) WHERE turn_id=?",
                               (json.dumps(program_latency),turn_id))
                if unspoken_hooks is not None:
                    db.execute('SAVEPOINT played_dialogue_hooks')
                    try:
                        played_hooks(db,turn_id,row[0],scope,row[1].partition(':')[2],row[2],row[3],unspoken_hooks,now)
                    except sqlite3.Error:
                        db.execute('ROLLBACK TO played_dialogue_hooks')
                        logging.getLogger(__name__).warning('dialogue_hook_save_unavailable')
                    finally:
                        db.execute('RELEASE played_dialogue_hooks')
                source=db.execute('SELECT platform,stream_id,viewer_key FROM source_events WHERE id=?',(row[0],)).fetchone()
                if self.window and source and source[0]=='twitch' and row[1]==scope+':'+source[2]:
                    ver,generated = db.execute("""SELECT version,json_extract(t.metrics,'$.session_window.revision')
                            FROM session_evidence_revision, conversation_turns t WHERE t.turn_id=?""",(turn_id,)).fetchone()
                    if generated is None or generated==ver:
                        capture.append(((row[1],source[1]), session_window.Exchange(row[0],turn_id,now,row[2],row[3],ver)))
                if source and source[0]=='ray-initiative':memory_enabled=False;relationship_enabled=False
                if relationship_enabled:self.record_relationship_played(db,turn_id,scope,now)
                db.execute("UPDATE utterances SET status='playback_acknowledged',playback_ack_at=COALESCE(playback_ack_at,?) WHERE turn_id=? AND status='claimed'",(now,turn_id))
                # 本人専用の会話は、必要な時に再生確認済みの音声片から口調を集計する。
                # 配信と旧版で使う特徴表には本人用ロールの書き込み権限がない。
                if (memory_enabled and source and source[0] in ('developer','developer-local')
                        and getattr(self,'console_allowance',None) is None):
                    from ravora import ray_spoken_history
                    ray_spoken_history.record(db, ray_spoken_history.developer, turn_id)
                if (remember_tastes and memory_enabled and source and row[1] == scope+':'+source[2]
                        and source[0] in ('twitch','youtube')):
                    spoken_taste.remember(db,turn_id,row[0],scope,source[2],row[2],now,memory_ttl_days)
                if (memory_enabled and developer_id and banter_preference(row[2])
                        and row[1].partition(':')[0]==scope and self.save_banter_feedback(
                            db,row[0],row[1].partition(':')[2],scope,developer_id,memory_ttl_days,now)):
                    return True
                if memory_enabled:
                    options={'policy':memory_policy} if memory_policy else {}
                    self.enqueue_memory_job(db,turn_id,scope=scope,ttl_seconds=memory_ttl_days*86400,capacity=memory_capacity,
                        model=memory_model,min_confidence=memory_min_confidence,**options)
            return bool(db.execute("SELECT 1 FROM conversation_turns WHERE id=? AND status='completed' AND played=1",(turn_id,)).fetchone())

    def cancel_turn(self,turn_id):
        with self.connect() as db:
            db.execute("UPDATE conversation_turns SET status='cancelled',state='CANCELLED',closed_at=COALESCE(closed_at,?) WHERE turn_id=? AND played=0 AND status IN ('running','completed')",(time.time(),turn_id))
            db.execute("UPDATE utterances SET status='cancelled' WHERE turn_id=? AND playback_ack_at IS NULL AND status NOT IN ('source_removed','source_expired')",(turn_id,))

    def reserve(self,characters,limit):
        month=dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).strftime('%Y-%m');key=uuid.uuid4().hex
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            used=db.execute('SELECT COALESCE(SUM(characters),0) FROM speech_usage WHERE month=?',(month,)).fetchone()[0]
            if used+characters>limit:raise ProviderError('LOCAL_MONTHLY_TTS_LIMIT')
            db.execute('INSERT INTO speech_usage VALUES(?,?,?,?)',(key,month,characters,'reserved_or_unknown'))
        return key

    def usage_complete(self,key):
        with self.connect() as db:db.execute("UPDATE speech_usage SET status='completed' WHERE id=?",(key,))

    @staticmethod
    def claim_input_reaction(db,input_id,stage,call_id,now):
        if stage not in ('partial','final'):raise ValueError('INVALID_REACTION_STAGE')
        row=db.execute('SELECT reaction_limit FROM developer_inputs WHERE id=?',(input_id,)).fetchone()
        if not row:return False
        if row[0]==1 and db.execute('SELECT 1 FROM input_reaction_claims WHERE input_id=?',(input_id,)).fetchone():return False
        if not db.execute('INSERT OR IGNORE INTO reaction_stage_claims VALUES(?,?,?,?)',(input_id,stage,call_id,now)).rowcount:return False
        db.execute('INSERT OR IGNORE INTO input_reaction_claims(input_id,stage,call_id,claimed_at) VALUES(?,?,?,?)',(input_id,stage,call_id,now))
        return True


    def prepare_call(self,turn_id,provider,operation,summary,*,model=None,mode='unknown',reaction_input_id=None):
        key=uuid.uuid4().hex;now=time.time()
        with self.connect() as db:
            if reaction_input_id is not None:
                if provider!='jev':raise ValueError('REACTION_CLAIM_REQUIRES_JEV')
                db.execute('BEGIN IMMEDIATE')
                if not db.execute('''SELECT 1 FROM developer_inputs d JOIN conversation_turns t
                    ON t.source_event_id=d.source_event_id WHERE d.id=? AND t.turn_id=?
                    AND d.input_state='accepted' AND t.status='running' ''',(reaction_input_id,turn_id)).fetchone():return None
                if not self.claim_input_reaction(db,reaction_input_id,'final',key,now):return None
            db.execute('INSERT INTO provider_calls VALUES(?,?,?,?,?,?,?,?,?,?)',(key,turn_id,provider,operation,'prepared',0,now,now,json.dumps(summary),None))
            db.execute('''INSERT INTO api_usage(id,turn_id,provider,model,mode,characters,status,created_at)
                VALUES(?,?,?,?,?,?,'prepared',?)''',(key,turn_id,provider,model,mode,summary.get('characters'),now))
        return key

    def call_state(self,key,state,*,attempted=False,code=None):
        with self.connect() as db:
            self._call_state(db,key,state,attempted=attempted,code=code)
            if self.scheduled_budget and state == 'accepted':
                gemini_budget.settle(db, key)

    @staticmethod
    def _call_state(db,key,state,*,attempted=False,code=None):
        now=time.time()
        db.execute('UPDATE provider_calls SET state=?,attempted=MAX(attempted,?),updated=?,code=? WHERE id=?',(state,int(attempted),now,code,key))
        db.execute('''UPDATE api_usage SET status=?,attempted=MAX(attempted,?),
            latency_ms=CASE WHEN ? IN ('accepted','failed','outcome_unknown','discarded_after_cancel')
                THEN MAX(0,(?-created_at)*1000) ELSE latency_ms END WHERE id=?''',(state,int(attempted),state,now,key))

    def dispatch_scheduled_reaction(self,key):
        from ravora.scheduled_budget import reserve_auxiliary
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            reserve_auxiliary(db,key,time.time())
            self._call_state(db,key,'dispatched',attempted=True)

    def dispatch_budgeted_reply(self,key,input_bytes,output_tokens,attempts,monthly_usd):
        """Reserve estimated Flash-Lite cost in integer microdollars, including concurrent hedges."""
        # Text-only. Allow one input token per UTF-8 byte plus protocol overhead.
        # Standard price per million tokens: $0.30 input and $2.50 output (including thinking).
        reservation=reply_reservation(input_bytes,output_tokens,attempts)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            call=db.execute("""SELECT json_extract(p.summary,'$.ja_prewrite_slot'), json_extract(p.summary,'$.ja_prewrite_request'),json_extract(p.summary,'$.purpose') FROM provider_calls p JOIN api_usage a ON a.id=p.id WHERE p.id=?
                AND p.provider='gemini' AND p.operation IN ('generate','stream_generate') AND p.state='prepared'
                AND p.attempted=0 AND a.model='gemini-3.5-flash-lite' AND a.mode='cloud'""",(key,)).fetchone()
            if not call:raise ProviderError('INVALID_REPLY_BUDGET_RESERVATION')
            prep,=db.execute("SELECT json_extract(summary,'$.ja_news_prep_slot') FROM provider_calls WHERE id=?",(key,)).fetchone()
            if prep is not None:
                check_news_reservation(db, prep, call[2], reservation)
            if call[0] is not None:
                if call[1] and db.execute("""SELECT 1 FROM provider_calls WHERE attempted=1 AND
                        json_extract(summary,'$.ja_prewrite_slot')=? AND json_extract(summary,'$.ja_prewrite_request')=? LIMIT 1""",
                        (call[0],call[1])).fetchone():
                    raise ProviderError('JA_PREWRITE_REQUEST_ALREADY_DISPATCHED')
                # Keep the existing slate and the three-question pilot separately bounded on the same ledger.
                followup = call[2] in JA_FOLLOWUP_PURPOSES
                spent, = db.execute("""SELECT COALESCE(SUM(json_extract(summary,'$.reply_reserved_microusd')),0)
                    FROM provider_calls WHERE attempted=1 AND json_extract(summary,'$.ja_prewrite_slot')=?
                    AND (COALESCE(json_extract(summary,'$.purpose'),'') IN (?,?,?))=?""",
                    (call[0],*JA_FOLLOWUP_PURPOSES,followup)).fetchone()
                if call[2]=='ja_followup_question' and db.execute(
                        """SELECT COUNT(*) FROM provider_calls WHERE attempted=1 AND json_extract(summary,'$.ja_prewrite_slot')=?
                           AND json_extract(summary,'$.purpose')='ja_followup_question'""",(call[0],)).fetchone()[0]>=3:
                    raise ProviderError('JA_FOLLOWUP_QUESTION_LIMIT')
                ceiling = JA_FOLLOWUP_MICROUSD if followup else JA_PREWRITE_MICROUSD
                if call[2] in ('ja_manuscript_write','ja_manuscript_review'):
                    ceiling -= 12_000
                if spent + reservation > ceiling:
                    raise ProviderError('JA_PREWRITE_SLOT_LIMIT')
            if self.scheduled_budget:
                viewer = gemini_budget.is_viewer(db, key)
                now = time.time()
                month = gemini_budget.check(db, now, reservation, viewer=viewer, monthly_usd=monthly_usd)
                db.execute("""UPDATE provider_calls SET summary=json_set(summary,'$.gemini_sent_at',?,
                            '$.gemini_viewer',?,'$.gemini_attempts',?) WHERE id=?""",
                           (now, int(viewer), attempts, key))
            else:
                month = dt.datetime.now(gemini_budget.JST).strftime('%Y-%m')
                used = db.execute(f"""SELECT COALESCE(SUM({gemini_budget.REPLY_COST}),0)
                    FROM provider_calls p JOIN api_usage a USING(id) WHERE {gemini_budget.REPLY_WHERE}
                    AND COALESCE(json_extract(p.summary,'$.reply_budget_month'),
                        strftime('%Y-%m',a.created_at,'unixepoch','+9 hours'))=?""",(month,)).fetchone()[0]
                if used+reservation>monthly_usd*1_000_000:raise ProviderError('LOCAL_MONTHLY_REPLY_LLM_LIMIT')
            db.execute("""UPDATE provider_calls SET summary=json_set(summary,'$.reply_budget_month',?,
                '$.reply_reserved_microusd',?) WHERE id=?""",(month,reservation,key))
            self._call_state(db,key,'dispatched',attempted=True)

    def settle_reply(self,key,usage):
        """Settle an off-air news-bank request. Scheduled runs settle with call_state."""
        if self.scheduled_budget:  # Scheduled calls settle only on acceptance.
            return
        cost=reply_cost(usage)
        if cost is None:
            return
        with self.connect() as db:
            db.execute("""UPDATE provider_calls SET summary=json_set(summary,'$.reply_reserved_microusd',?,
                '$.reply_reservation_before_settle',json_extract(summary,'$.reply_reserved_microusd'))
                WHERE id=? AND attempted=1 AND json_extract(summary,'$.ja_news_prep_slot') IS NOT NULL
                AND json_extract(summary,'$.reply_reservation_before_settle') IS NULL""",(cost,key))

    def call_usage(self,key,usage):
        values=[]
        for name in ('input_tokens','output_tokens','total_tokens','thought_tokens','cached_input_tokens'):
            value=usage.get(name)
            values.append(value if type(value) is int and value>=0 else None)
        model=usage.get('response_model')
        if not isinstance(model,str) or not re.fullmatch(r'[a-zA-Z0-9._/-]{1,160}',model):model=None
        with self.connect() as db:
            db.execute('''UPDATE api_usage SET input_tokens=COALESCE(?,input_tokens),output_tokens=COALESCE(?,output_tokens),
                total_tokens=COALESCE(?,total_tokens),thought_tokens=COALESCE(?,thought_tokens),
                cached_input_tokens=COALESCE(?,cached_input_tokens),response_model=COALESCE(?,response_model) WHERE id=?''',(*values,model,key))

            attempts, winner, delay = (usage.get(k) for k in ('rpc_attempts','rpc_winner','hedge_ms'))
            if (type(attempts) is int and 1 <= attempts <= 3 and type(delay) is int and 600 <= delay <= 1300
                    and (winner is None or type(winner) is int and 0 <= winner < attempts)):
                # トークン数は採用した応答分。取消した並行要求の請求は不明のまま分ける。
                db.execute("""UPDATE provider_calls SET summary=json_set(summary,
                    '$.voice_rpc_attempts',?, '$.voice_rpc_winner',?, '$.voice_hedge_ms',?)
                    WHERE id=? AND provider='gemini' AND attempted=1""",(attempts,winner,delay,key))

    def reply_cache_savings(self,session=None):
        """Input-only estimate for measured Flash-Lite replies in one developer connection."""
        with self.connect() as db:
            if session is None:
                latest=db.execute("SELECT session FROM developer_inputs WHERE mode='cloud' ORDER BY created_at DESC LIMIT 1").fetchone()
                session=latest[0] if latest else None
            calls,measured,inputs,hits=db.execute("""
                WITH replies AS (
                    SELECT a.input_tokens, a.cached_input_tokens,
                           a.input_tokens>0 AND a.cached_input_tokens BETWEEN 0 AND a.input_tokens AS measured
                    FROM developer_inputs d JOIN conversation_turns t ON t.source_event_id=d.source_event_id
                    JOIN api_usage a ON a.turn_id=t.turn_id JOIN provider_calls p ON p.id=a.id
                    WHERE d.session=? AND d.mode='cloud' AND a.mode='cloud' AND a.attempted=1
                      AND a.provider='gemini' AND a.model='gemini-3.5-flash-lite'
                      AND p.operation IN ('generate','stream_generate')
                )
                SELECT COUNT(*), COUNT(*) FILTER (WHERE measured),
                       SUM(input_tokens) FILTER (WHERE measured), SUM(cached_input_tokens) FILTER (WHERE measured)
                FROM replies""",(session,)).fetchone()
        # Gemini Developer API Standard text input, USD per million tokens, 2026-11-21.
        # Use integer nanodollars until presentation. One usage row covers the selected stream.
        return {'session':session,'model':'gemini-3.5-flash-lite','calls':calls,'measured_calls':measured,
                'unknown_calls':calls-measured,'input_tokens':inputs,'cached_input_tokens':hits,
                'uncached_baseline_usd':inputs*300/1e9 if measured else None,
                'estimated_input_usd':((inputs-hits)*300+hits*30)/1e9 if measured else None,
                'estimated_savings_usd':hits*270/1e9 if measured else None}

    def prepare_memory_call(self,job):
        key=self.prepare_call(job['turn_id'],'gemini','extract_memory',
            {'comment_characters':len(job['text']),'policy':job['policy']},model=job['model'],mode=job['scope'])
        with self.connect() as db:
            row=db.execute("""UPDATE memory_jobs SET api_call_id=?,request_state='prepared'
                WHERE turn_id=? AND status='running' AND claim_token=? AND lease_until>? AND request_attempted=0""",
                (key,job['turn_id'],job['claim_token'],time.time()))
        if not row.rowcount:self.call_state(key,'cancelled_before_send');return None
        return key

    def dispatch_memory_call(self,job,key):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            now=time.time()
            confirmation = job.get('confirmation_context')
            if confirmation and self.confirmation_context(db,job,now) != confirmation:
                return False
            row=db.execute("""UPDATE memory_jobs SET request_state='dispatched',request_attempted=1
                WHERE turn_id=? AND api_call_id=? AND status='running' AND claim_token=? AND lease_until>?
                  AND request_attempted=0 AND EXISTS(SELECT 1 FROM source_events s JOIN conversation_turns t
                    ON t.source_event_id=s.id WHERE s.id=memory_jobs.source_event_id AND t.turn_id=memory_jobs.turn_id
                    AND s.text=? AND s.is_deleted=0 AND s.raw_purged_at IS NULL AND s.expires_at>?
                    AND t.played=1 AND t.status='completed' AND t.viewer=memory_jobs.scope||':'||s.viewer_key)""",
                (job['turn_id'],key,job['claim_token'],now,job['text'],now))
            if not row.rowcount:return False
            if self.scheduled_budget:
                from ravora.scheduled_budget import reserve_auxiliary
                reserve_auxiliary(db,key,now)
            db.execute("UPDATE provider_calls SET state='dispatched',attempted=1,updated=? WHERE id=?",(now,key))
            db.execute("UPDATE api_usage SET status='dispatched',attempted=1 WHERE id=?",(key,))
        return True

    def memory_call_state(self,job,key,state,*,code=None):
        self.call_state(key,state,code=code)
        with self.connect() as db:
            db.execute('UPDATE memory_jobs SET request_state=? WHERE turn_id=? AND api_call_id=?',(state,job['turn_id'],key))


class SpeechController:
    checks_spoken_language = True
    pins_reply_language = True
    allow_speculative_lead = True

    def __init__(self,settings,store,output,*,providers=None,clock=time.monotonic,memory_extractor=None):
        self.s=settings;self.store=store;self.output=Path(output);self.clock=clock
        self.text,self.reaction,self.speech=providers or adapters(settings)
        if settings.twitch_recall_mode=='session' and settings.memory_enabled and (not store.window or store.window.closed):
            store.window = session_window.SessionWindow()
        self.program_pcm = None
        self.initiative_audio_limit = None
        self.initiative_max_sentences = 3
        self.language_voices = None
        self.reply_playable = None
        self.memory_worker=MemoryWorker(store,settings,extractor=memory_extractor)
        self.character=CharacterRuntime(idle_seconds=settings.character_idle_seconds,max_initiatives=settings.character_max_initiatives) if settings.character_enabled else None

    def run(self, comment, viewer, turn_id, emit, cancel, *, followup=None):
        turn = _SpeechTurn(self, comment, viewer, turn_id, emit, cancel, followup)
        if not turn.begin():
            return {}
        try:
            turn.load_history()
            if not turn.select_memories():
                return turn.metrics
            if self.s.mode == 'cloud' and not self.s.api_enabled:
                return turn.hold_disabled()
            turn.start_workers()
            return turn.speak()
        finally:
            if turn.runtime is not None:
                turn.sentences.close()


class _SpeechTurn:
    """One invocation, including its cancellation fence and the bounded sentence queue.

    The controller can be reused. History, claims and in-flight voice choices belong
    to this turn, even when a cancelled producer finishes after the next turn starts.
    """

    def __init__(self, controller, comment, viewer, turn_id, emit, cancel, followup):
        self.controller = controller
        self.comment, self.viewer, self.turn_id = comment, viewer, turn_id
        self.emit, self.cancel, self.followup = emit, cancel, followup

    def begin(self):
        controller = self.controller
        self.start = controller.clock()
        self.wall_start = time.time()
        self.deadline = self.start + controller.s.turn_timeout
        self.initiative = self.viewer.startswith('ray-initiative:')
        self.brief = self.initiative and controller.initiative_audio_limit is not None
        self.desk = (
            getattr(self.followup, 'desk_turn', None) if self.initiative else getattr(controller, 'desk_turn', None)
        )
        self.live_host = self.viewer == viewer_key('live-host', 'host')
        self.take = studio_take.for_turn(controller.store, self.turn_id) if self.live_host else None
        self.character_epoch = None
        if controller.character:
            with controller.character.lock:
                if self.cancel.is_set():
                    return False
                self.character_epoch = controller.character.begin(
                    self.turn_id,
                    self.comment,
                    initiative=self.initiative,
                    viewer=self.viewer,
                    opening=self.followup,
                    scoped_history=bool(self.take),
                )
        self.metrics = {
            'clock_started_at': self.wall_start,
            'mode': controller.s.mode,
            'first_text_ms': None,
            'first_sentence_ms': None,
            'first_audio_ready_ms': None,
            'reaction_ms': None,
            'chunks': 0,
            'characters': 0,
            'provider_requests': 0,
        }
        transport = getattr(controller.text, 'http', None)
        self.series = self.followup if self.brief and getattr(self.followup, 'preparation', '') else None
        self.voice_turn = self.live_host and getattr(controller.text, 'cohost_speech_end', None) is not None
        if (
            (self.brief or self.voice_turn)
            and not self.series
            and not self.cancel.is_set()
            and isinstance(transport, GeminiStreamConnection)
        ):
            if transport.prepare_for_turn():
                self.metrics['gemini_preconnect_ms'] = round((controller.clock() - self.start) * 1000, 3)
        self.reversal_tail = None
        self.speech = controller.speech
        self.reversal_tail = None
        self.voices = (
            controller.language_voices
            if controller.character and isinstance(controller.text, GeminiText) and not self.initiative
            else None
        )
        self.fallback = controller.s.language[:2]
        self.threshold = controller.s.tts_language_confidence
        self.public_ground = (
            getattr(controller, 'public_grounding', None) if self.viewer.startswith(('twitch:', 'youtube:')) else None
        )
        self.ground = None
        self.reply = []
        self.producer_error = []
        self.worker_stop = threading.Event()
        self.runtime = getattr(controller.store, 'transient', None)
        self.sentences = (self.runtime.queue(self.turn_id, self.current)
                          if self.runtime is not None else queue.Queue(maxsize=2))
        self.aux = []
        self.twitch_viewer = self.viewer.startswith('twitch:')
        self.viewer_reply = self.viewer.startswith(('twitch:', 'youtube:'))
        self.content_pace = explicit_content_pace(self.comment) if self.viewer_reply and self.voices else None
        self.reserved_name = getattr(controller.text, 'reserved_operator_name', '')
        self.claimed_role = self.twitch_viewer and twitch_viewer_role.claims_role(self.comment, self.reserved_name)
        return True

    def current(self):
        return not self.cancel.is_set() and not self.worker_stop.is_set() and self.controller.clock() < self.deadline

    def publish(self, kind, **data):
        controller = self.controller
        if self.current():
            self.emit(
                {
                    'kind': kind,
                    'clock_started_at': self.wall_start,
                    'elapsed_ms': round((controller.clock() - self.start) * 1000, 2),
                    **data,
                }
            )

    def put(self, value):
        while self.current():
            try:
                self.sentences.put(value, timeout=0.05)
                return
            except queue.Full:
                pass

    def reply_language(self):
        return clear_reply_language(self.comment)

    def role_safe_text(self, text, language):
        if self.twitch_viewer and twitch_viewer_role.unsafe_speech(
            text, claimed=self.claimed_role, operator_name=self.reserved_name
        ):
            if self.claimed_role:
                answer = twitch_viewer_role.without_greeting_address(text, self.reserved_name)
                if answer and answer != text and not twitch_viewer_role.unsafe_speech(
                    answer, claimed=True, operator_name=self.reserved_name
                ):
                    self.metrics['twitch_viewer_role_guard'] = 'address_removed'
                    return answer
            self.metrics['twitch_viewer_role_guard'] = 'neutral_reply'
            return twitch_viewer_role.neutral_greeting(language)
        return text

    def load_history(self):
        controller = self.controller
        self.memory_viewer = controller.s.mode + ':' + self.viewer
        self.session_mode = bool(
            controller.s.twitch_recall_mode == 'session'
            and getattr(controller.store, 'window', None)
            and controller.s.memory_enabled
            and self.viewer.startswith('twitch:')
        )
        self.binding = {}
        self.developer_speaker = controller.store.start(
            self.turn_id,
            self.memory_viewer,
            self.comment,
            developer_id=controller.s.developer_id,
            window_binding=self.binding if self.session_mode else None,
        )
        if self.live_host:
            self.metrics['host_timing'] = {'turn_registered': time.time()}
        self.typed_host = False
        if (
            self.live_host
            and self.voices
            and any(getattr(voice, 'streams_program_pcm', False) for voice in self.voices.values())
        ):
            # The STT console namespaces its text submissions as text:<input id>.
            # Microphone turns have the same host identity but use a bare input id.
            with controller.store.connect() as db:
                origin = db.execute(
                    'SELECT message_id FROM comment_inbox WHERE turn_id=? AND source=?', (self.turn_id, 'live-host')
                ).fetchone()
            self.typed_host = bool(origin and re.fullmatch(r'text:[0-9a-f]{32}', origin[0]))
        if self.typed_host and hasattr(self.voices['en'], 'typed_host_reply'):
            english = copy(self.voices['en'])
            english.typed_host_reply = True
            self.voices = {**self.voices, 'en': english}
        self.ram_rows = ()
        if self.session_mode:
            self.ram_rows = self.read_window(touch=True)
            self.metrics['session_window'] = dict(
                hit=bool(self.ram_rows), input_pairs=len(self.ram_rows), revision=self.binding.get('revision')
            )
        if controller.character:
            controller.memory_worker.wake()
        if self.live_host:
            self.metrics['host_timing']['history_start'] = time.time()
        self.history_count = controller.s.memory_turns
        if self.take:
            # Keep the opening premise available throughout a short studio recording.
            self.history_count = (
                max(10, self.history_count) if self.history_count and controller.s.memory_enabled else 0
            )
        self.operator_name = getattr(controller.text, 'studio_operator_name', '') if self.live_host else ''
        last_two = []
        if self.operator_name and self.take and self.history_count:
            self.history = controller.store.history(
                self.memory_viewer,
                self.history_count,
                turn_id=self.turn_id,
                take=self.take,
                verbatim=True,
                address_replies=last_two,
            )
        else:
            if self.operator_name:
                last_two = controller.store.history(
                    self.memory_viewer, 2, turn_id=self.turn_id, take=self.take, verbatim=True
                )
            self.history = self.prior(self.history_count)
        self.subject = conversation_grounding.followup_subject(self.comment) if not self.initiative else None
        self.board = None
        if isinstance(self.followup, CharacterOpening) and self.followup.board_question and controller.character:
            previous = controller.character.last_board
            if previous and previous[0] == self.followup.board_question:
                self.board = previous[1]
        self.cooldown = bool(self.operator_name) and studio_take.address_on_cooldown(
            self.operator_name, self.comment, last_two
        )

    def read_window(self, *, touch=False):
        controller = self.controller
        if not self.binding:
            return ()
        return tuple(
            r
            for r in controller.store.window.previous(self.binding['key'], self.binding['received'], touch=touch)
            if r.revision == self.binding['revision']
        )

    def prior(self, count):
        controller = self.controller
        if self.session_mode:
            return session_window.messages(self.ram_rows, count)
        if self.take:
            return controller.store.history(
                self.memory_viewer, count, turn_id=self.turn_id, take=self.take, verbatim=True
            )
        return controller.store.history(self.memory_viewer, count, turn_id=self.turn_id)

    def resolve_grounding(self, recent):
        controller = self.controller
        if self.public_ground and self.public_ground.offer:
            if controller.grounding_current(self.public_ground.offer):
                return self.public_ground
            return None
        if self.board:
            exchange = controller.store.followup_exchange(
                self.board.turn, self.board.owner, controller.s.mode, opening=CharacterOpening(self.board.topic).message
            )
            if exchange:
                return conversation_grounding.Grounding(ray_words=exchange[1][:600], mode='same_board')
        if self.public_ground:
            return self.public_ground
        if not self.initiative and self.semantic_enabled and self.candidates and not self.take:
            recent, _ = speech_background(
                controller.s,
                self.comment,
                True,
                self.generation_decision.get('value'),
                recent,
                [],
                selected=self.generation_decision.get('grounding_notes', ()),
            )
        evidence = conversation_grounding.dialogue_evidence(self.comment, recent) if not self.initiative else None
        if not evidence and not recent and not self.take and self.subject == '':
            opening = controller.store.opening_history(controller.character, self.character_epoch, controller.s.mode)
            return conversation_grounding.opening_evidence(opening)
        return evidence

    def grounding_current(self):
        controller = self.controller
        if self.ground.offer:
            return controller.grounding_current(self.ground.offer)
        if (
            self.session_mode
            and self.ram_rows
            and self.ground.mode in ('continue', 'same_subject')
            and not self.public_ground
        ):
            # The caller validates these exact owner-scoped rows before dispatching any speech.
            return True
        if self.public_ground or self.ground.mode in ('current_turn', 'unresolved_reference'):
            return True
        if (
            self.history_count > 1
            and not self.session_mode
            and not self.take
            and not self.semantic_enabled
            and not self.ground.earlier_request
            and (self.ground.mode == 'same_subject' or (self.ground.mode == 'continue' and self.subject == ''))
        ):
            if self.resolve_grounding(self.prior(1)) == self.ground:
                return True
            # More rows may have been omitted by the one-pair privacy scan.
        return self.resolve_grounding(self.prior(self.history_count)) == self.ground

    def select_memories(self):
        controller = self.controller
        recent_for_route = self.history if controller.s.memory_turns >= 4 or not controller.character else self.prior(4)
        if not self.take and not (self.viewer_reply and recent_for_route):
            recent_for_route = recent_for_route + controller.store.opening_history(
                controller.character, self.character_epoch, controller.s.mode
            )
        if self.live_host:
            self.metrics['host_timing']['route_start'] = time.time()
        self.route = (
            controller.character.route(
                self.character_epoch,
                self.comment,
                recent_for_route,
                initiative=self.initiative,
                viewer_reply=self.viewer_reply,
            )
            if controller.character
            else DialogueRoute()
        )
        self.audience = self.viewer.startswith('audience:')
        self.rag = self.route.allow_retrieval(self.metrics, self.comment) and not self.audience
        if self.live_host:
            self.metrics['host_timing']['route_end'] = time.time()
        self.viewer_recall = (
            controller.s.twitch_recall_mode
            if self.viewer.startswith('twitch:') and controller.s.memory_enabled
            else 'off'
        )
        self.public_recap = (
            self.public_ground and self.public_ground.mode == 'previous_topic' and self.public_ground.ray_words
        )
        self.private_reply = False
        if getattr(controller.store,'luna_public_interactions',False) is True:
            from ravora.llm import recall
            self.private_reply = not self.public_recap and recall.requested(self)
        self.use_viewer_recall = self.viewer_recall != 'off'
        self.semantic_enabled = (
            self.rag
            and controller.s.memory_enabled
            and controller.s.semantic_memory_mode != 'off'
            and not self.use_viewer_recall
            and not self.take
        )
        # Only committed evidence enters the context. The dispatch step rechecks it.
        self.metrics['memory_wait_ms'] = 0.0
        self.semantic_done = threading.Event()
        self.semantic_result = {}
        self.generation_decision = {}
        if self.use_viewer_recall:
            self.lookup = twitch_recall.candidates
            if self.session_mode:
                self.lookup = partial(viewer_recall_search.candidates, multiple=True)
            begin = controller.clock()
            self.eligible = self.rag and twitch_recall.asks_for_memory(self.comment)
            if (
                self.session_mode
                and self.rag
                and viewer_recall_search.COMPARISON.search(self.comment)
                and (not self.ram_rows or viewer_recall_search.has_named_topics(self.comment))
            ):
                from ravora.gemini_memory import source_block_reason

                # A comparison can refer to the two people in this very exchange.
                # Explicit recall still requires its normal verified sources.
                recent_pairs = session_window.validated(controller.store, self.binding.get('key'), self.ram_rows)
                immediate_subject = viewer_subject.clarification_for(
                    self.comment, session_window.messages(recent_pairs, controller.s.memory_turns)
                )
                self.eligible = self.eligible or (
                    (not immediate_subject or viewer_recall_search.OLDER.search(self.comment))
                    and not twitch_recall.asks_memory_advice(self.comment)
                    and not viewer_dialogue.asks_ray_preference(self.comment)
                    and not (getattr(controller, 'luna_live', None) and controller.luna_live.standalone_choice(self))
                    and not source_block_reason(self.comment)
                )
            if self.session_mode and self.ram_rows and viewer_recall_search.recent_reference(self.comment):
                self.eligible = False
            if self.public_recap:
                self.eligible = False
            if self.eligible and self.subject is not None:
                # An actual named, on-air reference is separate from the listener's personal memories.
                scoped = (
                    self.prior(self.history_count)
                    if not self.session_mode
                    else session_window.messages(
                        session_window.validated(controller.store, self.binding.get('key'), self.ram_rows),
                        self.history_count,
                    )
                )
                if self.resolve_grounding(scoped):
                    self.eligible = False
            if self.private_reply:
                self.eligible = False
            self.candidates = (
                self.lookup(controller.store, self.viewer, self.comment, controller.s, self.turn_id)
                if self.eligible
                else []
            )
            self.recall = self.metrics['twitch_recall'] = dict(
                mode=self.viewer_recall,
                candidate_count=len(self.candidates),
                sqlite_ms=round((controller.clock() - begin) * 1000, 3) if self.eligible else 0,
                wait_ms=0,
                outcome='pending' if self.candidates else 'empty' if self.eligible else 'skipped',
                prompt_items=0,
            )
            memories = []
        else:
            memories, _ = (
                controller.store.conversation_memories(self.viewer, self.comment, controller.s)
                if self.rag and not self.take
                else ([], 'dialogue_gate')
            )
            self.candidates = (
                controller.store.episode_candidates(
                    self.viewer,
                    self.comment,
                    scope=controller.s.mode,
                    limit=controller.s.semantic_candidate_limit,
                    max_chars=controller.s.semantic_max_chars,
                )
                if self.semantic_enabled
                else []
            )
        self.wait_for_selection = bool(self.candidates) and (
            self.viewer_recall == 'jev' if self.use_viewer_recall else controller.s.semantic_memory_mode == 'jev'
        )
        self.previous_message = (
            controller.store.semantic_previous_message(self.viewer, scope=controller.s.mode, turn_id=self.turn_id)
            if self.candidates and not self.use_viewer_recall
            else ''
        )
        self.topic_evidence = None
        self.taste = ()
        self.lead_render = None
        self.spec_render = None
        self.generation_history = self.history
        self.calls = TurnProviders(controller, self.turn_id, self.metrics, self.current, self.publish)
        self.publish(
            'request_prepared',
            comment_characters=len(self.comment),
            history_turns=len(self.history) // 2,
            memory_items=len(memories),
            mode=controller.s.mode,
        )
        return True

    def hold_disabled(self):
        controller = self.controller
        for provider, operation in (
            [('gemini', 'generate')] if self.initiative else [('gemini', 'generate'), ('jev', 'reaction')]
        ):
            key = controller.store.prepare_call(
                self.turn_id,
                provider,
                operation,
                {'comment_characters': len(self.comment), 'history_turns': len(self.history) // 2},
                model=self.calls.models[provider],
                mode=controller.s.mode,
            )
            if provider == 'gemini':
                self.prepare_context(key)
            controller.store.call_state(key, 'held', code='API_DISABLED')
        self.metrics['total_ms'] = round((controller.clock() - self.start) * 1000, 2)
        controller.store.finish(self.turn_id, '', 'held', self.metrics)
        if not self.cancel.is_set():
            self.emit({'kind': 'held', 'status': 'held', 'code': 'API_DISABLED', 'metrics': self.metrics})
        return self.metrics

    def prepare_context(self, key, *, repair=False):
        controller = self.controller

        # Refresh before dispatch: a removed source cannot survive in the
        # adapter's context from an earlier turn.
        if self.use_viewer_recall:
            notes, method = [], 'twitch_' + self.viewer_recall
            selected = (
                self.candidates[0]['memory_id']
                if self.candidates and self.viewer_recall == 'sqlite'
                else (self.generation_decision.get('value') or {}).get('memory_id')
            )
            if self.session_mode:
                fresh = (
                    self.lookup(controller.store, self.viewer, self.comment, controller.s, self.turn_id)
                    if self.candidates
                    else []
                )
                notes = list(self.candidates) if fresh == self.candidates else []
                if self.candidates:
                    self.recall['outcome'] = 'selected' if notes else 'no_longer_eligible'
            elif selected:
                fresh = self.lookup(controller.store, self.viewer, self.comment, controller.s, self.turn_id)
                notes = [note for note in fresh if note['memory_id'] == selected and note in self.candidates]
                self.recall['outcome'] = 'selected' if notes else 'no_longer_eligible'
            self.recall['prompt_items'] = len(notes)
        else:
            notes, method = (
                controller.store.conversation_memories(
                    self.viewer, self.comment, controller.s, judgment=self.generation_decision.get('value')
                )
                if self.rag
                else ([], 'dialogue_gate')
            )
            notes = controller.store.prior_viewer_notes(notes, self.viewer, controller.s.mode, self.turn_id)
        if (
            self.rag
            and self.metrics['knowledge_rag'] != 'explicit_recall'
            and self.developer_speaker
            and isinstance(controller.text, GeminiText)
        ):
            notes += controller.store.developer_banter_memory(self.viewer, controller.s)
        if self.take:
            notes = studio_take.within_take(controller.store, self.take, notes, self.turn_id)
            method = 'studio_take'
        if isinstance(controller.text, GeminiText):
            controller.text.set_retrieval_strategy(method, reaction=self.generation_decision.get('reaction'))
        elif hasattr(controller.text, 'set_retrieval_strategy'):
            controller.text.set_retrieval_strategy(method)
        supported = hasattr(controller.text, 'set_memories')
        if supported:
            controller.text.set_memories(notes)
        controller.store.record_retrievals(
            self.turn_id, notes, context_prepared=supported, strategy=method, call_id=key
        )
        if self.use_viewer_recall and self.candidates:
            decision = self.generation_decision.get('value') if self.viewer_recall == 'jev' else {'memory_id': selected}
            if self.session_mode:
                decision = {'memory_ids': [n['memory_id'] for n in notes]}
            controller.store.record_semantic_retrieval(
                self.turn_id, self.comment, self.candidates, decision, used=bool(notes and supported)
            )
        if self.semantic_enabled:
            controller.store.record_semantic_retrieval(
                self.turn_id,
                self.comment,
                self.candidates,
                self.generation_decision.get('value'),
                used=self.generation_decision.get('value') is not None,
            )
        context = (
            controller.store.recall_context(
                self.viewer,
                self.comment,
                scope=controller.s.mode,
                developer_id=controller.s.developer_id,
                limit=controller.s.context_max_items,
                max_chars=controller.s.context_max_chars,
                turn_id=self.turn_id,
            )
            if not self.take
            and not self.session_mode
            and (self.rag or (self.developer_speaker and
                 getattr(controller.store, 'needs_reference', lambda _: False)(self.comment)))
            and controller.s.memory_enabled
            and controller.s.context_enabled
            else []
        )
        pace_questions = controller.s.language == 'ja-JP' and not self.initiative
        if self.session_mode:
            began = time.perf_counter()
            self.ram_rows = session_window.validated(controller.store, self.binding.get('key'), self.read_window())
            self.metrics['session_window'].update(
                sent_pairs=len(self.ram_rows), validate_ms=round((time.perf_counter() - began) * 1000, 3)
            )
        recent = self.prior(self.history_count)
        if (
            self.public_ground
            and self.public_ground.offer
            and not controller.grounding_current(self.public_ground.offer)
        ):
            raise ProviderError('CONVERSATION_GROUNDING_SOURCE_REVOKED')
        self.generation_decision['grounding_notes'] = notes
        self.ground = None if self.use_viewer_recall and self.eligible else self.resolve_grounding(recent)
        if (
            not self.ground
            and not self.initiative
            and (self.viewer_reply or self.live_host)
            and not notes
            and not self.candidates
            and not (self.use_viewer_recall and self.eligible)
        ):
            self.ground = conversation_grounding.current_evidence(self.comment, recent)
        if self.ground:
            self.metrics['conversation_grounding'] = self.ground.mode
            if self.ground.offer:
                self.metrics['world_topic_resume'] = self.ground.offer.fact.entity
                self.metrics['world_topic_revision'] = self.ground.offer.revision
        self.generation_decision['recent'] = recent
        if pace_questions:
            cadence_history = (
                recent
                if controller.s.memory_turns >= JAPANESE_QUESTION_WINDOW
                else self.prior(JAPANESE_QUESTION_WINDOW)
            )
            questions = [asked_listener_in_japanese(line) for role, line in cadence_history if role == 'model']
            self.generation_decision['japanese_turn'] = japanese_question_direction(
                questions[-JAPANESE_QUESTION_WINDOW:], self.comment
            )
        self.generation_history, context = speech_background(
            controller.s,
            self.comment,
            bool(self.candidates) and not self.use_viewer_recall,
            self.generation_decision.get('value'),
            recent,
            context,
            selected=notes,
        )
        own_detail = viewer_details_supplied(self.generation_history, context, notes)
        if self.take:
            self.generation_history = recent
            self.metrics['studio_take'] = {
                'number': self.take[1],
                'history_replies': sum(r == 'model' for r, _ in recent),
            }
        elif self.followup is not None:
            self.generation_history = controller.store.followup_history(self.followup, controller.s.mode)
            context = []
        elif not (self.viewer_reply and recent):
            self.generation_history = self.generation_history + controller.store.opening_history(
                controller.character, self.character_epoch, controller.s.mode
            )
        context_supported = hasattr(controller.text, 'set_context')
        if context_supported:
            controller.text.set_context(context)
        controller.store.record_context_retrievals(self.turn_id, context, call_id=key, prepared=context_supported)
        begin = time.monotonic()
        background = (
            controller.store.relationship_context(self.viewer, scope=controller.s.mode, turn_id=self.turn_id)
            if not self.take and not self.audience and controller.s.memory_enabled and controller.s.relationship_enabled
            else None
        )
        if background is not None:
            background['viewer_details_supplied'] = own_detail
        relationship_supported = hasattr(controller.text, 'set_relationship')
        if relationship_supported:
            controller.text.set_relationship(background)
        self.metrics['relationship_lookup_ms'] = round((time.monotonic() - begin) * 1000, 3)
        self.metrics['relationship_context_chars'] = len(relationship_text(background)) if background else 0
        self.metrics['relationship_context_prepared'] = bool(background and relationship_supported)
        self.metrics['context_tiers'] = [e['tier'] for e in context]
        self.metrics['context_items'] = len(context)
        self.metrics['memory_ids'] = [m['memory_id'] for m in notes]
        self.metrics['memory_context_prepared'] = supported
        self.metrics['memory_strategy'] = method
        character_begin = time.monotonic()
        memories = (
            controller.memory_worker.character_memories(self.viewer, self.route, self.comment)
            if controller.character and not self.audience and not self.take
            else ()
        )
        if not self.current():
            raise ProviderError('TURN_CANCELLED')
        if repair:
            return  # Sources have been revalidated. Keep the plan and hook already claimed by this turn.
        self.prepare_character(recent, memories, background)
        self.metrics['character_prepare_ms'] = round((time.monotonic() - character_begin) * 1000, 3)

    def prepare_character(self, recent, memories, background):
        controller = self.controller
        hook = (
            claim_hook(
                controller.store, controller.s.mode, self.viewer, self.turn_id, self.comment, self.route.unspoken_hooks
            )
            if not self.take and self.route.dialogue_policy == 'SHIFT_TO_HOOK'
            else ''
        )
        plan = (
            controller.character.plan(
                self.comment,
                memories,
                background,
                initiative=self.initiative,
                epoch=self.character_epoch,
                host_speaking=self.live_host or self.developer_speaker,
                hook=hook,
            )
            if controller.character
            else None
        )
        if plan and self.viewer_reply:
            pace_languages = tuple(lang for lang, voice in (self.voices or {}).items() if supports_pace(voice))
            preference_topics = (
                viewer_dialogue.topics_in(self.comment) if viewer_dialogue.asks_ray_preference(self.comment) else ()
            )
            plan = plan.for_viewer(pace_languages, preference_topics)
        dialogue_mode = ''
        disclosure, public_lines = '', ()
        labels, exchange_count = (), 0
        if self.session_mode and self.voices and plan is not None:
            disclosure, public_lines = ray_self_disclosure.disclosure(
                self.comment, recent, controller.s.language[:2], luna=getattr(controller.store,'luna_only',False) is True)
            dialogue_mode = 'self_disclosure' if disclosure else viewer_dialogue.kind(self.comment)
            if not dialogue_mode and viewer_dialogue.asks_choice_reason(self.comment, recent):
                dialogue_mode = 'choice_reason'
            if self.twitch_viewer and not self.claimed_role and not self.eligible:
                ask = viewer_subject.clarification_for(self.comment, recent)
                confirmation = viewer_subject.confirmation_answer(self.comment, recent) if not ask else None
                subject_lines = (
                    viewer_subject.QUESTIONS[ask]
                    if ask
                    else confirmation or viewer_subject.viewer_selection(self.comment, recent)
                )
                if confirmation:
                    if viewer_subject.self_confirmation(self.comment):
                        subject = 'viewer'
                    elif viewer_subject.ray_confirmation(self.comment):
                        subject = 'ray'
                    else:
                        subject = 'other'
                    self.generation_decision['confirmed_subject'] = subject
                if subject_lines:
                    target = self.reply_language() or (
                        'ja' if re.search(r'[ぁ-龯]', self.comment) else 'en'
                    )
                    disclosure, dialogue_mode = '', ''
                    public_lines = (subject_lines[target],)
                    self.generation_decision['public_line'] = public_lines[0]
                    self.generation_decision['public_language'] = target
            if not public_lines:
                public_lines = viewer_dialogue.capability_choices(
                    dialogue_mode, self.comment, recent, controller.s.language[:2]
                )
            if (
                dialogue_mode in ('day', 'shift', 'story', 'joke', 'wish', 'recap')
                and self.ram_rows
                and controller.s.memory_turns
            ):
                self.topic_evidence = viewer_dialogue.session_topics(controller.store, self.binding, self.turn_id)
                labels, exchange_count = self.topic_evidence
        if self.typed_host and plan and controller.s.language.startswith('ja'):
            from ravora import host_text

            anchor = host_text.anchored_history(self.comment, recent)
            line = host_text.character_answer(self.comment, recent,luna=getattr(controller.store,'luna_only',False) is True)
            if line:
                self.generation_decision['public_line'] = (
                    host_text.first_sentence(line) if host_text.single_sentence(self.comment) else line
                )
            if anchor:
                self.generation_history = anchor
                self.generation_decision['host_anchor'] = anchor
            self.generation_decision['host_direction'] = host_text.direction(self.comment, anchor)
            self.metrics['host_answer'] = dict(authored=bool(line), anchor_pairs=len(anchor) // 2)
        if (
            plan
            and controller.s.memory_enabled
            and self.viewer.startswith(('twitch:', 'youtube:'))
            and not disclosure
            and not (self.session_mode and self.eligible)
        ):
            self.taste = spoken_taste.recall(controller.store, controller.s.mode, self.comment, recent)
        if isinstance(controller.text, GeminiText):
            controller.text.grounded_choices = (
                public_lines
                or viewer_dialogue.grounded_choices(
                    dialogue_mode, self.comment, recent, labels, controller.s.language[:2]
                )
                if self.session_mode and self.voices and plan is not None
                else ()
            )
            if public_lines and not self.eligible:
                # Both sources above accept whole authored questions. An entirely
                # Japanese question such as たとえば？ also identifies its language.
                language = self.reply_language()
                if (
                    not language
                    and re.fullmatch(r'[ぁ-ゖァ-ヺ一-龯々ー、。？！?! 　]+', self.comment)
                    and re.search(r'[ぁ-ゖ]', self.comment)
                ):
                    language = 'ja'
                if language == controller.s.language[:2]:
                    self.generation_decision['public_line'] = random.choice(public_lines)
        if dialogue_mode:
            instruction = disclosure or viewer_dialogue.direction(
                dialogue_mode,
                labels,
                exchange_count,
                viewer_dialogue.topics_in(self.comment),
                controller.s.language[:2],
            )
            if dialogue_mode == 'wish' and len(recent) >= 2 and viewer_dialogue.kind(recent[-2][1]) == 'wish':
                instruction = (
                    'Continue the concrete wish in your immediately previous answer; give one specific first step.'
                )
            plan = viewer_dialogue.apply_plan(plan, dialogue_mode, instruction)
            self.metrics['viewer_dialogue'] = dict(mode=dialogue_mode, topics=labels)
        if self.taste:
            if isinstance(controller.text, GeminiText):
                controller.text.grounded_choices = ()
            plan = replace(
                plan,
                delivery=(plan.delivery + ' ' + spoken_taste.direction(self.taste, self.comment)).strip(),
                has_spoken_taste=True,
            )
        if (
            plan
            and self.session_mode
            and self.voices
            and not self.eligible
            and not disclosure
            and spoken_taste.choice_with_reason(self.comment)
        ):
            self.generation_decision['choice_lead'] = True
            if isinstance(controller.text, GeminiText):
                controller.text.grounded_choices = ()
            plan = replace(
                plan,
                delivery=(
                    plan.delivery + ' Lead with the selected option and one short reason '
                    'in a single short sentence. End that sentence before any optional aside or question.'
                ).strip(),
            )
        if (
            self.taste
            and plan
            and self.session_mode
            and self.voices
            and controller.program_pcm
            and not self.initiative
            and isinstance(controller.text, GeminiText)
            and controller.s.language.startswith('ja')
            and getattr(self.voices['ja'], 'local', False)
            and (
                self.voices['ja'].voice == 'ja-JP-Aivis-Kanon-Normal' or getattr(self.voices['ja'], 'studio_02', False)
            )
        ):
            lead = spoken_taste.predictable_lead(self.comment, self.taste)
            if lead:
                self.generation_decision['known_lead'] = lead
                ask_back = not any(asked_listener_in_japanese(line) for role, line in recent[-4:] if role == 'model')
                controller.text.grounded_choices = spoken_taste.known_reply_options(self.comment, lead, ask_back)
                plan = replace(plan, delivery=plan.delivery + ' Start with this exact spoken text: ' + lead)
        if hasattr(controller.text, 'set_character_plan'):
            controller.text.set_character_plan(plan)
        self.generation_decision['character_plan'] = plan
        controller.memory_worker.character_referenced(memories)

    def dispatch_reply(self, key, *, repair=False):
        controller = self.controller
        if not self.current():
            controller.store.call_state(key, 'cancelled_before_send')
            return False
        if self.typed_host:
            self.metrics.setdefault('host_timing', {})['context_start'] = time.time()
        self.prepare_context(key, repair=repair)
        if self.typed_host:
            self.metrics['host_timing']['context_end'] = time.time()
        if not repair and 'public_line' in self.generation_decision:
            controller.store.call_state(key, 'held', code='AUTHORED_PUBLIC_REPLY')
            self.publish('call_held', call_id=key, provider='gemini', code='AUTHORED_PUBLIC_REPLY')
            return True
        return self.calls.dispatch(key, 'gemini')

    def start_workers(self):
        controller = self.controller
        self.extension = (
            getattr(controller, 'extension_turn', None)
            if (controller.s.api_enabled and self.voices and not self.claimed_role and not self.desk
                and (getattr(controller.store, 'luna_only', False) is not True
                     or (self.twitch_viewer and getattr(getattr(controller, 'luna_live', None),
                                                       'public_interactions', False) is True)))
            else None
        )
        if self.twitch_viewer:
            from ravora.twitch_banter import mode_for

            self.viewer_tone = mode_for(self.comment)
            self.metrics['twitch_delivery_mode'] = self.viewer_tone
            if self.viewer_tone in ('stop', 'plain', 'care', 'name'):
                self.extension = None
        self.original_pieces = []
        self.article_reference = None
        service = getattr(controller, 'luna_live', None)
        if getattr(service, 'article_index', None) is not None and isinstance(controller.reaction, JevReaction):
            from ravora.air_reference import prepare
            self.article_reference = prepare(service, self)
        generate = ReplyGeneration(self).generate
        for function in (generate,) if self.initiative or getattr(self,'private_reply',False) else (generate, self.react):
            thread = threading.Thread(target=function, daemon=True)
            if self.live_host and function is generate:
                self.metrics['host_timing']['generate_start'] = time.time()
            thread.start()
            self.aux.append(thread)

    def react(self):
        controller = self.controller
        key = None
        reference = getattr(self, 'article_reference', None)
        try:
            dialogue = {'dialogue': True} if isinstance(controller.reaction, JevReaction) and self.live_host else {}
            if reference and reference.offers:
                dialogue['aired_news'] = reference.offer(self)
            key = self.calls.prepared('jev', 'reaction', {'comment_characters': len(self.comment)})
            if not self.calls.dispatch(key, 'jev'):
                return
            if self.wait_for_selection and self.use_viewer_recall and isinstance(controller.reaction, JevReaction):
                fresh = self.lookup(controller.store, self.viewer, self.comment, controller.s, self.turn_id)
                offered = [item for item in self.candidates if item in fresh]
                value = controller.reaction.classify(self.comment, viewer_memories=offered, **dialogue)
            elif self.session_mode and self.eligible and isinstance(controller.reaction, JevReaction):
                # Fetch a wider independently scoped pool, ensuring both proposed reports are visible.
                fresh = (
                    self.lookup(controller.store, self.viewer, self.comment, controller.s, self.turn_id)
                    if self.candidates
                    else []
                )
                active = [n for n in self.candidates if n in fresh]
                pool = twitch_recall.candidates(controller.store, self.viewer, self.comment, controller.s, self.turn_id)
                offered = (active + [n for n in pool if n not in active])[: controller.s.semantic_candidate_limit]
                proposed = tuple(n['memory_id'] for n in active if n in offered)
                value = controller.reaction.classify(
                    self.comment, viewer_memories=offered, proposed_memory_ids=proposed, **dialogue
                )
                if not offered:
                    value['semantic'] = {'reference': 'none', 'memory_id': None}
            elif self.wait_for_selection and isinstance(controller.reaction, JevReaction):
                current_candidates = controller.store.revalidate_episode_candidates(
                    self.viewer, self.comment, controller.s, self.candidates
                )
                value = controller.reaction.classify(
                    self.comment, candidates=current_candidates, previous_message=self.previous_message, **dialogue
                )
            else:
                value = controller.reaction.classify(self.comment, **dialogue)
            self.calls.received(key, 'jev')
            if not isinstance(value, dict) or value.get('reaction') not in (
                ('joy', 'surprise', 'neutral', 'thinking', 'concerned') if dialogue.get('dialogue') else ('joy', 'surprise', 'neutral')
            ):
                raise ProviderError('INVALID_REACTION')
            if self.current():
                if reference and reference.offers:
                    reference.complete(value.pop('_news_reference', None))
                if controller.character:
                    controller.character.react(self.character_epoch, value['reaction'])
                semantic = value.pop('semantic', None)
                if semantic is not None:
                    self.semantic_result.update(
                        value=semantic, reaction=value.get('reaction'), ready_at=time.monotonic()
                    )
                    self.semantic_done.set()
                    controller.store.record_semantic_retrieval(
                        self.turn_id, self.comment, self.candidates, semantic, call_id=key
                    )
                controller.store.record_reaction(self.turn_id, value)
                self.metrics['reaction_ms'] = round((controller.clock() - self.start) * 1000, 2)
                self.publish('reaction', **value)
            controller.store.call_usage(key, getattr(controller.reaction, 'usage', {}))
            self.calls.accepted(key, 'jev')
        except Exception as exc:
            if key:
                try:
                    self.calls.failed(key, 'jev', exc)
                except Exception:
                    pass
            self.publish('reaction_unavailable', reaction='neutral')
        finally:
            if reference and reference.offers and not reference.ready.is_set():
                reference.complete(None)
            self.semantic_done.set()

    def finish_with_extension(self):
        controller = self.controller
        from . import reply_extension

        luna_only = getattr(controller.store, 'luna_only', False) is True
        if luna_only and 'luna_reply' not in self.metrics:
            return
        if (
            not self.extension
            or self.producer_error
            or not self.original_pieces
            or not self.current()
            or (self.ground and self.ground.bounded(self.comment))
        ):
            return
        original = ' '.join(self.original_pieces)
        if viewer_subject.asked_subject(original) or self.generation_decision.get('pace_only'):
            return
        subject = self.generation_decision.get('confirmed_subject')
        language = self.metrics.get('tts_route', {}).get('language', self.fallback)
        report = self.metrics['extension'] = {
            'original': original,
            'base_chunks': len(self.original_pieces),
            'decision': None,
            'outcome': 'waiting_for_audio',
        }
        self.extension.base_count = len(self.original_pieces)
        # The confirmation is already queued. Start the optional text while
        # its TTS renders. The media floor still admits only on-time audio.
        while not subject and self.current() and not self.extension.audible.wait(0.05):
            if self.extension.skip_reason():
                report['outcome'] = 'new_input'
                return
        if not self.current() or self.extension.skip_reason():
            report['outcome'] = 'cancelled'
            return
        recent = self.generation_decision.get('recent', self.history)[-2 if subject else -6 :]
        if (
            self.ram_rows
            and session_window.validated(controller.store, self.binding['key'], self.ram_rows) != self.ram_rows
            or controller.reply_playable
            and not controller.reply_playable()
            or sensitive(self.comment)
            or sensitive(original)
        ):
            report['outcome'] = 'source_unavailable'
            return
        ctx = dict(
            language=language,
            viewer_comment=self.comment,
            original=original,
            history=[(role, line) for role, line in recent if not sensitive(line)],
        )
        if self.ground:
            if not self.grounding_current():
                report['outcome'] = 'source_unavailable'
                return
            ctx['conversation_evidence'] = self.ground.data()
        if self.viewer_reply:
            ctx['viewer_reply'] = True
        if 'voice_delivery' in self.metrics:
            ctx['voice_delivery'] = dict(self.metrics['voice_delivery'])
        if subject:
            if len(ctx['history']) != 2:
                report['outcome'] = 'source_unavailable'
                return
            ctx['resolved_subject'] = subject
        purpose = 'subject_confirmation_extension' if subject else 'public_reply_extension'
        key = None if luna_only else self.calls.prepared(
            'gemini', 'generate', {'purpose': purpose, 'base_chunks': len(self.original_pieces)})
        sent = False

        def book(size, limit):
            nonlocal sent
            if not self.current() or self.extension.skip_reason():
                raise ProviderError('TURN_CANCELLED')
            if controller.s.monthly_reply_llm_usd:
                controller.store.dispatch_budgeted_reply(key, size, limit, 1, controller.s.monthly_reply_llm_usd)
            else:
                controller.store.call_state(key, 'dispatched', attempted=True)
            sent = True
            report['dispatch_after_onset_ms'] = (
                round((time.monotonic() - self.extension.at) * 1000, 2) if self.extension.at is not None else None
            )
            self.calls.count_request()

        try:
            if luna_only:
                from ravora.llm.openai.chat import extension
                chunks = extension(controller.luna_live, self, original)
            else:
                chunks = reply_extension.review(
                    controller.text, controller.store, key, controller.s, ctx, book, twitch_viewer=self.twitch_viewer
                )
                # Record the verdict even if the media deadline closed the turn.
                with controller.store.connect() as db:
                    db.execute(
                        "UPDATE provider_calls SET summary=json_set(summary,'$.editor_decision',?) WHERE id=?",
                        ('null' if chunks is None else 'json', key),
                    )
                controller.store.call_state(key, 'accepted')
            report['decision'] = 'null' if chunks is None else 'json'
            if chunks is None:
                report['outcome'] = 'complete'
                return
            report['proposed'] = chunks
            if (
                not self.current()
                or self.extension.skip_reason()
                or controller.reply_playable
                and not controller.reply_playable()
            ):
                report['outcome'] = 'source_changed'
                return
            if (subject or (self.ground and self.ram_rows)) and session_window.validated(
                controller.store, self.binding['key'], self.ram_rows
            ) != self.ram_rows:
                report['outcome'] = 'source_changed'
                return
            room = controller.s.max_chunks - len(self.original_pieces)
            lines = reply_extension.validated(
                chunks,
                original,
                language,
                controller.s.max_reply_chars - len(original),
                min(1, room) if subject else room,
                confirmation=bool(subject),
            )
            if self.ground:
                lines = [
                    line for line in lines if self.ground.check(line.speech, language, self.comment) == line.speech
                ]
                if not self.grounding_current():
                    lines = []
            if subject:
                lines = [
                    line
                    for line in lines
                    if not viewer_subject.asked_subject(line.speech)
                    and len(SentenceBuffer(limit=len(line.speech)).feed(line.speech, final=True)) == 1
                ]
            if self.twitch_viewer:
                from ravora.twitch_banter import echoed_heckle_reply

                lines = [
                    line for line in lines if echoed_heckle_reply(self.comment, line.speech, language) == line.speech
                ]
            if self.cooldown:
                lines = [
                    replace(line, speech=studio_take.without_address(line.speech, self.operator_name)) for line in lines
                ]
            if self.twitch_viewer and twitch_viewer_role.unsafe_speech(
                ' '.join(line.speech for line in lines), claimed=False
            ):
                lines = []
                self.metrics['twitch_viewer_role_guard'] = 'dropped_extension'
            report['outcome'] = 'reserved' if lines else 'validation_hold'
            for line in lines:
                self.publish('character_action', **line.action())
                self.put(line)
        except Exception as exc:
            code = str(exc) if isinstance(exc, (ProviderError, CharacterError)) else type(exc).__name__
            if luna_only:
                # Lunaの予約と結果不明の記録は送信側が所有する。
                report.update(outcome='error', code=type(exc).__name__)
                return
            controller.store.call_state(
                key,
                'outcome_unknown'
                if sent and ('CONNECTION' in code or 'TIMEOUT' in code)
                else 'failed'
                if sent
                else 'held',
                code=code,
            )
            report.update(outcome='error', code=code)

    def speak(self):
        controller = self.controller
        status = 'completed'
        code = None
        self.prepared_audio = []
        try:
            while self.current():
                try:
                    sentence = self.sentences.get(timeout=0.05)
                except queue.Empty:
                    continue
                if not self.current():
                    break
                if sentence is None:
                    if self.producer_error:
                        raise ProviderError(self.producer_error[0])
                    break
                if not synthesize(self, sentence):
                    break
            if self.cancel.is_set():
                status = 'cancelled'
            elif controller.clock() >= self.deadline:
                raise ProviderError('TURN_DEADLINE')
            elif (
                self.brief
                and self.metrics.get('initiative_hold')
                and (
                    not self.reply
                    or (
                        self.metrics['initiative_hold'] == 'INITIATIVE_AUDIO_TOO_LONG'
                        and self.metrics['first_audio_ready_ms'] is None
                    )
                )
            ):
                status, code = 'held', self.metrics['initiative_hold']
            elif self.desk and self.brief and len(self.reply) != self.desk.chunks:
                status, code = 'held', 'DESK_INCOMPLETE_WORDING'
            elif (account := self.metrics.get('world_topic_inquiry')) and len(self.reply) != len(account['parts']):
                status, code = 'held', 'WORLD_TOPIC_INCOMPLETE_WORDING'
            elif not self.reply:
                raise ProviderError('EMPTY_GENERATED_REPLY')
            elif self.prepared_audio:
                if not controller.grounding_current(self.followup.offer):
                    status, code = 'held', 'WORLD_TOPIC_UNAVAILABLE'
                else:
                    self.metrics['world_topic_audio_prepared_ms'] = round((controller.clock() - self.start) * 1000, 2)
                    for event in self.prepared_audio:
                        self.publish('audio', **event)
        except Exception as exc:
            status = 'failed'
            code = str(exc) if isinstance(exc, ProviderError) else 'SPEECH_PIPELINE_FAILED'
        finally:
            # Uncertain calls and partial speech are retained, never retried automatically.
            # Stop producers immediately on failure. On success let already-running
            # reaction bookkeeping finish before invalidating its current() fence.
            if status != 'completed':
                self.worker_stop.set()
                if controller.character:
                    controller.character.cancel(event=self.turn_id)
            for thread in self.aux:
                thread.join(timeout=controller.s.timeout + 0.2)
            self.worker_stop.set()
            self.metrics['total_ms'] = round((controller.clock() - self.start) * 1000, 2)
            if controller.character:
                self.metrics['character'] = controller.character.metrics()
                with controller.memory_worker.lock:
                    self.metrics['character_memory'] = dict(controller.memory_worker.character_counts)
            controller.store.finish(self.turn_id, ' '.join(self.reply), status, self.metrics)
            if status == 'completed' and self.initiative and getattr(self.followup, 'article_url', ''):
                index = getattr(getattr(controller, 'luna_live', None), 'article_index', None)
                if index is not None:
                    # ベクトルのみ先行計算。候補への採用には投稿時点の送出確認が別途必要。
                    index.warm(' '.join(self.reply))
        if not self.cancel.is_set():
            self.emit(
                {
                    'kind': 'complete' if status == 'completed' else 'held' if status == 'held' else 'error',
                    'status': status,
                    'code': code,
                    'metrics': self.metrics,
                }
            )
        return self.metrics

class ConversationBridge:
    """One turn worker. Old events and duplicate chunk claims cannot reach playout."""
    def __init__(self,settings,store,output,fence,lock,*,providers=None,memory_extractor=None):
        self.controller=SpeechController(settings,store,output,providers=providers,memory_extractor=memory_extractor)
        self._init_playout(fence,lock)

    def _init_playout(self,fence,lock):
        self.fence=fence;self.lock=lock
        self.playout_state = self.playout_hooks = None
        self.viewer=None;self.events=[];self.cancel_event=threading.Event();self.worker=None;self.token=None;self.claims=set();self.finished=False

    def next_studio_turn(self, *, cancelled_initiative=False):
        """Fork playout state after generation, or after stopping generation for a scheduled opening."""
        with self.lock:
            retiring = (cancelled_initiative and self.cancel_event.is_set()
                        and self.viewer and self.viewer.startswith('ray-initiative:'))
            if not self.finished or (self.worker.is_alive() and not retiring):
                raise ValueError('TURN_BUSY')
            character = self.controller.character
            if character and self.playout_state is None:
                turn = self.token['turn_id']
                self.playout_state = character.playout_state(turn)
                self.playout_hooks = character.hooks_for(turn)
            branch = copy(self)
            branch.controller = copy(self.controller)
            branch._init_playout(type(self.fence)(), threading.RLock())
            return branch

    def begin(self,comment,viewer='preview',*,on_begin=None,on_terminal=None,followup=None):
        if not isinstance(comment,str) or not 0<len(comment.strip())<=1000 or not isinstance(viewer,str) or not 0<len(viewer)<=100:raise ValueError('INVALID_COMMENT')
        with self.lock:
            if self.worker and self.worker.is_alive():raise ValueError('TURN_BUSY')
            self.viewer=viewer
            self.playout_state = self.playout_hooks = None
            self.cancel_event=threading.Event();self.events=[];self.claims=set();self.finished=False
            revision = getattr(self.controller, 'extension_revision', None)
            if revision and viewer.startswith('twitch:'):
                from .reply_extension import ExtensionTurn
                self.controller.extension_turn = ExtensionTurn(revision)
            else:
                self.controller.extension_turn = None
            self.token=self.fence.begin(uuid.uuid4().hex);token=dict(self.token)
            if on_begin:on_begin(token)
            def emit(value):
                accepted=False
                with self.lock:
                    if self.fence.current(token) and not self.cancel_event.is_set() and len(self.events)<128:
                        self.events.append({'seq':len(self.events),'token':token,**value});accepted=True
                        if value['kind'] in ('complete','error','held'):self.finished=True
                if accepted and value['kind'] in ('complete','error','held') and on_terminal:on_terminal(value)
            def run():
                try:self.controller.run(comment,viewer,token['turn_id'],emit,self.cancel_event,**({'followup':followup} if followup else {}))
                except Exception:emit({'kind':'error','status':'failed','code':'CONVERSATION_STORAGE_FAILED','metrics':{'provider_requests':0}})
            self.worker=threading.Thread(target=run,daemon=True)
            self.worker.start()
            return token

    def poll(self,after):
        with self.lock:return {'events':self.events[after:],'finished':self.finished,'token':self.token}

    def claim(self,token,index):
        with self.lock:
            key=(token.get('turn_id'),index)
            ready=any(e['kind']=='audio' and e['index']==index and e.get('token')==token for e in self.events)
            if self.cancel_event.is_set() or not self.fence.current(token) or key in self.claims or not ready:return False
            self.controller.store.chunk_claimed(token['turn_id'],index)
            self.claims.add(key)
            return True

    def stop_initiative_tail(self):
        """Stop generating more segments while the already claimed clip keeps the floor."""
        with self.lock:
            if self.finished or not self.claims or not self.viewer.startswith('ray-initiative:'):
                return False
            last = next((event for event in reversed(self.events) if event['kind'] == 'audio'), None)
            if last and last.get('initiative_has_tail'):
                self.controller.store.cancel_turn(self.token['turn_id'])
                self.cancel_event.set()
                self.finished = True
                return True
            return False

    def cancel(self):
        with self.lock:
            if self.token and not self.cancel_event.is_set():
                self.events.append({'seq':len(self.events),'token':dict(self.token),'kind':'cancelled','code':'TURN_CANCELLED','metrics':{'provider_requests':0}})
                self.controller.store.cancel_turn(self.token['turn_id'])
            self.cancel_event.set();self.fence.cancel();self.finished=True
            character = getattr(self.controller,'character',None)
            if character:
                character.cancel(event=self.token['turn_id'] if self.token else None)

    def mark_played(self,token,*,program_latency=None):
        with self.lock:
            audio_count=sum(e['kind']=='audio' for e in self.events)
            extension = getattr(self.controller, 'extension_turn', None)
            skipped = extension.skipped if extension else set()
            if not self.fence.current(token) or not self.finished or len(self.claims)+len(skipped)!=audio_count or not any(e['kind']=='complete' for e in self.events):return False
            s=self.controller.s
            character = self.controller.character
            if extension and len(extension.completed) + len(skipped) != audio_count:
                return False
            hooks = self.playout_hooks if self.playout_state else (character.hooks_for(token['turn_id']) if character else None)
            accepted=self.controller.store.played(token['turn_id'],scope=s.mode,memory_enabled=s.memory_enabled,
                memory_ttl_days=s.memory_ttl_days,memory_capacity=s.memory_queue_size,
                memory_policy=self.controller.memory_worker.policy,memory_model=self.controller.memory_worker.model,
                memory_min_confidence=s.memory_min_confidence,relationship_enabled=s.memory_enabled and s.relationship_enabled,developer_id=s.developer_id,
                program_latency=program_latency,remember_tastes=bool(character),
                completed_chunks=extension.completed if extension else None, skipped_chunks=skipped,
                unspoken_hooks=hooks)
            audience = self.viewer.startswith('audience:')
            if accepted and not audience and s.memory_enabled and self.controller.store.memory_pending(self.viewer,s.mode):
                self.controller.memory_worker.wake()
            if accepted and self.controller.character:
                initiative = self.viewer.startswith('ray-initiative:')
                turn = token['turn_id']
                exchange = self.controller.store.followup_exchange(turn,self.viewer,s.mode) if s.character_initiative_enabled and not initiative and not audience else None
                self.controller.character.played(turn,turn,self.viewer,exchange,initiative=initiative,playout_state=self.playout_state)
                if not initiative and not audience:self.controller.memory_worker.offer_character(turn)
            return accepted
