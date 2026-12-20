"""Sentence-at-a-time speech controller, bounded queues, and local SQLite memory."""
from concurrent import futures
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
import wave
import sqlite3

from ravora.speech import utterance_word_starts
from ravora.twitch_language_hint import reply_language as clear_reply_language
from .spoken_language import (explicit_unsupported_request, fixed_reply, japanese_reply_parts,
                              normalize_voice_name, readable, RecordedReply, explicit_content_pace, supports_pace, voice_at_pace)
from ravora.providers import ProviderError, JevReaction, adapters
from .providers import GeminiText, GeminiStreamConnection
from ravora.database import Connection as closing_connection
from ravora.developer_identity import DEVELOPER_PLATFORMS, viewer_key
from ravora.memory import MemoryRepository
from ravora.memory_worker import MemoryWorker
from ravora.public_privacy import contact_details
from ravora.conversation_context import ConversationContext, sensitive
from ravora.memory_extraction import acknowledgment, banter_preference
from ravora.relationships import viewer_details_supplied
from ravora.persona import JAPANESE_QUESTION_WINDOW, asked_listener_in_japanese, japanese_question_direction
from ravora.relationships import Relationships,relationship_text,VIEWER_PLATFORMS
from ravora.viewer_recognition import name_command
from ravora.semantic_memory import SemanticMemory, speech_background
from ravora import twitch_recall, viewer_recall as viewer_recall_search
from ravora.ray_character import CharacterOpening, CharacterRuntime
from .ray_character import CharacterError, PublicDecoder, PublicOutput
from ravora.dialogue_router import DialogueRoute
from ravora.ray_memory import character_source_allowed, claim_hook, played_hooks


def host_greeting_reply(comment, reply):
    """Avoid playing the host's isolated greeting twice on the studio mix."""
    greeting = re.fullmatch(r'(今日もよろしくね|今日もよろしく|こんにちは|こんばんは|おはよう)[。！？!?、\s]*', comment.strip())
    if not greeting:
        return reply
    echo = re.match(re.escape(greeting[1]) + r'(?:[。！？!?、\s]+|$)', reply)
    if not echo:
        return reply
    answer = 'こちらこそ！' if 'よろしく' in greeting[1] else '来てくれてうれしいな。'
    return answer + reply[echo.end():]


class SentenceBuffer:
    def __init__(self,limit=240):self.text='';self.limit=limit

    def feed(self,delta,final=False):
        self.text+=delta;out=[]
        while self.text:
            cut=None
            for match in re.finditer(r'[。！？]+[」』”]*|[.!?]+["\u201d\u2019\']*(?=\s)',self.text):
                prefix=self.text[:match.end()]
                if re.search(r'\b(?:Mr|Mrs|Ms|Dr|Prof|St|vs|etc)\.$',prefix,re.I) or re.search(r'\b(?:[A-Za-z]\.){1,3}$',prefix):continue
                if match.end()<=self.limit:cut=match.end()
                break
            if cut is None and len(self.text)>self.limit:
                cut=self.text.rfind(' ',0,self.limit+1)
                if cut<self.limit//2:cut=self.limit
            if cut is None:
                if not final:break
                cut=len(self.text)
            sentence=self.text[:cut].strip();self.text=self.text[cut:].lstrip()
            if sentence:out.append(sentence)
        return out


JA_PREWRITE_MICROUSD = 200_000
JA_FOLLOWUP_MICROUSD = 68_400
# Pre-slot Japanese news bank, per slot. A finished call is settled to its measured cost
# (settle_reply), so these are actual spend plus the reservation of any call in flight.
JA_NEWS_PREP_MICROUSD = 400_000
# Short stories stop here so the deep dives, written after them, always keep the rest.
JA_NEWS_PREP_SHORT_MICROUSD = 150_000
JA_NEWS_PREP_SHORT_PURPOSES = ('ja_news_write','ja_news_review')
JA_FOLLOWUP_PURPOSES = ('ja_followup_question','ja_followup_write','ja_followup_review')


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
        with self.connect() as db:self._call_state(db,key,state,attempted=attempted,code=code)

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
            month=dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).strftime('%Y-%m')
            call=db.execute("""SELECT json_extract(p.summary,'$.ja_prewrite_slot'), json_extract(p.summary,'$.ja_prewrite_request'),json_extract(p.summary,'$.purpose') FROM provider_calls p JOIN api_usage a ON a.id=p.id WHERE p.id=?
                AND p.provider='gemini' AND p.operation IN ('generate','stream_generate') AND p.state='prepared'
                AND p.attempted=0 AND a.model='gemini-3.5-flash-lite' AND a.mode='cloud'""",(key,)).fetchone()
            if not call:raise ProviderError('INVALID_REPLY_BUDGET_RESERVATION')
            prep,=db.execute("SELECT json_extract(summary,'$.ja_news_prep_slot') FROM provider_calls WHERE id=?",(key,)).fetchone()
            if prep is not None:
                spent,=db.execute("""SELECT COALESCE(SUM(json_extract(summary,'$.reply_reserved_microusd')),0)
                    FROM provider_calls WHERE attempted=1 AND json_extract(summary,'$.ja_news_prep_slot')=?""",(prep,)).fetchone()
                if spent+reservation>JA_NEWS_PREP_MICROUSD:raise ProviderError('JA_NEWS_PREP_SLOT_LIMIT')
                if call[2] in JA_NEWS_PREP_SHORT_PURPOSES:
                    short,=db.execute("""SELECT COALESCE(SUM(json_extract(summary,'$.reply_reserved_microusd')),0)
                        FROM provider_calls WHERE attempted=1 AND json_extract(summary,'$.ja_news_prep_slot')=?
                        AND json_extract(summary,'$.purpose') IN (?,?)""",(prep,*JA_NEWS_PREP_SHORT_PURPOSES)).fetchone()
                    if short+reservation>JA_NEWS_PREP_SHORT_MICROUSD:raise ProviderError('JA_NEWS_PREP_SHORT_LIMIT')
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
            # Old attempted calls have no reservation. Carry at least two cents per call,
            # or its recorded usage with all possible attempts, whichever is larger.
            used=db.execute("""SELECT COALESCE(SUM(COALESCE(json_extract(p.summary,'$.reply_reserved_microusd'),
                MAX(20000,(CASE p.operation WHEN 'stream_generate' THEN 3 ELSE 1 END)*
                    ((3*COALESCE(a.input_tokens,0)+9)/10+(5*MAX(400,COALESCE(a.output_tokens,0)+COALESCE(a.thought_tokens,0))+1)/2)))),0)
                FROM provider_calls p JOIN api_usage a ON a.id=p.id WHERE p.provider='gemini'
                AND p.operation IN ('generate','stream_generate') AND p.attempted=1
                AND COALESCE(json_extract(p.summary,'$.reply_budget_month'),
                    strftime('%Y-%m',a.created_at,'unixepoch','+9 hours'))=?""",(month,)).fetchone()[0]
            if used+reservation>monthly_usd*1_000_000:raise ProviderError('LOCAL_MONTHLY_REPLY_LLM_LIMIT')
            db.execute("""UPDATE provider_calls SET summary=json_set(summary,'$.reply_budget_month',?,
                '$.reply_reserved_microusd',?) WHERE id=?""",(month,reservation,key))
            self._call_state(db,key,'dispatched',attempted=True)

    def settle_reply(self,key,usage):
        """Replace a finished news-bank call's reservation with its measured cost.

        Only calls tagged ja_news_prep_slot are settled; the reservation is kept beside it.
        Without complete token counts the reservation stays, which over-counts, never under."""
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
        now=time.time()
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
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

    def run(self,comment,viewer,turn_id,emit,cancel,*,followup=None):
        start=self.clock();wall_start=time.time();deadline=start+self.s.turn_timeout
        initiative=viewer.startswith('ray-initiative:')
        brief = initiative and self.initiative_audio_limit is not None
        desk = getattr(followup, 'desk_turn', None) if initiative else getattr(self, 'desk_turn', None)
        live_host = viewer == viewer_key('live-host','host')
        take = studio_take.for_turn(self.store, turn_id) if live_host else None
        character_epoch = None
        if self.character:
            with self.character.lock:
                if cancel.is_set():
                    return {}
                character_epoch = self.character.begin(turn_id,comment,initiative=initiative,viewer=viewer,opening=followup, scoped_history=bool(take))
        metrics={'clock_started_at':wall_start,'mode':self.s.mode,'first_text_ms':None,'first_sentence_ms':None,'first_audio_ready_ms':None,'reaction_ms':None,'chunks':0,'characters':0,'provider_requests':0}
        transport = getattr(self.text, 'http', None)
        series = followup if brief and getattr(followup, 'preparation', '') else None
        voice_turn = live_host and getattr(self.text, 'cohost_speech_end', None) is not None
        if (brief or voice_turn) and not series and not cancel.is_set() and isinstance(transport, GeminiStreamConnection):
            if transport.prepare_for_turn():
                metrics['gemini_preconnect_ms'] = round((self.clock() - start) * 1000, 3)
        speech = self.speech
        reversal_tail = None
        voices = self.language_voices if self.character and isinstance(self.text, GeminiText) and not initiative else None
        fallback = self.s.language[:2]
        threshold = self.s.tts_language_confidence
        public_ground = getattr(self, 'public_grounding', None) if viewer.startswith(('twitch:', 'youtube:')) else None
        ground = None
        reply=[];sentences=queue.Queue(maxsize=2);producer_error=[];worker_stop=threading.Event();aux=[];metrics_lock=threading.Lock()
        def current():return not cancel.is_set() and not worker_stop.is_set() and self.clock()<deadline
        def publish(kind,**data):
            if current():emit({'kind':kind,'clock_started_at':wall_start,'elapsed_ms':round((self.clock()-start)*1000,2),**data})
        def put(value):
            while current():
                try:sentences.put(value,timeout=.05);return
                except queue.Full:pass
        twitch_viewer = viewer.startswith('twitch:')
        viewer_reply = viewer.startswith(('twitch:', 'youtube:'))
        content_pace = explicit_content_pace(comment) if viewer_reply and voices else None
        reserved_name = getattr(self.text, "reserved_operator_name", "")
        claimed_role = twitch_viewer and twitch_viewer_role.claims_role(comment, reserved_name)

        def role_safe_text(text, language):
            if twitch_viewer and twitch_viewer_role.unsafe_speech(text, claimed=claimed_role, operator_name=reserved_name):
                if claimed_role:
                    answer = twitch_viewer_role.without_greeting_address(text, reserved_name)
                    if answer and answer != text and not twitch_viewer_role.unsafe_speech(answer, claimed=True, operator_name=reserved_name):
                        metrics['twitch_viewer_role_guard'] = 'address_removed'
                        return answer
                metrics['twitch_viewer_role_guard'] = 'neutral_reply'
                return twitch_viewer_role.neutral_greeting(language)
            return text

        memory_viewer=self.s.mode+':'+viewer
        session_mode = bool(self.s.twitch_recall_mode=='session' and getattr(self.store,'window',None) and
                            self.s.memory_enabled and viewer.startswith('twitch:'))
        binding = {}
        developer_speaker=self.store.start(turn_id,memory_viewer,comment,developer_id=self.s.developer_id,
                                           window_binding=binding if session_mode else None)
        if live_host:
            metrics['host_timing'] = {'turn_registered': time.time()}
        typed_host = False
        if live_host and voices and any(getattr(voice, 'streams_program_pcm', False) for voice in voices.values()):
            # The STT console namespaces its text submissions as text:<input id>.
            # Microphone turns have the same host identity but use a bare input id.
            with self.store.connect() as db:
                origin = db.execute('SELECT message_id FROM comment_inbox WHERE turn_id=? AND source=?',
                                    (turn_id, 'live-host')).fetchone()
            typed_host = bool(origin and re.fullmatch(r'text:[0-9a-f]{32}', origin[0]))
        if typed_host and hasattr(voices['en'], 'typed_host_reply'):
            english = copy(voices['en'])
            english.typed_host_reply = True
            voices = {**voices, 'en': english}
        ram_rows = ()
        def read_window(*, touch=False):
            if not binding:
                return ()
            return tuple(r for r in self.store.window.previous(binding['key'],binding['received'],touch=touch)
                         if r.revision==binding['revision'])
        if session_mode:
            ram_rows = read_window(touch=True)
            metrics['session_window'] = dict(hit=bool(ram_rows), input_pairs=len(ram_rows),revision=binding.get('revision'))
        if self.character:self.memory_worker.wake()
        if live_host:
            metrics['host_timing']['history_start'] = time.time()
        history_count = self.s.memory_turns
        if take:
            # Keep the opening premise available throughout a short studio recording.
            history_count = max(10, history_count) if history_count and self.s.memory_enabled else 0
        def prior(count):
            if session_mode:
                return session_window.messages(ram_rows,count)
            if take:
                return self.store.history(memory_viewer,count,turn_id=turn_id,take=take,verbatim=True)
            return self.store.history(memory_viewer,count,turn_id=turn_id)
        operator_name = getattr(self.text, 'studio_operator_name', '') if live_host else ''
        last_two = []
        if operator_name and take and history_count:
            history = self.store.history(memory_viewer, history_count, turn_id=turn_id, take=take,
                                         verbatim=True, address_replies=last_two)
        else:
            if operator_name:
                last_two = self.store.history(memory_viewer, 2, turn_id=turn_id, take=take, verbatim=True)
            history = prior(history_count)
        subject = conversation_grounding.followup_subject(comment) if not initiative else None
        board = None
        if isinstance(followup, CharacterOpening) and followup.board_question and self.character:
            previous = self.character.last_board
            if previous and previous[0] == followup.board_question:
                board = previous[1]

        def resolve_grounding(recent):
            if public_ground and public_ground.offer:
                if self.grounding_current(public_ground.offer):
                    return public_ground
                return None
            if board:
                exchange = self.store.followup_exchange(board.turn, board.owner, self.s.mode,
                                                        opening=CharacterOpening(board.topic).message)
                if exchange:
                    return conversation_grounding.Grounding(ray_words=exchange[1][:600], mode='same_board')
            if public_ground:
                return public_ground
            if not initiative and semantic_enabled and candidates and not take:
                recent, _ = speech_background(self.s, comment, True, generation_decision.get('value'),
                                              recent, [], selected=generation_decision.get('grounding_notes', ()))
            evidence = conversation_grounding.dialogue_evidence(comment, recent) if not initiative else None
            if not evidence and not recent and not take and subject == '':
                opening = self.store.opening_history(self.character, character_epoch, self.s.mode)
                return conversation_grounding.opening_evidence(opening)
            return evidence

        def grounding_current():
            if ground.offer:
                return self.grounding_current(ground.offer)
            if session_mode and ram_rows and ground.mode in ('continue', 'same_subject') and not public_ground:
                # The caller validates these exact owner-scoped rows before dispatching any speech.
                return True
            if public_ground or ground.mode in ('current_turn','unresolved_reference'):
                return True
            if (history_count > 1 and not session_mode and not take and not semantic_enabled and not ground.earlier_request
                    and (ground.mode == 'same_subject' or (ground.mode == 'continue' and subject == ''))):
                if resolve_grounding(prior(1)) == ground:
                    return True
                # More rows may have been omitted by the one-pair privacy scan.
            return resolve_grounding(prior(history_count)) == ground

        cooldown = bool(operator_name) and studio_take.address_on_cooldown(operator_name, comment, last_two)
        recent_for_route = history if self.s.memory_turns >= 4 or not self.character else prior(4)
        if not take and not (viewer_reply and recent_for_route):
            recent_for_route = recent_for_route + self.store.opening_history(self.character,character_epoch,self.s.mode)
        if live_host:
            metrics['host_timing']['route_start'] = time.time()
        route = self.character.route(character_epoch, comment, recent_for_route,
                                     initiative=initiative, viewer_reply=viewer_reply) if self.character else DialogueRoute()
        audience = viewer.startswith('audience:')
        rag = route.allow_retrieval(metrics, comment) and not audience
        if live_host:
            metrics['host_timing']['route_end'] = time.time()
        viewer_recall = (self.s.twitch_recall_mode if viewer.startswith('twitch:') and self.s.memory_enabled else 'off')
        public_recap = public_ground and public_ground.mode == 'previous_topic' and public_ground.ray_words
        use_viewer_recall = viewer_recall != 'off'
        semantic_enabled=rag and self.s.memory_enabled and self.s.semantic_memory_mode!='off' and not use_viewer_recall and not take
        memory_wait=self.clock()
        if semantic_enabled:self.memory_worker.wake()
        # A live reply uses committed memories while the remote extraction runs in the background.
        if rag and not (use_viewer_recall or semantic_enabled or self.memory_worker.live_extraction) and not self.memory_worker.wait_for(viewer,cancel=cancel):
            metrics['total_ms']=round((self.clock()-start)*1000,2)
            self.store.finish(turn_id,'','failed',metrics)
            if not cancel.is_set():emit({'kind':'error','status':'failed','code':'MEMORY_WORKER_NOT_READY','metrics':metrics})
            return metrics
        metrics['memory_wait_ms']=round((self.clock()-memory_wait)*1000,2)
        semantic_done=threading.Event();semantic_result={};generation_decision={}
        if use_viewer_recall:
            lookup = twitch_recall.candidates
            if session_mode:
                lookup = partial(viewer_recall_search.candidates,multiple=True)
            begin = self.clock()
            eligible = rag and twitch_recall.asks_for_memory(comment)
            if session_mode and rag and viewer_recall_search.COMPARISON.search(comment) and (
                    not ram_rows or viewer_recall_search.has_named_topics(comment)):
                from ravora.gemini_memory import source_block_reason
                # A comparison can refer to the two people in this very exchange.
                # Explicit recall still requires its normal verified sources.
                recent_pairs = session_window.validated(self.store,binding.get('key'),ram_rows)
                immediate_subject = viewer_subject.clarification_for(comment,session_window.messages(recent_pairs,self.s.memory_turns))
                eligible = eligible or ((not immediate_subject or viewer_recall_search.OLDER.search(comment))
                                        and not twitch_recall.asks_memory_advice(comment)
                                        and not viewer_dialogue.asks_ray_preference(comment) and not source_block_reason(comment))
            if session_mode and ram_rows and viewer_recall_search.recent_reference(comment):
                eligible = False
            if public_recap:
                eligible = False
            if eligible and subject is not None:
                # An actual named, on-air reference is separate from the listener's personal memories.
                scoped = prior(history_count) if not session_mode else session_window.messages(
                    session_window.validated(self.store, binding.get('key'), ram_rows), history_count)
                if resolve_grounding(scoped):
                    eligible = False
            candidates = lookup(self.store, viewer, comment, self.s, turn_id) if eligible else []
            recall = metrics['twitch_recall'] = dict(mode=viewer_recall, candidate_count=len(candidates),
                sqlite_ms=round((self.clock()-begin)*1000, 3) if eligible else 0, wait_ms=0,
                outcome='pending' if candidates else 'empty' if eligible else 'skipped', prompt_items=0)
            memories = []
        else:
            memories,_=self.store.conversation_memories(viewer,comment,self.s) if rag and not take else ([], 'dialogue_gate')
            candidates=self.store.episode_candidates(viewer,comment,scope=self.s.mode,
                limit=self.s.semantic_candidate_limit,max_chars=self.s.semantic_max_chars) if semantic_enabled else []
        wait_for_selection = bool(candidates) and (viewer_recall == 'jev' if use_viewer_recall else self.s.semantic_memory_mode=='jev')
        previous_message=self.store.semantic_previous_message(viewer,scope=self.s.mode,turn_id=turn_id) if candidates and not use_viewer_recall else ''
        topic_evidence = None
        taste = ()
        lead_render = None
        spec_render = None
        generation_history=history
        def prepare_context(key, *, repair=False):
            nonlocal generation_history, ram_rows, topic_evidence, taste, ground
            # Refresh before dispatch: a removed source cannot survive in the
            # adapter's context from an earlier turn.
            if use_viewer_recall:
                notes, method = [], 'twitch_' + viewer_recall
                selected = candidates[0]['memory_id'] if candidates and viewer_recall == 'sqlite' else (generation_decision.get('value') or {}).get('memory_id')
                if session_mode:
                    fresh = lookup(self.store,viewer,comment,self.s,turn_id) if candidates else []
                    notes = list(candidates) if fresh==candidates else []
                    if candidates:
                        recall['outcome'] = 'selected' if notes else 'no_longer_eligible'
                elif selected:
                    fresh = lookup(self.store, viewer, comment, self.s, turn_id)
                    notes = [note for note in fresh if note['memory_id'] == selected and note in candidates]
                    recall['outcome'] = 'selected' if notes else 'no_longer_eligible'
                recall['prompt_items'] = len(notes)
            else:
                notes,method=self.store.conversation_memories(viewer,comment,self.s,judgment=generation_decision.get('value')) if rag else ([], 'dialogue_gate')
                notes = self.store.prior_viewer_notes(notes,viewer,self.s.mode,turn_id)
            if rag and metrics['knowledge_rag'] != 'explicit_recall' and developer_speaker and isinstance(self.text,GeminiText):
                notes+=self.store.developer_banter_memory(viewer,self.s)
            if take:
                notes = studio_take.within_take(self.store, take, notes, turn_id)
                method = 'studio_take'
            if isinstance(self.text,GeminiText):
                self.text.set_retrieval_strategy(method,reaction=generation_decision.get('reaction'))
            elif hasattr(self.text,'set_retrieval_strategy'):self.text.set_retrieval_strategy(method)
            supported=hasattr(self.text,'set_memories')
            if supported:self.text.set_memories(notes)
            self.store.record_retrievals(turn_id,notes,context_prepared=supported,strategy=method,call_id=key)
            if use_viewer_recall and candidates:
                decision = generation_decision.get('value') if viewer_recall == 'jev' else {'memory_id':selected}
                if session_mode:
                    decision = {'memory_ids':[n['memory_id'] for n in notes]}
                self.store.record_semantic_retrieval(turn_id,comment,candidates,decision,used=bool(notes and supported))
            if semantic_enabled:
                self.store.record_semantic_retrieval(turn_id,comment,candidates,generation_decision.get('value'),used=generation_decision.get('value') is not None)
            context=self.store.recall_context(viewer,comment,scope=self.s.mode,developer_id=self.s.developer_id,
                limit=self.s.context_max_items,max_chars=self.s.context_max_chars,turn_id=turn_id) if not take and not session_mode and rag and self.s.memory_enabled and self.s.context_enabled else []
            pace_questions=self.s.language=='ja-JP' and not initiative
            if session_mode:
                began = time.perf_counter()
                ram_rows = session_window.validated(self.store,binding.get('key'),read_window())
                metrics['session_window'].update(sent_pairs=len(ram_rows), validate_ms=round((time.perf_counter()-began)*1000,3))
            recent=prior(history_count)
            if public_ground and public_ground.offer and not self.grounding_current(public_ground.offer):
                raise ProviderError('CONVERSATION_GROUNDING_SOURCE_REVOKED')
            generation_decision['grounding_notes'] = notes
            ground = None if use_viewer_recall and eligible else resolve_grounding(recent)
            if (not ground and not initiative and (viewer_reply or live_host) and not notes and not candidates
                    and not (use_viewer_recall and eligible)):
                ground = conversation_grounding.current_evidence(comment, recent)
            if ground:
                metrics['conversation_grounding'] = ground.mode
                if ground.offer:
                    metrics['world_topic_resume'] = ground.offer.fact.entity
                    metrics['world_topic_revision'] = ground.offer.revision
            generation_decision['recent'] = recent
            if pace_questions:
                cadence_history=recent if self.s.memory_turns>=JAPANESE_QUESTION_WINDOW else prior(JAPANESE_QUESTION_WINDOW)
                questions=[asked_listener_in_japanese(line) for role,line in cadence_history if role=='model']
                generation_decision['japanese_turn']=japanese_question_direction(questions[-JAPANESE_QUESTION_WINDOW:], comment)
            generation_history,context=speech_background(self.s,comment,bool(candidates) and not use_viewer_recall,generation_decision.get('value'),
                recent,context,selected=notes)
            own_detail = viewer_details_supplied(generation_history,context,notes)
            if take:
                generation_history = recent
                metrics['studio_take'] = {'number':take[1], 'history_replies':sum(r == 'model' for r, _ in recent)}
            elif followup is not None:
                generation_history = self.store.followup_history(followup,self.s.mode)
                context = []
            elif not (viewer_reply and recent):
                generation_history = generation_history + self.store.opening_history(self.character,character_epoch,self.s.mode)
            context_supported=hasattr(self.text,'set_context')
            if context_supported:self.text.set_context(context)
            self.store.record_context_retrievals(turn_id,context,call_id=key,prepared=context_supported)
            begin=time.monotonic()
            background=self.store.relationship_context(viewer,scope=self.s.mode,turn_id=turn_id) if not take and not audience and self.s.memory_enabled and self.s.relationship_enabled else None
            if background is not None:
                background['viewer_details_supplied'] = own_detail
            relationship_supported=hasattr(self.text,'set_relationship')
            if relationship_supported:self.text.set_relationship(background)
            metrics['relationship_lookup_ms']=round((time.monotonic()-begin)*1000,3)
            metrics['relationship_context_chars']=len(relationship_text(background)) if background else 0
            metrics['relationship_context_prepared']=bool(background and relationship_supported)
            metrics['context_tiers']=[e['tier'] for e in context];metrics['context_items']=len(context)
            metrics['memory_ids']=[m['memory_id'] for m in notes];metrics['memory_context_prepared']=supported
            metrics['memory_strategy']=method
            character_begin=time.monotonic()
            memories=self.memory_worker.character_memories(viewer,route,comment) if self.character and not audience and not take else ()
            if not current():raise ProviderError('TURN_CANCELLED')
            if repair:
                return  # Sources have been revalidated. Keep the plan and hook already claimed by this turn.
            hook=claim_hook(self.store,self.s.mode,viewer,turn_id,comment,route.unspoken_hooks) if not take and route.dialogue_policy=='SHIFT_TO_HOOK' else ''
            plan=self.character.plan(comment,memories,background,initiative=initiative,epoch=character_epoch,
                                     host_speaking=live_host or developer_speaker,hook=hook) if self.character else None
            if plan and viewer_reply:
                pace_languages = tuple(lang for lang, voice in (voices or {}).items() if supports_pace(voice))
                preference_topics = (viewer_dialogue.topics_in(comment)
                                     if viewer_dialogue.asks_ray_preference(comment) else ())
                plan = plan.for_viewer(pace_languages, preference_topics)
            dialogue_mode = ''
            disclosure, public_lines = '', ()
            labels, exchange_count = (), 0
            if session_mode and voices and plan is not None:
                disclosure, public_lines = ray_self_disclosure.disclosure(comment, recent, self.s.language[:2])
                dialogue_mode = 'self_disclosure' if disclosure else viewer_dialogue.kind(comment)
                if not dialogue_mode and viewer_dialogue.asks_choice_reason(comment, recent):
                    dialogue_mode = 'choice_reason'
                if twitch_viewer and not claimed_role and not eligible:
                    ask = viewer_subject.clarification_for(comment, recent)
                    confirmation = viewer_subject.confirmation_answer(comment, recent) if not ask else None
                    subject_lines = (viewer_subject.QUESTIONS[ask] if ask else
                                     confirmation or viewer_subject.viewer_selection(comment,recent))
                    if confirmation:
                        if viewer_subject.self_confirmation(comment):
                            subject = 'viewer'
                        elif viewer_subject.ray_confirmation(comment):
                            subject = 'ray'
                        else:
                            subject = 'other'
                        generation_decision['confirmed_subject'] = subject
                    if subject_lines:
                        target = clear_reply_language(comment) or ('ja' if re.search(r'[ぁ-龯]',comment) else 'en')
                        disclosure, dialogue_mode = '', ''
                        public_lines = (subject_lines[target],)
                        generation_decision['public_line'] = public_lines[0]
                        generation_decision['public_language'] = target
                if not public_lines:
                    public_lines = viewer_dialogue.capability_choices(dialogue_mode, comment, recent, self.s.language[:2])
                if dialogue_mode in ('day','shift','story','joke','wish','recap') and ram_rows and self.s.memory_turns:
                    topic_evidence = viewer_dialogue.session_topics(self.store, binding, turn_id)
                    labels, exchange_count = topic_evidence
            if typed_host and plan and self.s.language.startswith('ja'):
                from ravora import host_text
                anchor = host_text.anchored_history(comment, recent)
                line = host_text.character_answer(comment, recent)
                if line:
                    generation_decision['public_line'] = host_text.first_sentence(line) if host_text.single_sentence(comment) else line
                if anchor:
                    generation_history = anchor
                    generation_decision['host_anchor'] = anchor
                generation_decision['host_direction'] = host_text.direction(comment, anchor)
                metrics['host_answer'] = dict(authored=bool(line), anchor_pairs=len(anchor)//2)
            if (plan and self.s.memory_enabled and viewer.startswith(('twitch:','youtube:')) and not disclosure
                    and not (session_mode and eligible)):
                taste = spoken_taste.recall(self.store,self.s.mode,comment,recent)
            if isinstance(self.text,GeminiText):
                self.text.grounded_choices = (public_lines or viewer_dialogue.grounded_choices(
                    dialogue_mode, comment, recent, labels, self.s.language[:2])
                    if session_mode and voices and plan is not None else ())
                if public_lines and not eligible:
                    # Both sources above accept whole authored questions. An entirely
                    # Japanese question such as たとえば？ also identifies its language.
                    language = clear_reply_language(comment)
                    if not language and re.fullmatch(r'[ぁ-ゖァ-ヺ一-龯々ー、。？！?! 　]+', comment) and re.search(r'[ぁ-ゖ]', comment):
                        language = 'ja'
                    if language == self.s.language[:2]:
                        generation_decision['public_line'] = random.choice(public_lines)
            if dialogue_mode:
                instruction = disclosure or viewer_dialogue.direction(dialogue_mode, labels, exchange_count, viewer_dialogue.topics_in(comment), self.s.language[:2])
                if dialogue_mode == 'wish' and len(recent) >= 2 and viewer_dialogue.kind(recent[-2][1]) == 'wish':
                    instruction = 'Continue the concrete wish in your immediately previous answer; give one specific first step.'
                plan = viewer_dialogue.apply_plan(plan, dialogue_mode, instruction)
                metrics['viewer_dialogue'] = dict(mode=dialogue_mode, topics=labels)
            if taste:
                if isinstance(self.text,GeminiText):
                    self.text.grounded_choices = ()
                plan = replace(plan,delivery=(plan.delivery+' '+spoken_taste.direction(taste,comment)).strip(),has_spoken_taste=True)
            if (plan and session_mode and voices and not eligible and not disclosure
                    and spoken_taste.choice_with_reason(comment)):
                generation_decision['choice_lead'] = True
                if isinstance(self.text,GeminiText):
                    self.text.grounded_choices = ()
                plan = replace(plan, delivery=(plan.delivery + ' Lead with the selected option and one short reason '
                               'in a single short sentence. End that sentence before any optional aside or question.').strip())
            if (taste and plan and session_mode and voices and self.program_pcm and not initiative
                    and isinstance(self.text,GeminiText) and self.s.language.startswith('ja')
                    and getattr(voices['ja'],'local',False) and (voices['ja'].voice == 'ja-JP-Aivis-Kanon-Normal'
                         or getattr(voices['ja'], 'studio_02', False))):
                lead = spoken_taste.predictable_lead(comment,taste)
                if lead:
                    generation_decision['known_lead'] = lead
                    ask_back = not any(asked_listener_in_japanese(line) for role,line in recent[-4:] if role=='model')
                    self.text.grounded_choices = spoken_taste.known_reply_options(comment,lead,ask_back)
                    plan = replace(plan,delivery=plan.delivery + ' Start with this exact spoken text: ' + lead)
            if hasattr(self.text,'set_character_plan'):self.text.set_character_plan(plan)
            generation_decision['character_plan']=plan
            self.memory_worker.character_referenced(memories)
            metrics['character_prepare_ms']=round((time.monotonic()-character_begin)*1000,3)
        models={'gemini':self.s.gemini_model,'jev':self.s.jev_model,'tts':getattr(self.speech,'voice',self.s.voice)} if self.s.mode=='cloud' else {'gemini':'english-fixture','jev':'fixture-reaction','tts':'flite-slt'}
        publish('request_prepared',comment_characters=len(comment),history_turns=len(history)//2,memory_items=len(memories),mode=self.s.mode)
        if self.s.mode=='cloud' and not self.s.api_enabled:
            for provider,operation in ([('gemini','generate')] if initiative else [('gemini','generate'),('jev','reaction')]):
                key=self.store.prepare_call(turn_id,provider,operation,{'comment_characters':len(comment),'history_turns':len(history)//2},model=models[provider],mode=self.s.mode)
                if provider=='gemini':prepare_context(key)
                self.store.call_state(key,'held',code='API_DISABLED')
            metrics['total_ms']=round((self.clock()-start)*1000,2)
            self.store.finish(turn_id,'','held',metrics)
            if not cancel.is_set():emit({'kind':'held','status':'held','code':'API_DISABLED','metrics':metrics})
            return metrics

        def prepared(provider,operation,summary,*,voice=None):
            adapter = speech if voice is None else voice
            local = provider == 'tts' and getattr(adapter, 'local', False)
            model = getattr(adapter, 'voice', models['tts']) if provider == 'tts' else models[provider]
            key=self.store.prepare_call(turn_id,provider,operation,summary,model=model,mode='local' if local else self.s.mode)
            publish('call_prepared',call_id=key,provider=provider,operation=operation)
            return key
        def dispatch(key,provider,*,repair=False,voice=None):
            adapter = speech if voice is None else voice
            if not current():self.store.call_state(key,'cancelled_before_send');return False
            if provider=='gemini':
                if typed_host:
                    metrics.setdefault('host_timing', {})['context_start'] = time.time()
                prepare_context(key,repair=repair)
                if typed_host:
                    metrics['host_timing']['context_end'] = time.time()
                if not repair and 'public_line' in generation_decision:
                    self.store.call_state(key, 'held', code='AUTHORED_PUBLIC_REPLY')
                    publish('call_held',call_id=key,provider=provider,code='AUTHORED_PUBLIC_REPLY')
                    return True
            local = provider == 'tts' and getattr(adapter, 'local', False)
            remote = self.s.mode == 'cloud' and not local
            if provider=='gemini' and remote and self.s.monthly_reply_llm_usd:
                return True  # GeminiText supplies the assembled payload size immediately before send.
            if provider=='jev' and remote and self.store.scheduled_budget:
                self.store.dispatch_scheduled_reaction(key)
            else:
                self.store.call_state(key,'dispatched' if remote or local else 'simulated',attempted=remote or local)
            if remote:
                with metrics_lock:metrics['provider_requests']+=1
            publish('call_dispatched' if remote or local else 'call_simulated',call_id=key,provider=provider)
            return True
        def received(key,provider):
            self.store.call_state(key,'response_received');publish('call_response_received',call_id=key,provider=provider)
        def accepted(key,provider):
            state='accepted' if current() else 'discarded_after_cancel'
            self.store.call_state(key,state);publish('call_'+state,call_id=key,provider=provider)
        def failed(key,provider,exc,*,voice=None):
            code=str(exc) if isinstance(exc,ProviderError) else 'PROVIDER_STAGE_FAILED'
            uncertain='CONNECTION_FAILED' in code or 'DEADLINE' in code or 'STREAM_INTERRUPTED' in code
            state='outcome_unknown' if uncertain else 'failed'
            adapter={'gemini':self.text,'jev':self.reaction,'tts':voice if voice is not None else speech}[provider]
            self.store.call_usage(key,getattr(adapter,'usage',{}))
            self.store.call_state(key,state,code=code);publish('call_failed',call_id=key,provider=provider,code=code,state=state)
            return code

        extension = getattr(self, 'extension_turn', None) if self.s.api_enabled and voices and not claimed_role and not desk else None
        if twitch_viewer:
            from ravora.twitch_banter import mode_for
            viewer_tone = mode_for(comment)
            metrics['twitch_delivery_mode'] = viewer_tone
            if viewer_tone in ('stop','plain','care','name'):
                extension = None
        original_pieces = []

        def inquiry_call(offer, purpose, generate, *, valid=None):
            if valid is None:
                valid = lambda: self.grounding_current(offer)
            if not current() or not valid():
                return False
            job = prepared('gemini','generate',{'purpose':purpose})
            sent = False
            def book(size, limit):
                nonlocal sent
                if not current() or not valid():
                    raise ProviderError('TURN_CANCELLED')
                if self.s.mode=='cloud' and self.s.monthly_reply_llm_usd:
                    self.store.dispatch_budgeted_reply(job,size,limit,1,self.s.monthly_reply_llm_usd)
                else:
                    self.store.call_state(job,'dispatched' if self.s.mode=='cloud' else 'simulated',attempted=self.s.mode=='cloud')
                if self.s.mode=='cloud':
                    with metrics_lock:
                        metrics['provider_requests']+=1
                sent = True
            try:
                value, usage = generate(book)
                self.store.call_usage(job,usage)
                received(job,'gemini')
                accepted(job,'gemini')
                return value if current() and valid() else None
            except Exception as exc:
                # No generated text may be aired on an inconclusive review.
                code = str(exc) if isinstance(exc,ProviderError) else 'TOPIC_REVIEW_UNAVAILABLE'
                if sent:
                    state = 'failed' if code.startswith('PROVIDER_HTTP_') else 'outcome_unknown'
                else:
                    state = 'cancelled_before_send' if code=='TURN_CANCELLED' else 'held'
                self.store.call_state(job,state,code=code)
                return False

        def finish_with_extension():
            from . import reply_extension
            if not extension or producer_error or not original_pieces or not current() or (ground and ground.bounded(comment)):
                return
            original = ' '.join(original_pieces)
            if viewer_subject.asked_subject(original) or generation_decision.get('pace_only'):
                return
            subject = generation_decision.get('confirmed_subject')
            language = metrics.get('tts_route', {}).get('language', fallback)
            report = metrics['extension'] = {'original':original, 'base_chunks':len(original_pieces),
                                             'decision':None, 'outcome':'waiting_for_audio'}
            extension.base_count = len(original_pieces)
            # The confirmation is already queued. Start the optional text while
            # its TTS renders. The media floor still admits only on-time audio.
            while not subject and current() and not extension.audible.wait(.05):
                if extension.skip_reason():
                    report['outcome'] = 'new_input'
                    return
            if not current() or extension.skip_reason():
                report['outcome'] = 'cancelled'
                return
            recent = generation_decision.get('recent', history)[-2 if subject else -6:]
            if (ram_rows and session_window.validated(self.store,binding['key'],ram_rows)!=ram_rows
                    or self.reply_playable and not self.reply_playable()
                    or sensitive(comment) or sensitive(original)):
                report['outcome'] = 'source_unavailable'
                return
            ctx = dict(language=language, viewer_comment=comment, original=original,
                       history=[(role,line) for role,line in recent if not sensitive(line)])
            if ground:
                if not grounding_current():
                    report['outcome'] = 'source_unavailable'
                    return
                ctx['conversation_evidence'] = ground.data()
            if viewer_reply:
                ctx['viewer_reply'] = True
            if 'voice_delivery' in metrics:
                ctx['voice_delivery'] = dict(metrics['voice_delivery'])
            if subject:
                if len(ctx['history']) != 2:
                    report['outcome'] = 'source_unavailable'
                    return
                ctx['resolved_subject'] = subject
            purpose = 'subject_confirmation_extension' if subject else 'public_reply_extension'
            key = prepared('gemini','generate',{'purpose':purpose,'base_chunks':len(original_pieces)})
            sent = False
            def book(size, limit):
                nonlocal sent
                if not current() or extension.skip_reason():
                    raise ProviderError('TURN_CANCELLED')
                if self.s.monthly_reply_llm_usd:
                    self.store.dispatch_budgeted_reply(key,size,limit,1,self.s.monthly_reply_llm_usd)
                else:
                    self.store.call_state(key,'dispatched',attempted=True)
                sent = True
                report['dispatch_after_onset_ms'] = (round((time.monotonic()-extension.at)*1000,2)
                                                     if extension.at is not None else None)
                with metrics_lock:
                    metrics['provider_requests'] += 1
            try:
                chunks = reply_extension.review(self.text,self.store,key,self.s,ctx,book,
                                                twitch_viewer=twitch_viewer)
                # Record the verdict even if the media deadline closed the turn
                # before the HTTP response. It may never reserve or revive audio.
                with self.store.connect() as db:
                    db.execute("UPDATE provider_calls SET summary=json_set(summary,'$.editor_decision',?) WHERE id=?",
                               ('null' if chunks is None else 'json',key))
                self.store.call_state(key,'accepted')
                report['decision'] = 'null' if chunks is None else 'json'
                if chunks is None:
                    report['outcome'] = 'complete'
                    return
                report['proposed'] = chunks
                if not current() or extension.skip_reason() or self.reply_playable and not self.reply_playable():
                    report['outcome'] = 'source_changed'
                    return
                if (subject or (ground and ram_rows)) and session_window.validated(self.store,binding['key'],ram_rows) != ram_rows:
                    report['outcome'] = 'source_changed'
                    return
                room = self.s.max_chunks - len(original_pieces)
                lines = reply_extension.validated(chunks,original,language,self.s.max_reply_chars-len(original),
                                                  min(1, room) if subject else room, confirmation=bool(subject))
                if ground:
                    lines = [line for line in lines if ground.check(line.speech, language, comment) == line.speech]
                    if not grounding_current():
                        lines = []
                if subject:
                    lines = [line for line in lines
                             if not viewer_subject.asked_subject(line.speech)
                             and len(SentenceBuffer(limit=len(line.speech)).feed(line.speech,final=True)) == 1]
                if twitch_viewer:
                    from ravora.twitch_banter import echoed_heckle_reply
                    lines = [line for line in lines if echoed_heckle_reply(comment, line.speech, language) == line.speech]
                if cooldown:
                    lines = [replace(line, speech=studio_take.without_address(line.speech, operator_name)) for line in lines]
                if twitch_viewer and twitch_viewer_role.unsafe_speech(
                        ' '.join(line.speech for line in lines), claimed=False):
                    lines = []
                    metrics['twitch_viewer_role_guard'] = 'dropped_extension'
                report['outcome'] = 'reserved' if lines else 'validation_hold'
                for line in lines:
                    publish('character_action',**line.action())
                    put(line)
            except Exception as exc:
                code = str(exc) if isinstance(exc,(ProviderError, CharacterError)) else type(exc).__name__
                self.store.call_state(key,'outcome_unknown' if sent and ('CONNECTION' in code or 'TIMEOUT' in code) else 'failed' if sent else 'held',code=code)
                report.update(outcome='error',code=code)

        def generate():
            nonlocal speech, lead_render, spec_render
            if live_host:
                metrics['host_timing']['generate_enter'] = time.time()
            buffer=SentenceBuffer(self.s.sentence_chars);characters=0;key=None;got_response=False

            def select_fixed(action, target, *, verify_memory=False):
                nonlocal speech
                text, recorded_voice = fixed_reply(action, target, speech)
                output = PublicOutput(text)
                if verify_memory:
                    checked = checked_memory_output(output, target)
                    if checked is not output:
                        return checked
                speech = recorded_voice
                metrics['speech_language_guard'].update(outcome=action, recorded=isinstance(speech, RecordedReply))
                return output

            try:
                if desk:
                    def ask(prompt, data, schema):
                        review = data.get('action') == 'tier_review'
                        tokens = 1200 if desk.cue.kind == 'tier' else 512
                        return inquiry_call(None, 'desk_' + data['action'],
                            lambda book: self.text.inquiry_request(prompt, data, schema, tokens, .25 if review else .65, book, compact=True),
                            valid=lambda: self.reply_playable is None or self.reply_playable())

                    cloud = self.s.mode == 'cloud' and self.s.api_enabled and self.s.monthly_reply_llm_usd
                    metrics['desk'] = {}
                    for output in desk.outputs(ask if cloud else None, metrics['desk'], max_chunks=self.s.max_chunks):
                        if initiative:
                            metrics['initiative_lines_selected'] = desk.chunks
                        if not current():
                            return
                        if metrics['first_sentence_ms'] is None:
                            metrics['first_text_ms'] = metrics['first_sentence_ms'] = round((self.clock()-start)*1000,2)
                        publish('character_action', **output.action())
                        put(output)
                    return
                if series:
                    metrics['conversation_series'] = dict(preparation=series.preparation, parent=series.parent,
                        depth=series.depth, question=series.question, next_question=series.next_question,
                        listener_card=series.listener_card, observations=series.observations, stance=series.stance,
                        source=series.offer.fact.citation if series.offer else None)
                    if getattr(series,'article_url',''):
                        metrics['conversation_series']['article'] = series.article_citation
                    metrics['initiative_lines_selected'] = len(series.lines)
                    for line in series.lines:
                        if not current():return
                        output = PublicOutput(line)
                        publish('character_action',**output.action())
                        put(output)
                    return
                if public_recap:
                    # Repeat only a completed public utterance from this program's playout ledger.
                    metrics['conversation_grounding'] = 'previous_topic'
                    metrics['first_sentence_ms'] = metrics['public_output_ready_ms'] = round((self.clock()-start)*1000,2)
                    sentence = PublicOutput(public_recap)
                    publish('character_action',**sentence.action())
                    put(sentence)
                    return
                if voices and explicit_unsupported_request(comment):
                    if not current():return
                    speech = voices[fallback]
                    metrics['tts_route'] = {'input_language':'und', 'confidence':None, 'threshold':threshold,
                                            'fallback_language':fallback, 'language':fallback, 'voice':speech.voice,
                                            'decision':'explicit_unsupported_request'}
                    metrics['speech_language_guard'] = {'language':fallback,'action':'available'}
                    sentence = select_fixed('available', fallback)
                    metrics['first_sentence_ms'] = metrics['public_output_ready_ms'] = round((self.clock()-start)*1000,2)
                    publish('character_action',**sentence.action())
                    put(sentence)
                    return
                if wait_for_selection:
                    wait_started=time.monotonic();deadline_at=wait_started+self.s.semantic_wait_ms/1000
                    semantic_done.wait(self.s.semantic_wait_ms/1000)
                    if semantic_result.get('ready_at',float('inf'))<=deadline_at:
                        generation_decision.update(value=semantic_result['value'],reaction=semantic_result['reaction'])
                    metrics['semantic_wait_ms']=round((time.monotonic()-wait_started)*1000,3)
                    if use_viewer_recall:
                        recall['wait_ms'] = metrics['semantic_wait_ms']
                        value = generation_decision.get('value') or {}
                        if value.get('reference') == 'unavailable' or (not value and semantic_done.is_set() and not semantic_result):
                            recall['outcome'] = 'unavailable'
                        else:
                            recall['outcome'] = 'abstained' if value else 'deadline'

                key=prepared('gemini','generate',{'comment_characters':len(comment),'history_turns':len(history)//2})
                if not dispatch(key,'gemini'):return
                speaker={'developer_speaker':developer_speaker} if isinstance(self.text,GeminiText) else {}
                if ground and isinstance(self.text, GeminiText):
                    speaker['grounding'] = ground
                if twitch_viewer and isinstance(self.text, GeminiText):
                    speaker['unverified_twitch_viewer'] = True
                cue = getattr(self, 'on_air_cue', None)
                if (cue and isinstance(self.text, GeminiText) and (twitch_viewer or live_host)
                        and not take and not (use_viewer_recall and eligible) and time.monotonic() < cue.until
                        and not (ground and (ground.offer or ground.mode == 'previous_topic'))):
                    speaker['on_air_cue'] = cue
                    metrics['on_air_context'] = {'lines': len(cue.lines), 'moves': len(cue.moves),
                                                 'action': cue.action}
                if isinstance(self.text,GeminiText) and 'japanese_turn' in generation_decision:
                    speaker['japanese_turn']=generation_decision['japanese_turn']
                if isinstance(followup,CharacterOpening) and followup.board_question and isinstance(self.text,GeminiText):
                    speaker['what_if_topic'] = followup.board_question
                if brief and isinstance(self.text,GeminiText):
                    speaker['brief_opening'] = True
                    if isinstance(followup,CharacterOpening):
                        if offer := getattr(followup, 'offer', None):
                            speaker['world_offer'] = offer
                        if followup.monologue_style:
                            speaker['monologue_style'] = followup.monologue_style
                        if followup.recent_openings:
                            speaker['recent_openings'] = followup.recent_openings
                    if getattr(followup,'greeting',False):
                        speaker['greet_room'] = True
                if isinstance(self.text,GeminiText) and live_host:
                    speaker['live_host']=True
                    if cooldown:
                        speaker['omit_host_address'] = True
                if typed_host:
                    speaker['short_host'] = True
                    self.text.prompt += (
                        '\nFor a Japanese reply to the co-host, sentence one is your answer in 6–12 characters '
                        'including its final punctuation. For a longer English reply, open with a short, '
                        'standalone sentence or clause ending in punctuation. For a yes/no question, immediately state your position. '
                        'The host submitted text; you received no audio for this message. '
                        'Do not echo the question. ' + generation_decision.get('host_direction', '')
                    )
                if self.s.mode=='cloud' and self.s.monthly_reply_llm_usd:
                    if not isinstance(self.text,GeminiText):raise ProviderError('REPLY_LLM_BUDGET_MODEL_NOT_PRICED')
                    def before_send(size,output,attempts):
                        if not current():raise ProviderError('TURN_CANCELLED')
                        if typed_host:
                            metrics['host_timing']['budget_start'] = time.time()
                        self.store.dispatch_budgeted_reply(key,size,output,attempts,self.s.monthly_reply_llm_usd)
                        if typed_host:
                            metrics['host_timing']['budget_end'] = time.time()
                        with metrics_lock:metrics['provider_requests']+=1
                        publish('call_dispatched',call_id=key,provider='gemini')
                    speaker['before_send']=before_send
                if voices:
                    speaker['language_route'] = (fallback, threshold)
                    pinned_language = clear_reply_language(comment)
                    if pinned_language:
                        speaker['reply_language'] = pinned_language
                    if ('Kokoro' in voices['en'].voice and
                            re.search(r'\b(?:tts|voice|engine|qwen[\d.]*|kokoro)\b|音声(?:合成|モデル)', comment, re.I)):
                        speaker['english_voice_fact'] = True
                plan=generation_decision.get('character_plan')
                decoder=PublicDecoder(structured=bool(getattr(self.text.stream,'ray_public_output',False)),buffer=buffer,plan=plan,limit=self.s.max_reply_chars,language_routing=bool(voices), expand_wire=getattr(self.text,'expand_studio_output',None)) if self.character else None
                pending = None
                call_timing = None
                def enqueue(sentence):
                    nonlocal pending, speech
                    if call_timing is not None and isinstance(sentence, PublicOutput) and decoder.structured:
                        call_timing.setdefault('validated_speech_ms', round((self.clock() - start) * 1000, 3))
                    if speaker.get('world_offer'):
                        from ravora.topic_inquiry import breath_groups, from_fact
                        offer = speaker['world_offer']
                        if not self.grounding_current(offer) or not isinstance(sentence, PublicOutput):
                            metrics['initiative_hold'] = 'WORLD_TOPIC_UNAVAILABLE'
                            return
                        focus = sentence.speech
                        inquiry = from_fact(offer.fact)
                        if focus not in inquiry.questions():
                            metrics['initiative_hold'] = 'WORLD_TOPIC_ABSTAINED'
                            return
                        lang = self.s.language[:2]
                        capacity = min(6, self.s.max_chunks)
                        metrics['world_topic_choice'] = focus
                        account = inquiry_call(offer, 'topic_composition', lambda book:
                            self.text.write_inquiry(offer,focus,lang,capacity,book))
                        if not account:
                            metrics['initiative_hold'] = 'WORLD_TOPIC_NO_ACCOUNT'
                            return
                        parts = [p for role in ('noticed','checked','perspective') for p in account[role]]
                        parts = breath_groups(parts,lang,self.s.max_chunks)
                        if not parts:
                            metrics['initiative_hold'] = 'WORLD_TOPIC_INCOMPLETE_WORDING'
                            return
                        wording = ('' if lang=='ja' else ' ').join(parts)
                        if len(wording)>self.s.max_reply_chars:
                            metrics['initiative_hold'] = 'WORLD_TOPIC_INCOMPLETE_WORDING'
                            return
                        metrics['world_topic_review'] = bool(inquiry_call(offer,'topic_thought_check',lambda book:
                            self.text.review_topic_thought(offer,wording,lang,book,focus=focus)))
                        if not metrics['world_topic_review']:
                            metrics['initiative_hold'] = 'WORLD_TOPIC_THOUGHT_UNVERIFIED'
                            return
                        metrics['world_topic_inquiry'] = dict(focus=focus,source=offer.fact.citation,
                                                              observation=inquiry.inspect(focus),parts=parts,
                                                              checked=account['checked'],perspective=account['perspective'])
                        metrics['world_topic_reflection'] = wording
                        sentence = replace(sentence, speech=wording)
                    if (brief and ground and isinstance(sentence,PublicOutput)
                            and ground.repeats_board(sentence.speech)):
                        metrics['initiative_hold'] = 'BOARD_OPENING_DUPLICATE'
                        return
                    if session_mode and eligible and recall.get('clarified'):
                        return
                    if metrics['first_sentence_ms'] is None:
                        metrics['first_sentence_ms']=round((self.clock()-start)*1000,2)
                    if not isinstance(sentence,PublicOutput):
                        line = checked_memory_output(sentence, fallback)
                        if line is not None:
                            put(role_safe_text(line, fallback))
                        return
                    metrics.setdefault('public_output_ready_ms',round((self.clock()-start)*1000,2))
                    if voices:
                        detected, confidence = decoder.language_result
                        use_model = detected in voices and confidence >= threshold
                        language = pinned_language or (detected if use_model else fallback)
                        speech = voices[language]
                        if typed_host and language == 'ja' and hasattr(speech, 'viewer_reply'):
                            speech = copy(speech)
                            speech.viewer_reply = True
                        metrics['tts_route'] = {'input_language': detected, 'confidence': confidence,
                                                'threshold': threshold, 'fallback_language': fallback,
                                                'language': language, 'voice': speech.voice,
                                                'decision': 'local_clear' if pinned_language else ('model' if use_model else 'fallback')}
                    target = language if voices else fallback
                    if not (voices and decoder.unsupported_language_requested):
                        sentence = checked_memory_output(sentence, target)
                        if sentence is None:
                            return
                    if twitch_viewer and not claimed_role:
                        from ravora.twitch_banter import echoed_heckle_reply
                        wording = echoed_heckle_reply(comment, sentence.speech, target)
                        if wording != sentence.speech:
                            if re.search(r'(?:^|[。！？!?]\s*)それ[、,\s]*もう', sentence.speech):
                                metrics['twitch_template_removed'] = True
                            else:
                                metrics['twitch_heckle_echo_replaced'] = True
                            sentence = replace(sentence, speech=wording)
                    if voices or (initiative and getattr(speech, 'local', False)):
                        if voices and decoder.unsupported_language_requested:
                            pending = ('available', target)
                            return
                        if voices:
                            sentence = normalize_name(sentence, target)
                        if not readable(sentence.speech, target):
                            if speaker.get('world_offer'):
                                metrics['initiative_hold'] = 'WORLD_TOPIC_LANGUAGE'
                                return
                            pending = ('repair', target)
                            return
                    requested_pace = content_pace or decoder.requested_pace
                    if voices and requested_pace and not viewer_subject.asked_subject(sentence.speech):
                        sentence = apply_pace(sentence, requested_pace, target)
                        if not requested_pace.endswith('_and_answer'):
                            emit_speech(sentence)
                            return
                    if twitch_viewer and viewer_subject.asked_subject(sentence.speech):
                        emit_speech(sentence)
                        return
                    if (voices and decoder.structured and not initiative and not (ground and ground.bounded(comment)) and not (session_mode and eligible)
                            and (not twitch_viewer or viewer_tone == 'chat')
                            and viewer.startswith(('twitch:','youtube:')) and not isinstance(speech,RecordedReply)):
                        question = viewer_dialogue.reciprocal_question(comment,sentence.speech,target,generation_decision['recent'])
                        if question:
                            joiner = (' ' if target=='en' else '') if sentence.speech.endswith(tuple('.!?。！？')) else ('。' if target=='ja' else '. ')
                            wording = sentence.speech+joiner+question
                            if len(wording)<=self.s.max_reply_chars:
                                sentence = PublicOutput(wording,sentence.expression,sentence.motion)
                                metrics['reciprocal_question_added'] = True
                    if typed_host and target == 'ja':
                        from ravora import host_text
                        if host_text.single_sentence(comment):
                            sentence = PublicOutput(host_text.first_sentence(sentence.speech), sentence.expression, sentence.motion)
                    emit_speech(sentence)

                def apply_pace(sentence, request, language):
                    nonlocal speech
                    if not request or not current() or isinstance(speech, RecordedReply):
                        return sentence
                    pace = request.removesuffix('_and_answer')
                    supported = supports_pace(speech, pace)
                    if supported:
                        speech = voice_at_pace(speech, pace)
                    metrics['voice_delivery'] = dict(requested=pace, supported=supported, applied=False, voice=speech.voice)
                    if not request.endswith('_and_answer'):
                        generation_decision['pace_only'] = True
                        if supported:
                            wording = 'この速さはどうかな？' if language == 'ja' else 'How does this pace sound?'
                        else:
                            wording = '速さは今のままだよ。短く話すね。' if language == 'ja' else "My speed is fixed. I can keep it short."
                        return replace(sentence, speech=wording)
                    if not supported:
                        limitation = '速さは今のままだよ。' if language == 'ja' else 'My speed is fixed. '
                        if len(limitation + sentence.speech) <= self.s.max_reply_chars:
                            return replace(sentence, speech=limitation + sentence.speech)
                    return sentence

                def normalize_name(sentence, target):
                    text = normalize_voice_name(sentence.speech, target)
                    if text == sentence.speech:
                        return sentence
                    metrics['tts_name_normalized'] = True
                    return PublicOutput(text, sentence.expression, sentence.motion)

                def checked_memory_output(sentence, language):
                    nonlocal speech
                    if ground:
                        if not grounding_current():
                            raise ProviderError('CONVERSATION_GROUNDING_SOURCE_REVOKED')
                        original = sentence.speech if isinstance(sentence, PublicOutput) else sentence
                        wording = ground.check(original, language, comment)
                        if wording != original:
                            metrics['conversation_grounding_repaired'] = True
                            sentence = replace(sentence, speech=wording) if isinstance(sentence, PublicOutput) else wording
                    if 'host_anchor' in generation_decision:
                        from ravora import host_text
                        if host_text.anchored_history(comment, prior(history_count)) != generation_decision['host_anchor']:
                            raise ProviderError('HOST_CONTEXT_SOURCE_REVOKED')
                    if taste and spoken_taste.recall(self.store,self.s.mode,comment,generation_decision['recent']) != taste:
                        raise ProviderError('CHARACTER_MEMORY_SOURCE_REVOKED')
                    if session_mode and ram_rows:
                        live_rows = read_window()
                        if not all(r in live_rows for r in ram_rows) or session_window.validated(self.store,binding['key'],ram_rows)!=ram_rows:
                            raise ProviderError('VIEWER_MEMORY_SOURCE_REVOKED')
                    if topic_evidence is not None and viewer_dialogue.session_topics(self.store, binding, turn_id) != topic_evidence:
                        raise ProviderError('VIEWER_MEMORY_SOURCE_REVOKED')
                    if session_mode and eligible:
                        began = time.monotonic()
                        answered = semantic_done.wait(.020)
                        recall['verify_wait_ms'] = round((time.monotonic()-began)*1000,3)
                        decision = semantic_result.get('value') or {}
                        ids = [n['memory_id'] for n in candidates]
                        if len(ids)>1:
                            confirmed = decision.get('reference')=='combined' and decision.get('memory_ids')==ids
                        elif ids:
                            confirmed = decision.get('memory_id')==ids[0]
                        else:
                            confirmed = decision.get('reference')=='none'
                        if not answered or decision.get('reference') in (None, 'unavailable') or metrics.get('memory_ids') != ids:
                            raise ProviderError('VIEWER_MEMORY_REPLY_HELD')
                        fresh = lookup(self.store,viewer,comment,self.s,turn_id) if ids else []
                        if not all(n in fresh for n in candidates):
                            raise ProviderError('VIEWER_MEMORY_SOURCE_REVOKED')
                        if recall.get('clarified'):
                            return None
                        if not confirmed or (not ids and not ram_rows):
                            reference = decision.get('reference')
                            reason = {'none': 'no_supporting_report', 'uncertain': 'low_confidence'}.get(reference, 'different_evidence')
                            kind = viewer_recall_search.clarification_kind(comment)
                            line, speech = fixed_reply(kind, language, speech)
                            recall.update(clarified=True, clarification_reason=reason,
                                          clarification_kind=kind, recorded=isinstance(speech, RecordedReply))
                            return PublicOutput(line) if isinstance(sentence, PublicOutput) else line
                    if taste and isinstance(sentence,PublicOutput):
                        name = spoken_taste.name_only(comment,taste,language)
                        wording = name or spoken_taste.reason_reply(comment,sentence.speech)
                        if wording != sentence.speech:
                            return PublicOutput(wording,sentence.expression,sentence.motion)
                    return sentence

                def emit_speech(sentence):
                    nonlocal characters, reversal_tail
                    language = metrics.get('tts_route', {}).get('language', fallback)
                    if live_host and language == 'ja' and not take and not characters and not isinstance(speech, RecordedReply):
                        answer = host_greeting_reply(comment, sentence.speech)
                        if answer != sentence.speech:
                            metrics['host_greeting_echo_removed'] = True
                            sentence = replace(sentence, speech=answer)
                    direction = getattr(self.text, 'cohost_direction', None) if live_host else None
                    if direction:
                        if direction.affect and 'host_acoustics_quality' not in metrics:
                            # Persist only lightweight acoustic status/quality in normal turn metrics;
                            # temporary features/estimates stay within the turn.
                            metrics['host_acoustics_quality'] = direction.affect.get('quality', 'ready')
                        if metrics.get('cohost_guard'):
                            return
                        verdict = getattr(self.text, 'cohost_verdict', None)
                        if not characters and verdict:
                            direction = self.text.cohost_owner.resolve(direction, verdict)
                            self.text.cohost_direction = direction
                        if direction.reaction in ('stop','resume') and direction.variant in 'DEF':
                            if characters:
                                return
                            first = re.split(r'(?<=[。！？.!?])', sentence.speech.strip(), maxsplit=1)[0]
                            sentence = PublicOutput(first)
                        if direction.quarantine:
                            metrics['cohost_bit'] = True
                        if guard := direction.guard(sentence.speech, language):
                            self.text.cohost_guarded = True
                            metrics['cohost_bit'] = True
                            metrics['cohost_guard'] = True
                            if characters:
                                return
                            sentence = PublicOutput(guard)
                    safe = role_safe_text(sentence.speech, language)
                    if safe != sentence.speech:
                        sentence = PublicOutput(safe)
                    if cooldown:
                        sentence = replace(sentence, speech=studio_take.without_address(sentence.speech, operator_name))
                    if twitch_viewer and viewer_subject.asked_subject(sentence.speech):
                        metrics['subject_clarification'] = True
                    if contact_details(sentence.speech):
                        raise ProviderError('PUBLIC_SPEECH_REJECTED')
                    characters+=len(sentence.speech)
                    if characters>self.s.max_reply_chars:raise ProviderError('REPLY_CHARACTER_LIMIT')
                    pieces = [sentence.speech]
                    reversal = (live_host and not original_pieces and getattr(self.text, 'reversal_turn', None) == turn_id
                                and getattr(speech, 'ray_v2', False) and sentence.expression != 'concerned')
                    cohost_lead = direction and direction.variant in 'DEF'
                    if ((typed_host or cohost_lead or reversal or viewer.startswith('twitch:')) and self.program_pcm and self.s.max_chunks >= 2
                            and not isinstance(speech, RecordedReply)
                            and metrics.get('tts_route', {}).get('language') == 'ja'):
                        # The producer has validated the full reply. The consumer numbers and
                        # publishes each sentence while the previous one plays.
                        if cohost_lead and voice_turn:
                            parts = japanese_reply_parts(sentence.speech, spoken_host=True)
                        else:
                            parts = japanese_reply_parts(sentence.speech)
                        if generation_decision.get('choice_lead'):
                            parts = spoken_taste.choice_reply_parts(sentence.speech, parts)
                        short_answer = (getattr(self, 'series_interruption', False) and len(parts) == 2
                                        and re.search(r'[。！？][」』）]?$', parts[0]))
                        if reversal:
                            from ravora import studio_operator
                            reversal_tail = studio_operator.reversal_tail(parts)
                        if reversal_tail or typed_host or cohost_lead or (not live_host and (
                                short_answer or not hasattr(speech, 'can_release_lead') or speech.can_release_lead(parts))):
                            pieces = parts
                    if initiative and self.program_pcm and decoder.structured:
                        # The complete structured response has passed validation. Each media
                        # segment can now finish independently, including a streaming prefix.
                        pieces = SentenceBuffer(limit=len(sentence.speech)).feed(sentence.speech, final=True)
                        pieces = pieces[:self.s.max_chunks]
                    if brief:
                        # Mini-talk mode: up to N short, sentence-interruptible segments.
                        # Long comma-chained clauses are split at natural punctuation so Kanon/Kokoro
                        # segments reliably stay under the per-segment interruptibility budget.
                        max_segs = max(1, int(getattr(self, 'initiative_max_sentences', 3)))
                        selected = int(metrics.get('initiative_lines_selected', 0))
                        if selected >= max_segs:
                            return
                        if account := metrics.get('world_topic_inquiry'):
                            pieces = account['parts']
                            if ''.join(''.join(pieces).split()) != ''.join(sentence.speech.split()):
                                metrics['initiative_hold'] = 'WORLD_TOPIC_INCOMPLETE_WORDING'
                                return
                            metrics['initiative_lines_selected'] = len(pieces)
                            metrics['initiative_line_selected'] = True
                            for part in pieces:
                                original_pieces.append(part)
                                publish('character_action',**sentence.action())
                                put(PublicOutput(part,sentence.expression,sentence.motion))
                            return
                        raw_pieces = SentenceBuffer(limit=len(sentence.speech)).feed(sentence.speech, final=True)
                        pieces = []
                        for line in raw_pieces:
                            if len(pieces) + selected >= max_segs:
                                break
                            japanese = self.s.language.startswith('ja') or bool(re.search(r'[ぁ-ヿ一-鿿]', line))
                            if (len(line) > 55 if japanese else len(line.split()) > 22 or len(line) > 150):
                                if not pieces and selected == 0:
                                    metrics['initiative_hold'] = 'INITIATIVE_TEXT_TOO_LONG'
                                    return
                                break
                            sub = [line]
                            if japanese and len(line) > 26:
                                m = re.search(r'[、…]', line[8:-6])
                                if m:
                                    cut = 8 + m.end()
                                    sub = [line[:cut].strip(), line[cut:].strip()]
                            elif not japanese and len(line.split()) > 12:
                                m = re.search(r'(?:,\s+|\s+[—–]\s+|;\s+)', line[16:-12])
                                if m:
                                    cut = 16 + m.end()
                                    sub = [line[:cut].strip(), line[cut:].strip()]
                            for part in sub:
                                if part and len(pieces) + selected < max_segs:
                                    pieces.append(part)
                        if not pieces:
                            return
                        if speaker.get('world_offer') and ''.join(''.join(pieces).split()) != ''.join(sentence.speech.split()):
                            metrics['initiative_hold'] = 'WORLD_TOPIC_INCOMPLETE_WORDING'
                            return
                        metrics['initiative_lines_selected'] = selected + len(pieces)
                        metrics['initiative_line_selected'] = True
                    for piece in pieces:
                        original_pieces.append(piece)
                        publish('character_action',**sentence.action())
                        put(PublicOutput(piece,sentence.expression,sentence.motion))
                if 'public_line' in generation_decision:
                    if not current():
                        return
                    # Any validation failure below belongs to this local turn; Gemini stayed held.
                    key = None
                    language = generation_decision.get('public_language', self.s.language[:2])
                    speech = voices[language]
                    line = generation_decision['public_line']
                    output = PublicOutput.validate(dict(speech=line,expression=plan.expression,motion=plan.motion),
                                                   limit=self.s.max_reply_chars)
                    checked = checked_memory_output(output, language)
                    if typed_host and checked is not None and checked.speech == line:
                        from ravora import host_text
                        speech = host_text.recorded(speech, line)
                        metrics['host_recorded'] = isinstance(speech, RecordedReply)
                    if checked is not None and current():
                        metrics['tts_route'] = dict(input_language=language,confidence=None,threshold=threshold,
                                                    fallback_language=fallback,language=language,voice=speech.voice,
                                                    decision='authored_public_reply')
                        metrics['first_sentence_ms'] = metrics['public_output_ready_ms'] = round((self.clock()-start)*1000, 2)
                        if generation_decision.get('confirmed_subject'):
                            metrics['subject_confirmation'] = {'acknowledgment': checked.speech}
                        emit_speech(checked)
                    return
                lead = generation_decision.get('known_lead')
                if lead and (contact_details(lead) or twitch_viewer and twitch_viewer_role.unsafe_speech(lead, claimed=claimed_role)):
                    lead = None
                if lead and current():
                    from concurrent.futures import Future
                    from tempfile import TemporaryDirectory
                    lead_voice = voices['ja']
                    result = Future()
                    lead_render = (lead, lead_voice, result)
                    book_send = speaker.get('before_send')
                    def synthesize_lead():
                        job = None
                        try:
                            job = prepared('tts','synthesize',{'characters':len(lead),'chunk':0,'purpose':'candidate_lead'},voice=lead_voice)
                            if not dispatch(job,'tts',voice=lead_voice):
                                raise ProviderError('TURN_CANCELLED')
                            with TemporaryDirectory(dir=self.output) as directory:
                                path = Path(directory)/'lead.wav'
                                pcm = []
                                timing = lead_voice.create(lead, path, on_pcm=pcm.append)
                                if len(pcm)!=1 or not pcm[0] or not 0<timing['duration']<=12:
                                    raise ProviderError('INVALID_TTS_RESULT')
                                wav = path.read_bytes()
                            received(job,'tts')
                            accepted(job,'tts')
                            result.set_result((job,timing,wav,pcm[0]))
                        except Exception as exc:
                            try:
                                if job and current():failed(job,'tts',exc,voice=lead_voice)
                            finally:
                                result.set_exception(exc)
                    def prepare_voice(size,output,attempts):
                        if book_send:book_send(size,output,attempts)
                        if not current():raise ProviderError('TURN_CANCELLED')
                        thread=threading.Thread(target=synthesize_lead,daemon=True)
                        aux.append(thread)
                        thread.start()
                    speaker['before_send']=prepare_voice
                def stream_reply(purpose, **extra):
                    nonlocal call_timing
                    if isinstance(getattr(self.text, 'http', None), GeminiStreamConnection):
                        call_timing = {'call_id': key, 'purpose': purpose}
                        metrics.setdefault('gemini_timing', []).append(call_timing)

                        def mark(field):
                            call_timing[field] = round((self.clock() - start) * 1000, 3)
                        extra['on_timing'] = mark
                    return self.text.stream(comment, generation_history, **speaker, **extra)

                raw_stream = []
                spec_started = False
                spec_re_meta = re.compile(r'"intent"\s*:\s*"([a-z_]+)".*?"tone"\s*:\s*"([a-z_]+)".*?"s"\s*:\s*"((?:[^"\\]|\\.)*)', re.S)

                def maybe_speculate_lead():
                    nonlocal spec_started, spec_render
                    if spec_started or not self.allow_speculative_lead or not (live_host and voice_turn and voices and 'ja' in voices):
                        return
                    ja_voice = voices['ja']
                    direction = getattr(self.text, 'cohost_direction', None)
                    if not (direction and direction.variant in 'DEF' and getattr(ja_voice, 'ray_v2', False)):
                        return
                    joined = ''.join(raw_stream)
                    m = spec_re_meta.search(joined)
                    if not m:
                        return
                    s_intent, s_tone, s_raw = m.group(1), m.group(2), m.group(3)
                    # Unescape partial JSON string up to the latest safe character.
                    try:
                        s_text = json.loads('"' + s_raw.rstrip('\\') + '"')
                    except ValueError:
                        return
                    # Look for a complete first sentence (or clean spoken_host clause).
                    first_part = None
                    sent_m = re.search(r'[。！？]+[」』”]*', s_text)
                    if sent_m and 3 <= sent_m.end() <= 28:
                        first_part = s_text[:sent_m.end()].strip()
                    elif len(s_text) >= 16:
                        parts = japanese_reply_parts(s_text, spoken_host=True)
                        if len(parts) >= 2 and 4 <= len(parts[0]) <= 24:
                            first_part = parts[0].strip()
                    if not first_part:
                        return
                    spec_started = True
                    from ravora.cohost import ABUSE, ACKNOWLEDGE, PERSONAL, PRIVATE_FIELDS
                    if (s_intent not in PRIVATE_FIELDS['intent'] or s_tone not in PRIVATE_FIELDS['tone'] or contact_details(first_part)
                            or ABUSE.search(first_part) or PERSONAL.search(first_part)):
                        return
                    from ravora.ray_acting import choose as choose_acting, reply_deadline
                    pred_dir = replace(direction, tone=s_tone)
                    if s_intent == 'stop' or direction.reaction == 'stop':
                        if not ACKNOWLEDGE.fullmatch(first_part):
                            return
                        pred_dir = replace(pred_dir, move='straight', reaction='stop', blocked=True)
                    elif s_intent == 'care':
                        pred_dir = replace(pred_dir, move='straight', reaction='serious')
                    pred_acting = choose_acting(pred_dir)
                    pred_close = (direction.variant == 'F' and (
                        pred_acting == 'aside' or (pred_dir.bit and pred_acting == 'proud')))
                    spec_voice = copy(ja_voice)
                    spec_voice.acting = pred_acting
                    spec_voice.close_up = pred_close
                    spec_voice.quick_onset = True
                    spec_voice.pause_deadline = reply_deadline(
                        time.monotonic() - (self.clock() - start), getattr(self.text, 'cohost_speech_end', None))
                    from concurrent.futures import Future
                    from tempfile import TemporaryDirectory
                    fut = Future()
                    spec_render = (first_part, pred_acting, pred_close, fut)

                    def synth_spec():
                        try:
                            with TemporaryDirectory(dir=self.output) as directory:
                                target_p = Path(directory) / 'spec.wav'
                                stamp = spec_voice.create(first_part, target_p)
                                wav_bytes = target_p.read_bytes()
                            fut.set_result((stamp, wav_bytes))
                        except Exception as exc:
                            fut.set_exception(exc)

                    t = threading.Thread(target=synth_spec, daemon=True)
                    aux.append(t)
                    t.start()

                for delta in stream_reply('primary'):
                    if not got_response:received(key,'gemini');got_response=True
                    if not current():break
                    if not isinstance(delta,str):raise ProviderError('INVALID_GENERATED_TEXT')
                    if metrics['first_text_ms'] is None:metrics['first_text_ms']=round((self.clock()-start)*1000,2)
                    if not spec_started and live_host and voice_turn:
                        raw_stream.append(delta)
                        maybe_speculate_lead()
                    if not decoder:
                        characters+=len(delta)
                        if characters>self.s.max_reply_chars:raise ProviderError('REPLY_CHARACTER_LIMIT')
                    for sentence in (decoder.feed(delta) if decoder else buffer.feed(delta)):
                        enqueue(sentence)
                if current():
                    for sentence in (decoder.feed('',final=True) if decoder else buffer.feed('',final=True)):
                        enqueue(sentence)
                self.store.call_usage(key,getattr(self.text,'usage',{}));accepted(key,'gemini')
                if pending and current():
                    action, target = pending
                    metrics['speech_language_guard'] = {'language': target, 'action': action}
                    guard = metrics['speech_language_guard']
                    if action == 'repair':
                        key = prepared('gemini','generate',{'purpose':'speech_language_repair','language':target})
                        try:
                            self.text.usage = {}
                            if not dispatch(key,'gemini',repair=True):return
                            # Dispatch refreshed the retrieval context. Keep the original comment
                            # and target voice fixed, even if the second classification differs.
                            repair = PublicDecoder(structured=True, plan=generation_decision.get('character_plan'),
                                                   limit=self.s.max_reply_chars, language_routing=bool(voices),
                                                   expand_wire=getattr(self.text,'expand_studio_output',None))
                            started = False
                            for delta in stream_reply('language_repair', speech_repair_language=target):
                                if not started:
                                    received(key,'gemini')
                                    started = True
                                if not current():break
                                repair.feed(delta)
                            if not current():
                                self.store.call_usage(key,getattr(self.text,'usage',{}))
                                accepted(key,'gemini')
                                return
                            result, = repair.feed('',final=True)
                            if call_timing is not None:
                                call_timing['validated_speech_ms'] = round((self.clock() - start) * 1000, 3)
                            result = normalize_name(result, target)
                            self.store.call_usage(key,getattr(self.text,'usage',{}))
                            if repair.unsupported_language_requested:
                                action = 'available'
                            elif not readable(result.speech,target):
                                raise ProviderError('REPAIRED_SPEECH_LANGUAGE_MISMATCH')
                            else:
                                accepted(key,'gemini')
                                guard['outcome'] = 'repaired'
                                result = checked_memory_output(result, target)
                                if result is not None:
                                    emit_speech(apply_pace(result, content_pace or decoder.requested_pace or repair.requested_pace, target))
                                return
                            accepted(key,'gemini')
                        except (ProviderError, CharacterError) as exc:
                            guard['repair_error'] = failed(key,'gemini',exc)
                            action = 'clarify'
                    if current():
                        result = select_fixed(action, target, verify_memory=True)
                        if result is not None:
                            emit_speech(result)
            except Exception as exc:
                if isinstance(exc,CharacterError):
                    self.character.format_error()
                    metrics['character_output_format_errors']=1
                    exc=ProviderError(str(exc))
                try:code=failed(key,'gemini',exc) if key else (str(exc) if isinstance(exc,ProviderError) else 'CONVERSATION_STORAGE_FAILED')
                except Exception:code='CONVERSATION_STORAGE_FAILED'
                producer_error.append(code)
            finally:
                try:
                    if extension and current() and original_pieces and not producer_error:
                        def review_optional():
                            try:
                                finish_with_extension()
                            except Exception as exc:
                                metrics.setdefault('extension', {}).update(outcome='error',code=type(exc).__name__)
                        reviewer=threading.Thread(target=review_optional,daemon=True)
                        reviewer.start()
                        while current() and reviewer.is_alive() and not extension.skip_reason():
                            reviewer.join(.015)
                        if reviewer.is_alive() and extension.skip_reason():
                            metrics.setdefault('extension', {})['outcome'] = extension.skip_reason()
                except Exception as exc:
                    metrics.setdefault('extension', {}).update(outcome='error',code=type(exc).__name__)
                finally:
                    put(None)
        def react():
            key=None
            try:
                key=prepared('jev','reaction',{'comment_characters':len(comment)})
                if not dispatch(key,'jev'):return
                dialogue = {'dialogue':True} if isinstance(self.reaction,JevReaction) and live_host else {}
                if wait_for_selection and use_viewer_recall and isinstance(self.reaction,JevReaction):
                    fresh = lookup(self.store, viewer, comment, self.s, turn_id)
                    offered = [item for item in candidates if item in fresh]
                    value = self.reaction.classify(comment, viewer_memories=offered, **dialogue)
                elif session_mode and eligible and isinstance(self.reaction,JevReaction):
                    # Fetch a wider independently scoped pool, ensuring both proposed reports are visible.
                    fresh = lookup(self.store,viewer,comment,self.s,turn_id) if candidates else []
                    active = [n for n in candidates if n in fresh]
                    pool = twitch_recall.candidates(self.store,viewer,comment,self.s,turn_id)
                    offered = (active+[n for n in pool if n not in active])[:self.s.semantic_candidate_limit]
                    proposed = tuple(n['memory_id'] for n in active if n in offered)
                    value=self.reaction.classify(comment,viewer_memories=offered,proposed_memory_ids=proposed,**dialogue)
                    if not offered:
                        value['semantic']={'reference':'none','memory_id':None}
                elif wait_for_selection and isinstance(self.reaction,JevReaction):
                    current_candidates=self.store.revalidate_episode_candidates(viewer,comment,self.s,candidates)
                    value=self.reaction.classify(comment,candidates=current_candidates,previous_message=previous_message,**dialogue)
                else:value=self.reaction.classify(comment,**dialogue)
                received(key,'jev')
                if not isinstance(value,dict) or value.get('reaction') not in (('joy','surprise','neutral','thinking','concerned') if dialogue else ('joy','surprise','neutral')):raise ProviderError('INVALID_REACTION')
                if current():
                    if self.character:self.character.react(character_epoch,value['reaction'])
                    semantic=value.pop('semantic',None)
                    if semantic is not None:
                        semantic_result.update(value=semantic,reaction=value.get('reaction'),ready_at=time.monotonic())
                        semantic_done.set()
                        self.store.record_semantic_retrieval(turn_id,comment,candidates,semantic,call_id=key)
                    self.store.record_reaction(turn_id,value)
                    metrics['reaction_ms']=round((self.clock()-start)*1000,2);publish('reaction',**value)
                self.store.call_usage(key,getattr(self.reaction,'usage',{}))
                accepted(key,'jev')
            except Exception as exc:
                if key:
                    try:failed(key,'jev',exc)
                    except Exception:pass
                publish('reaction_unavailable',reaction='neutral')
            finally:semantic_done.set()
        for function in ((generate,) if initiative else (generate,react)):
            thread=threading.Thread(target=function,daemon=True)
            if live_host and function is generate:
                metrics['host_timing']['generate_start'] = time.time()
            thread.start();aux.append(thread)
        status='completed';code=None
        prepared_audio = []
        def recover_reply(reason, voice, text, index, path):
            # Never replay an audible prefix or re-submit a request of unknown outcome.
            backup_failed = voice is not speech and metrics.get('tts_failover', {}).get('outcome') == 'failed'
            if (not twitch_viewer or not getattr(speech, 'local', False)
                    or index == 0 and metrics.get('first_pcm_ms') is not None
                    or not (backup_failed or reason.startswith('LOCAL_TTS_HTTP_')
                            or reason in ('LOCAL_TTS_CONNECTION_FAILED', 'INVALID_TTS_RESULT'))):
                raise ProviderError(reason)
            from .spoken_language import split_reply_audio

            def check():
                if not current() or self.reply_playable is not None and not self.reply_playable():
                    raise ProviderError('TURN_CANCELLED')

            def render(part, target, adapter=voice, operation='synthesize'):
                check()
                job = prepared('tts', operation, dict(characters=len(part), chunk=index,
                               purpose='reply_notice' if operation == 'read_recording' else 'reply_split'), voice=adapter)
                if not dispatch(job, 'tts', voice=adapter):
                    raise ProviderError('TURN_CANCELLED')
                try:
                    stamp = adapter.create(part, target)
                except Exception as error:
                    failed(job, 'tts', error, voice=adapter)
                    raise
                received(job, 'tts')
                accepted(job, 'tts')
                check()
                return stamp

            check()
            language = metrics.get('tts_route', {}).get('language', fallback)
            recovery = dict(chunk=index, reason=reason, outcome='unavailable')
            metrics.setdefault('reply_voice_recovery', []).append(recovery)
            if not backup_failed and reason == 'LOCAL_TTS_HTTP_500' and language == 'ja' and len(text) >= 36:
                try:
                    stamp = split_reply_audio(text, path, render)
                except (ProviderError, OSError, EOFError, wave.Error) as error:
                    if str(error) == 'TURN_CANCELLED':
                        raise
                    recovery['split_error'] = str(error) if isinstance(error, ProviderError) else type(error).__name__
                else:
                    check()
                    recovery['outcome'] = 'split'
                    return text, stamp, False
            # The previous release already has a recorded clarification. It remains
            # usable if the voice was unavailable during the new clip's warm-up.
            for kind in ('voice_error', 'clarify'):
                notice, recording = fixed_reply(kind, language, speech)
                if isinstance(recording, RecordedReply):
                    stamp = render(notice, path, recording, 'read_recording')
                    recovery.update(outcome='recorded_notice', notice=kind)
                    return notice, stamp, True
            raise ProviderError(reason)

        try:
            while current():
                try:sentence=sentences.get(timeout=.05)
                except queue.Empty:continue
                if sentence is None:
                    if producer_error:raise ProviderError(producer_error[0])
                    break
                if metrics['chunks']>=self.s.max_chunks:raise ProviderError('SPEECH_CHUNK_LIMIT')
                face = getattr(sentence, 'expression', 'neutral')
                if self.character:
                    if not isinstance(sentence,PublicOutput):raise ProviderError('PUBLIC_OUTPUT_TYPE_REQUIRED')
                    sentence=sentence.speech
                if contact_details(sentence):
                    raise ProviderError('PUBLIC_SPEECH_REJECTED')
                index=metrics['chunks'];name=f'{turn_id}-{index}.wav';path=self.output/name
                stop_after_notice = False
                if not twitch_viewer:
                    publish('sentence',index=index,text=sentence)
                supplemental = bool(extension and extension.base_count and index >= extension.base_count)
                if supplemental and extension.skip_reason():
                    metrics['extension']['outcome'] = extension.skip_reason()
                    break
                if supplemental and isinstance(speech,RecordedReply):
                    speech = voices[metrics['tts_route']['language']]
                emotions = getattr(self, 'ray_emotions', None)
                if emotions:
                    topic = getattr(series, 'current_topic', None)
                    section = (topic.section or topic.phase) if topic else 'monologue' if initiative else 'reply'
                    emotions.submit(turn_id, index, sentence, reply[-1] if reply else '', section, cancel,
                                    news=bool(topic), playable=self.reply_playable)
                used_voice = speech
                recap_clip = getattr(self,'aired_reply_clip',None) if public_recap == sentence and index==0 else None
                rendered = series.clips[index] if series else recap_clip
                if isinstance(rendered, futures.Future):
                    # The private reading worker renders the tail while the first chunk plays.
                    # Only the turn worker waits. A viewer can retire this turn immediately.
                    while not rendered.done() and current():
                        futures.wait((rendered,), timeout=.04)
                    if not current():
                        break
                    rendered = rendered.result()
                    if rendered and series and series.article_url and getattr(speech, 'local', False):
                        # The reading worker renders the next clip during playout. Give each
                        # completed local clip a bounded wait for its successor. Silence,
                        # cancellation and remote requests never renew this deadline.
                        limit = start + min(len(series.clips), self.s.max_chunks) * self.s.turn_timeout
                        deadline = min(limit, self.clock() + self.s.turn_timeout)
                        metrics['reading_ready_chunks'] = index + 1
                cached_failure = None
                if index==0 and lead_render and sentence==lead_render[0] and speech is lead_render[1]:
                    try:
                        rendered = lead_render[2].result(timeout=max(.001,deadline-self.clock()))
                    except ProviderError as exc:
                        # The candidate's provider failure is already in the ledger.
                        if not twitch_viewer and (str(exc)!='LOCAL_TTS_HTTP_503' or not getattr(speech,'fallback_voice',None)):
                            raise
                        cached_failure = exc
                    if not current():break
                key=rendered[0] if rendered else (None if cached_failure else
                    prepared('tts','synthesize',{'characters':len(sentence),'chunk':index}))
                reservation=None
                try:
                    if self.s.mode=='cloud' and not getattr(speech, 'local', False):
                        reservation=self.store.reserve(len(sentence),self.s.monthly_tts_chars)
                    if not rendered and not cached_failure and not dispatch(key,'tts'):break
                    tts_start=self.clock()
                    options = {}
                    sink = self.program_pcm
                    if not brief and self.character and sink and getattr(speech, 'streams_program_pcm', False) and index == 0:
                        def on_pcm(packet):
                            if not current():
                                raise ProviderError('TURN_CANCELLED')
                            if metrics.get('first_pcm_ms') is None:
                                metrics['first_pcm_ms'] = round((self.clock()-start)*1000,2)
                                delivery = metrics.get('voice_delivery')
                                if delivery and delivery['supported']:
                                    delivery.update(applied=True, voice=used_voice.voice)
                            sink(turn_id, getattr(used_voice, 'preview_caption', None) or sentence, packet)
                        options['on_pcm'] = on_pcm
                    try:
                        if cached_failure:raise cached_failure
                        if rendered:
                            _,timing,wav,pcm = rendered
                            path.write_bytes(wav)
                            if pcm is not None and 'on_pcm' in options:options['on_pcm'](pcm)
                            if recap_clip:metrics['replayed_aired_audio'] = True
                            elif not series:metrics['parallel_lead_used'] = True
                        elif supplemental and getattr(speech,'local',False):
                            from concurrent.futures import Future
                            from tempfile import TemporaryDirectory
                            pending_audio = Future()
                            # Only publish the result on the media worker. A late
                            # renderer writes into its own directory, never the turn.
                            def render_optional(future,voice,line):
                                try:
                                    with TemporaryDirectory(dir=self.output) as directory:
                                        target = Path(directory)/'tail.wav'
                                        stamp = voice.create(line,target)
                                        result = stamp,target.read_bytes()
                                    future.set_result(result)
                                except Exception as exc:
                                    future.set_exception(exc)
                            threading.Thread(target=render_optional,args=(pending_audio,speech,sentence),daemon=True).start()
                            result = extension.await_optional(pending_audio,current)
                            if result is None:
                                reason = extension.skip_reason() or 'cancelled'
                                self.store.call_state(key,'discarded_after_cancel',code=reason)
                                metrics['extension']['outcome'] = reason
                                break
                            timing,wav = result
                            path.write_bytes(wav)
                        else:
                            direction = getattr(self.text, 'cohost_direction', None) if live_host else None
                            if (direction and direction.acting and getattr(speech, 'ray_v2', False)
                                    and (direction.blocked or not metrics.get('cohost_guard'))):
                                from ravora.ray_acting import choose
                                used_voice = copy(speech)
                                used_voice.acting = choose(direction)
                                used_voice.close_up = direction.variant == 'F' and used_voice.acting == 'aside'
                                if not index:
                                    from ravora.ray_acting import reply_deadline
                                    host_end = getattr(self.text, 'cohost_speech_end', None)
                                    used_voice.pause_deadline = reply_deadline(time.monotonic() - (self.clock() - start), host_end)
                                    if host_end:
                                        used_voice.quick_onset = True
                                    if direction.variant == 'F' and direction.bit and used_voice.acting == 'proud':
                                        used_voice.close_up = True
                            spec_hit = (not index and spec_render is not None
                                        and sentence == spec_render[0]
                                        and getattr(used_voice, 'acting', 'normal') == spec_render[1]
                                        and getattr(used_voice, 'close_up', False) == spec_render[2])
                            timing = None
                            if spec_hit:
                                try:
                                    timing, spec_wav = spec_render[3].result(timeout=max(.001, deadline - self.clock()))
                                    path.write_bytes(spec_wav)
                                    metrics['speculative_lead_used'] = True
                                except Exception:
                                    timing = None
                            if timing is None:
                                line = reversal_tail if index == 1 and reversal_tail else sentence
                                timing = used_voice.create(line, path, **options)
                    except ProviderError as exc:
                        backup = getattr(speech, 'fallback_voice', None)
                        if (str(exc) not in ('LOCAL_TTS_HTTP_503', 'LOCAL_TTS_CONNECTION_FAILED')
                                or backup is None or metrics.get('first_pcm_ms') is not None and index == 0
                                or not current() or self.reply_playable is not None and not self.reply_playable()):
                            raise
                        if not cached_failure:failed(key, 'tts', exc)
                        used_voice = backup
                        local_backup = getattr(backup, 'local', False)
                        purpose = 'local_cpu_fallback' if local_backup else 'cloud_tts_fallback'
                        key = prepared('tts', 'synthesize', {'characters':len(sentence), 'chunk':index,
                                       'purpose':purpose}, voice=backup)
                        metrics['tts_failover'] = {'reason':str(exc), 'outcome':'attempted', 'voice':backup.voice}
                        try:
                            if not local_backup:
                                if self.s.mode != 'cloud' or not self.s.api_enabled:
                                    raise ProviderError('API_DISABLED')
                                reservation = self.store.reserve(len(sentence), self.s.monthly_tts_chars)
                            if not dispatch(key, 'tts', voice=backup):
                                break
                            backup_options = options if getattr(backup,'streams_program_pcm',False) else {}
                            timing = backup.create(sentence, path, **backup_options)
                        except Exception:
                            metrics['tts_failover']['outcome'] = 'failed'
                            raise
                        metrics['tts_failover']['outcome'] = 'synthesized'
                    if not rendered:received(key,'tts')
                    duration=timing.get('duration',0)
                    if not isinstance(duration,(int,float)) or not 0<duration<=60 or not path.is_file() or path.stat().st_size>12*1024*1024:raise ProviderError('INVALID_TTS_RESULT')
                    delivery = metrics.get('voice_delivery')
                    if delivery and delivery['supported']:
                        delivery.update(applied=True, voice=used_voice.voice)
                    if reservation:self.store.usage_complete(reservation)
                    if not rendered:accepted(key,'tts')
                except Exception as exc:
                    if rendered:raise
                    if key is None and exc is not cached_failure:raise
                    failure = str(exc) if key is None else failed(key,'tts',exc,voice=used_voice)
                    if supplemental:
                        metrics['extension'].update(outcome='tts_failed',code=failure)
                        break
                    sentence, timing, stop_after_notice = recover_reply(failure,used_voice,sentence,index,path)
                    duration = timing['duration']
                    if stop_after_notice and extension:
                        extension.expired.set()
                if twitch_viewer:
                    publish('sentence',index=index,text=sentence)
                if brief:
                    if (offer := getattr(followup,'offer',None)) and not self.grounding_current(offer):
                        metrics['initiative_hold'] = 'WORLD_TOPIC_UNAVAILABLE'
                        path.unlink(missing_ok=True)
                        break
                    if not current():
                        path.unlink(missing_ok=True)
                        break
                    # Validate each mini-talk segment WAV before publishing.
                    with wave.open(str(path),'rb') as wav:
                        seconds = wav.getnframes()/wav.getframerate()
                    if seconds > (25 if series or desk else self.initiative_audio_limit):
                        if index == 0 or metrics.get('world_topic_inquiry'):
                            metrics['initiative_hold'] = 'INITIATIVE_AUDIO_TOO_LONG'
                        path.unlink(missing_ok=True)
                        break
                    duration = seconds
                metrics['chunks']+=1;metrics['characters']+=len(sentence);reply.append(sentence)
                if not current():break
                self.store.record_utterance(turn_id,index,sentence,path,duration)
                if metrics['first_audio_ready_ms'] is None:metrics['first_audio_ready_ms']=round((self.clock()-start)*1000,2)
                opening = {}
                if brief and (series or desk or getattr(self.text.stream, 'ray_public_output', False)) and 'initiative_lines_selected' in metrics:
                    opening['initiative_has_tail'] = index + 1 < metrics['initiative_lines_selected']
                caption = timing.get('trend_caption',sentence) if (getattr(series,'stance','') == 'signal' or
                    (recap_clip and public_ground.aired_revision.startswith('x-signal-'))) else sentence
                audio_event = dict(**opening,index=index,text=caption,word_starts=utterance_word_starts(timing),audio='/conversation/audio/'+name,duration=duration,visemes=timing.get('visemes',[]),mouth_plan=timing.get('mouth_plan',[]),lip_sync=timing.get('lip_sync',timing['source']),tts_ms=round((self.clock()-tts_start)*1000,2))
                if (index == 1 and reversal_tail and not stop_after_notice and not metrics.get('reply_voice_recovery')
                        and timing['source'] == 'local-aivis-cuda'):
                    audio_event['reversal_pause'] = True
                if live_host and not stop_after_notice and timing.get('acting', 'normal') != 'normal':
                    style = timing['acting']
                    acting = metrics.setdefault('acting', [])
                    if (index == 1 and acting and acting[0]['style'] == style
                            and not acting[0]['pause_ms'] and not timing.get('pause_ms')):
                        # 第一声の期限で省いた間のみ。送出側が既存の無音を差し引く。
                        from ravora.ray_acting import BEATS
                        if style in BEATS:
                            audio_event['beat_ms'] = min(380, round(1000 * BEATS[style]))
                    acting.append(dict(chunk=index, style=style, pause_ms=timing.get('pause_ms', 0)))
                    if 'native_whisper' in timing:
                        acting[-1]['native_whisper'] = timing['native_whisper']
                    if getattr(getattr(self.text, 'cohost_direction', None), 'variant', None) == 'F':
                        audio_event.update(acting=style, close_up=timing.get('close_up', False))
                # Only a boolean travels with this approved audio. Never forward a stored note.
                recall_result = metrics.get('twitch_recall', {})
                if (recall_result.get('outcome') == 'selected' and metrics.get('memory_context_prepared')
                        and not recall_result.get('clarified') and not stop_after_notice):
                    audio_event['viewer_recalled'] = True
                if emotions and stop_after_notice:
                    # Recovery replaced the sentence. Its original pose must never reach the notice.
                    emotions.take(turn_id, index)
                if brief and getattr(followup,'offer',None):
                    # Only metadata waits here. WAVs are already in the turn directory.
                    # No partial research talk reaches the encoder, and the synthesizer
                    # is free for a viewer throughout playout.
                    prepared_audio.append(audio_event)
                else:
                    publish('audio',**audio_event)
                if stop_after_notice:
                    worker_stop.set()  # Drop the original tail, including any optional continuation.
                    break
            if cancel.is_set():status='cancelled'
            elif self.clock()>=deadline:raise ProviderError('TURN_DEADLINE')
            elif brief and metrics.get('initiative_hold') and (not reply or (metrics['initiative_hold']=='INITIATIVE_AUDIO_TOO_LONG' and metrics['first_audio_ready_ms'] is None)):
                status,code='held',metrics['initiative_hold']
            elif desk and brief and len(reply) != desk.chunks:
                status,code='held','DESK_INCOMPLETE_WORDING'
            elif (account := metrics.get('world_topic_inquiry')) and len(reply) != len(account['parts']):
                status,code='held','WORLD_TOPIC_INCOMPLETE_WORDING'
            elif not reply:raise ProviderError('EMPTY_GENERATED_REPLY')
            elif prepared_audio:
                if not self.grounding_current(followup.offer):
                    status,code='held','WORLD_TOPIC_UNAVAILABLE'
                else:
                    metrics['world_topic_audio_prepared_ms'] = round((self.clock()-start)*1000,2)
                    for event in prepared_audio:
                        publish('audio',**event)
        except Exception as exc:status='failed';code=str(exc) if isinstance(exc,ProviderError) else 'SPEECH_PIPELINE_FAILED'
        finally:
            # Uncertain calls and partial speech are retained, never retried automatically.
            # Stop producers immediately on failure. On success let already-running
            # reaction bookkeeping finish before invalidating its current() fence.
            if status!='completed':
                worker_stop.set()
                if self.character:self.character.cancel(event=turn_id)
            for thread in aux:thread.join(timeout=self.s.timeout+.2)
            worker_stop.set()
            metrics['total_ms']=round((self.clock()-start)*1000,2)
            if self.character:
                metrics['character']=self.character.metrics()
                with self.memory_worker.lock:metrics['character_memory']=dict(self.memory_worker.character_counts)
            self.store.finish(turn_id,' '.join(reply),status,metrics)
        if not cancel.is_set():emit({'kind':'complete' if status=='completed' else 'held' if status=='held' else 'error','status':status,'code':code,'metrics':metrics})
        return metrics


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
