"""Streaming developer conversations with durable calls, playback fencing and memory."""
import asyncio
from collections import deque
from dataclasses import replace
import hashlib
from pathlib import Path
import threading
import time
import uuid

from ravora.comments import CommentInbox,clean
from ravora.dell_microphone import open_microphone
from ravora.input_records import InputRecords
from ravora.edge_grpc import EdgeClients,EdgeError
from ravora.early_reaction import EarlyReactions, normalized
from ravora.listening_face import FaceSender, ListeningFace, MODES as FACE_MODES, listening_expression
from ravora.developer_identity import viewer_key
from ravora.memory_worker import MemoryWorker
from ravora.persona import (AVATAR_NAME, JAPANESE_QUESTION_WINDOW, conversation_prompt)
from ravora.safety import TurnFence
from ravora.settings import CONVERSATION_LANGUAGES, streaming_voice
from ravora.ray_character import CharacterRuntime

from ravora.voice import audio_input, microphone, recognition, response
from ravora.voice.endpoint import SpeechEndpoint
from ravora.voice.errors import error_code as error_code
from ravora.voice.capture import (
    EarlyFinish as EarlyFinish,
    SpeechOnset as SpeechOnset,
)


class FastVoiceSession:
    def __init__(self,settings,store,output,clients,send_json,send_pcm,*,mock=False,phone_aligner=None,dialogue_reactions=False,end_silence_ms=800,evaluation=None):
        self.s=replace(settings,mode='offline' if mock else 'cloud',comment_source='developer')
        self.conversation_language=self.s.voice_input_language
        self.recent_questions=deque(maxlen=JAPANESE_QUESTION_WINDOW)
        self.generated_asked=None
        self.prompts={lang:conversation_prompt(self.s.persona,self.s.persona_file,reply_style=self.s.reply_style,language=lang)
                      for lang in CONVERSATION_LANGUAGES}
        self.spoken_prompt = (conversation_prompt(self.s.persona, self.s.persona_file,
                              reply_style=self.s.reply_style, language='ja-JP', spoken_cohost=True)
                              if self.s.voice_cohost_preview else None)
        self.store=store;self.output=Path(output);self.clients=clients;self.send=send_json;self.send_pcm=send_pcm;self.mock=mock
        self.luna = getattr(clients,'luna',None) if isinstance(clients,EdgeClients) else None
        if self.luna is not None:
            from ravora.llm.openai.voice import settings_for_voice
            self.s = settings_for_voice(self.s)
        self.mic_trial=bool(mock and getattr(clients,'mic_trial',False))
        self.phone_aligner=phone_aligner;self.dialogue_reactions=dialogue_reactions
        inbox_type = getattr(store, 'private_inputs', CommentInbox)
        self.inbox=inbox_type(store,capacity=settings.comment_queue_size,ttl=settings.comment_ttl,
            scope=self.s.mode,relationships_enabled=self.s.memory_enabled and self.s.relationship_enabled)
        self.records=InputRecords(store,self.inbox.session,'mock' if mock else 'cloud',reaction_limit=self.s.early_reaction_max_requests)
        self.memory=MemoryWorker(store,self.s);self.memory.wake();self.fence=TurnFence();self.token=None;self.task=None
        self.phase='idle';self.input_id=None;self.key=None;self.receipt=None;self.viewer=None;self.expected_frames=0
        self.cancelled=threading.Event();self.queue=None;self.audio_end=False;self.audio_size=0;self.power=0;self.hash=None
        self.closed=False;self.early=None
        self.listening_face = None
        self.capture_task=None;self.input_source=None;self.capture_pending=bytearray()
        self.monitor = self.capture_id = self.resume_from = None
        self.prefix = self.recognized = ''
        self.luna_prefix = ''
        self.luna_sent = set()
        self.duplex = False
        self.face_mode = 'off'
        self.active_draft = None
        self.end_silence_ms=end_silence_ms;self.endpoint=None;self.onset=None;self.end_reason=None
        self.wait_for_quiet=False
        self.mic_muted=False
        self.movie = self.observer = self.flow = None
        self.evaluation=evaluation
        self.analyzer = self.review_input = None
        self.character=CharacterRuntime(idle_seconds=self.s.character_idle_seconds,max_initiatives=self.s.character_max_initiatives) if self.s.character_enabled else None
        self.character_epoch=0;self.initiative=False;self.followup=None
    def evaluate(self,method,*args,**kwargs):
        if self.evaluation is not None:
            return self.evaluation.call(method,self.key,*args,**kwargs)
    def local_speech(self,language):
        return self.clients.local_speech(language) if isinstance(self.clients,EdgeClients) else None
    def reply_prompt(self, language, text, *, spoken):
        extra = ''
        # The dedicated voice request supplies its own style. Do not fetch
        # another provider's prompt or broadcast history for this route.
        if (self.luna is None and language == 'ja-JP' and not self.mock and self.s.memory_enabled
                and self.s.developer_id and not self.initiative):
            from ravora.ray_speech import conversation_choice
            owner = self.s.mode + ':' + viewer_key('developer', self.s.developer_id)
            if getattr(self,'_speech_key',None) != self.key:
                with self.store.connect() as db:
                    self._speech_choice = conversation_choice(db, owner=owner)
                self._speech_key = self.key
            if getattr(self,'_speech_choice',None):
                extra = '\n' + self._speech_choice.delivery()
        # 仮案と確定経路で、長い日本語音声にだけ同じ共演用の指示を使う。
        if (self.spoken_prompt and spoken and language == 'ja-JP' and len(text) >= 100
                and self.local_speech(language) is not None):
            return self.spoken_prompt + extra
        return self.prompts[language] + extra
    @property
    def max_input_seconds(self):
        return self.s.voice_stream_max_seconds or self.s.stt_max_seconds

    def output_rate(self, language):
        return getattr(self.local_speech(language), 'sample_rate', 24000)

    def public(self):
        local=self.local_speech(self.s.voice_input_language)
        return {'profile':'fast_streaming','avatar_name':AVATAR_NAME,'api_enabled':self.s.api_enabled,'stt_api_enabled':self.s.stt_api_enabled,
            'mic_trial':self.mic_trial,
            'input_language':self.s.voice_input_language,'stt_region':'local' if self.mic_trial else self.s.voice_stt_region,
            'stt_model':'faster-whisper-base-cpu' if self.mic_trial else self.s.voice_stt_model,
            'llm_model':'fixed-check' if self.mic_trial else self.luna.model if self.luna else self.s.gemini_model,
            'persona':self.s.persona,'reply_style':self.s.reply_style,'tts_voice':local.voice if local else streaming_voice(self.s.voice_tts_voice,self.s.voice_input_language),'tts_region':'local' if local else self.s.voice_tts_region,
            'tts_pitch_semitones':0 if self.mock or local else self.s.pitch,'tts_speaking_rate':1. if local else self.s.speaking_rate,
            'sample_rate':self.output_rate(self.s.voice_input_language),
            'sample_rates':{lang:self.output_rate(lang) for lang in CONVERSATION_LANGUAGES},
            'input_chunk_ms':self.s.voice_input_chunk_ms,'jitter_buffer_ms':self.s.voice_jitter_buffer_ms,
            'handsfree_onset_dbfs':self.s.handsfree_onset_dbfs,
            'voice_resume':self.s.voice_resume, 'adaptive_preview':self.s.voice_adaptive_preview and not self.mic_trial,
            'classify_delivery':self.s.voice_classify_delivery and not self.mic_trial,
            'max_seconds':self.max_input_seconds,'memory_enabled':self.s.memory_enabled,
            'early_reaction_enabled':self.s.early_reaction_enabled,'early_reaction_max_requests':self.s.early_reaction_max_requests,
            'phone_alignment':self.phone_aligner is not None,'mock':self.mock}
    def allowed(self):
        if self.closed:raise EdgeError('SESSION_CLOSED')
        if not self.mock and not (self.s.api_enabled and self.s.stt_api_enabled):raise EdgeError('API_DISABLED')
        if self.phase not in ('idle','played','failed','cancelled') or self.task and not self.task.done():raise EdgeError('DEVELOPER_BUSY')
    def prepare(self,input_id,kind,payload):
        self.allowed()
        key=self.records.from_client(input_id)
        try:self.records.info(key)
        except ValueError:pass
        else:raise EdgeError('INPUT_ALREADY_RECORDED')
        key,_=self.records.create(input_id,kind,payload)
        self.luna_prefix = ''
        # 下書きと本返答で共有するのはこの入力だけ。未精算でも同じ要求を再送しない。
        self.luna_sent = set()
        self.stop_listening_face()
        self.fence.cancel();self.token=None
        self.flow = None
        self.input_id=input_id;self.key=key;self.cancelled=threading.Event();self.receipt=None;self.expected_frames=0
        self.initiative=False;self.followup=None
        self.review_input = None
        if self.character:
            self.character.cancel(keep_thread=True);self.character_epoch=self.character.epoch
        self.early=None
        return key
    def luna_continuation(self, text):
        """認識が確定した継ぎ目に限る。一般の空白や句読点で発話を分割しない。"""
        if self.luna_prefix and text.startswith(self.luna_prefix+' '):
            return text[len(self.luna_prefix)+1:]
        return ''
    def input_current(self,key):
        return (self.key==key and not self.closed and not self.cancelled.is_set()
            and self.phase not in ('played','failed','cancelled'))
    def make_reactions(self,key,input_id):
        def current():
            return self.input_current(key) and (self.token is None or self.source_current(self.token['turn_id']))
        async def emit(value):
            if not current():return
            if value.get('kind') == 'reaction':
                if self.listening_face and (self.listening_face.mode != 'sound' or value.get('phase') == 'final'):
                    value = {**value, 'face_reaction':listening_expression(value)}
                if self.character and not value.get('visual_only'):
                    self.character.react(self.character_epoch,value.get('reaction'))
            if self.token is not None:value={**value,'token':self.token}
            await self.send(value)
        return EarlyReactions(self.s,self.store,key,input_id,current,emit,mock=self.mock,dialogue=self.dialogue_reactions)
    async def set_mic_muted(self, muted):
        self.mic_muted = muted
        if muted and self.monitor:
            if self.monitor.continuation:
                await self.cancel('MIC_MUTED')
            else:
                await self.stop_monitor()
        if muted and self.phase in ('opening', 'armed', 'listening') and not self.audio_end:
            self.end_reason = 'MIC_MUTED'
            await self.cancel('MIC_MUTED')

    def stop_listening_face(self):
        if self.listening_face:
            self.listening_face.notify.stop()
            self.listening_face = None

    def update_listening_face(self, value):
        face = self.listening_face
        if not face:
            return
        face.transcript(value)
        if (self.early and self.early.face_prefix
                and not normalized(value['text']).startswith(self.early.face_prefix)):
            self.early.face_prefix = None
            face.notify(dict(kind='listen_signal', cue='revise', at_ms=face.position))

    async def start_audio(self, input_id, language, *, dell_device=None, end_mode='manual', listening_face='off',
                          duplex=False):
        if self.mic_muted:return
        if end_mode not in ('auto', 'manual', 'handsfree'):
            raise EdgeError('INVALID_END_MODE')
        if language not in CONVERSATION_LANGUAGES:
            raise EdgeError('INVALID_INPUT_LANGUAGE')
        if listening_face not in FACE_MODES or (listening_face != 'off' and language != 'ja-JP'):
            raise EdgeError('INVALID_LISTENING_FACE')
        if type(duplex) is not bool:
            raise EdgeError('INVALID_DUPLEX_MODE')
        if self.initiative and self.phase in ('responding','generated'):
            await self.cancel('HUMAN_INPUT')
        self.allowed()
        await self.stop_capture()
        self.capture_id = input_id
        self.duplex = duplex
        self.face_mode = listening_face
        self.input_source = 'windows' if dell_device is None else 'dell'
        self.end_mode = end_mode
        self.input_language = self.conversation_language = language
        key = self._prepare_audio(input_id)
        if dell_device is None:
            if self.onset:
                self.phase = 'armed'
                await self.send({'kind':'armed','input_id':input_id})
            else:
                await self.start_stt(key, input_id, language)
        else:
            self.phase = 'opening'
            self.capture_pending.clear()
            self.capture_task = asyncio.create_task(self.capture_dell(key, input_id, language, dell_device))

    def _prepare_audio(self, input_id, *, prefix='', previous=None, buffered_bytes=0):
        listening_face = self.face_mode
        language, end_mode = self.input_language, self.end_mode
        key = self.prepare(input_id, 'audio', b'')
        self.prefix, self.recognized = prefix, ''
        self.resume_from = previous
        if previous and self.luna:
            self.luna_prefix = prefix
        self.monitor = None
        if listening_face != 'off':
            self.listening_face = ListeningFace(listening_face,
                FaceSender(input_id, lambda: self.input_current(key), self.send))
        self.end_reason = None
        handsfree = end_mode == 'handsfree'
        # CPUのマイク試験は録音中に途中認識が届かない。続きの短い一節を
        # 単独で閉じず、文面がない場合の無音判定と同じ余裕を取る。
        silence_ms = max(1500, self.end_silence_ms) if self.mic_trial and previous else self.end_silence_ms
        self.endpoint = SpeechEndpoint(silence_ms, local_onset=handsfree,
                                       japanese=language == 'ja-JP',
                                       adaptive=self.s.voice_speculative,
                                       preview=self.s.voice_adaptive_preview,
                                       prefix=prefix if previous else '') if end_mode != 'manual' else None
        self.onset = SpeechOnset(self.s.handsfree_onset_dbfs, wait_for_quiet=self.wait_for_quiet) if handsfree and not previous else None
        self.wait_for_quiet = False
        # 前半のSTT確定を待っていた間の、長さを確認済みの音声だけ別枠で収める。
        self.queue = asyncio.Queue(maxsize=16 + (buffered_bytes+3199)//3200)
        self.audio_end = False
        self.audio_size = self.power = 0
        self.hash = hashlib.sha256()
        self.flow = self.observer.start(2) if self.observer and self.input_source == 'dell' else None
        self.evaluate('start',input_id,self.inbox.session,source=self.input_source,end_mode=end_mode,language=language,settings=self.s)
        local = self.local_speech(language)
        if local and self.evaluation:
            self.evaluate('update',tts_voice=local.voice)
        if self.evaluation and self.mic_trial:
            self.evaluate('update', stt_model='faster-whisper-base-cpu', llm_model='fixed-check',
                          classify_delivery=False, adaptive_preview=False,
                          provenance=('synthetic_fixture' if self.evaluation.config.provenance == 'synthetic_fixture'
                                      else 'offline_mic_trial'))
        if previous:
            self.evaluate('update', resumed_from=previous)
        return key

    async def stop_capture(self):
        return await microphone.stop_capture(self)

    async def stop_monitor(self):
        return await microphone.stop_monitor(self)

    async def monitor_audio(self, data):
        """自動終話後の音声は、再発声が確定するまで端末内にだけ保持する。"""
        return await microphone.monitor_audio(self, data)

    def flush_capture(self, input_id):
        return microphone.flush_capture(self, input_id)

    async def capture_dell(self, key, input_id, language, device):
        return await microphone.capture_dell(self, key, input_id, language, device, open_device=open_microphone)

    async def start_stt(self, key, input_id, language, initial=b''):
        return await audio_input.start_stt(self, key, input_id, language, initial)

    def _start_reactions(self, key, language):
        return audio_input.start_reactions(self, key, language)

    async def finish_capture(self, input_id, reason):
        return await audio_input.finish_capture(self, input_id, reason)

    async def audio_chunk(self, input_id, data):
        return await audio_input.audio_chunk(self, input_id, data)

    def accept_pcm(self, input_id, data, *, source, captured_ms=None):
        return audio_input.accept_pcm(self, input_id, data, source=source, captured_ms=captured_ms)
    async def end_audio(self, input_id, *, reason='client_end'):
        return await audio_input.end_audio(self, input_id, reason=reason)
    async def audio_run(self,key,language):
        with self.store.voice_input_connection():
            # 判定タスクにもこの入力専用の接続を継承させる。各書き込みの
            # コミット、送信前の使用枠確認と失効確認は従来どおり独立して行う。
            if self.s.voice_cohost_preview and self.input_current(key):
                self._start_reactions(key, language)
            await self._recognize_and_respond(key, language)

    async def _recognize_and_respond(self, key, language):
        return await recognition.recognize(self, key, language, endpoint_factory=SpeechEndpoint)

    def select_language(self,language):
        if language not in CONVERSATION_LANGUAGES:raise EdgeError('INVALID_INPUT_LANGUAGE')
        self.conversation_language=language

    async def start_text(self,input_id,text,*,language=None):
        if language is not None and language not in CONVERSATION_LANGUAGES:
            raise EdgeError('INVALID_INPUT_LANGUAGE')
        text=clean(text,1000)
        if self.initiative and self.phase in ('responding','generated'):
            await self.cancel('HUMAN_INPUT')
        key=self.prepare(input_id,'text',text.encode());self.phase='responding'
        if language is not None:self.conversation_language=language
        self.task=asyncio.create_task(self.respond(text,self.conversation_language))
    def current(self,token):
        return self.fence.current(token) and not self.cancelled.is_set() and not self.closed
    def source_current(self,turn):
        if self.followup and not self.store.can_initiate(self.followup,self.s.mode):
            return False
        with self.store.connect() as db:
            row=db.execute('SELECT t.status,s.is_deleted,s.raw_purged_at FROM conversation_turns t JOIN source_events s ON s.id=t.source_event_id WHERE t.turn_id=?',(turn,)).fetchone()
        return bool(row and row[0] not in ('cancelled','source_removed','source_expired') and row[1]==0 and row[2] is None)
    async def respond(self, text, language, *, lead=None, draft=None):
        return await response.respond(self, text, language, lead=lead, draft=draft)

    def played(self,token,frames):
        if self.monitor and self.monitor.continuation:return False
        if self.phase!='generated' or not self.current(token) or type(frames) is not int or frames!=self.expected_frames or not self.source_current(token['turn_id']):return False
        self.store.chunk_claimed(token['turn_id'],0)
        accepted=self.store.played(token['turn_id'],scope=self.s.mode,memory_enabled=self.s.memory_enabled,memory_ttl_days=self.s.memory_ttl_days,
            memory_capacity=self.s.memory_queue_size,memory_policy=self.memory.policy,memory_model=self.memory.model,memory_min_confidence=self.s.memory_min_confidence,
            relationship_enabled=self.s.memory_enabled and self.s.relationship_enabled,developer_id=self.s.developer_id,
            remember_tastes=bool(self.character),unspoken_hooks=self.character.hooks_for(self.key) if self.character else None)
        if accepted:
            if not self.initiative:
                if self.generated_asked is None:self.recent_questions.clear()
                else:self.recent_questions.append(self.generated_asked)
            self.inbox.finish(self.receipt,'played');self.phase='played'
            self.monitor = None
            if self.capture_task and not self.capture_task.done():
                self.capture_task.cancel()
            self.stop_listening_face()
            self.evaluate('update',outcome='played',played_server_ms=time.monotonic()*1000)
            if self.review_input:
                job, audio = self.review_input
                self.review_input = None
                self.analyzer.review.played(job, self.evaluation.rows[self.key]['transcript'], audio)
            if self.early is not None:self.early.stop()
            if self.s.memory_enabled:self.memory.wake()
            if self.character:
                turn = token['turn_id']
                exchange = self.store.followup_exchange(turn,self.viewer,self.s.mode) if self.s.character_initiative_enabled and not self.initiative else None
                self.character.played(self.key,turn,self.viewer,exchange,initiative=self.initiative)
                if not self.initiative:self.memory.offer_character(token['turn_id'])
        return accepted
    async def cancel(self,reason='DEVELOPER_CANCELLED', *, keep_capture=False):
        self.review_input = None
        self.stop_listening_face()
        previous=self.phase;self.cancelled.set();token=self.token;input_id=self.input_id
        self.monitor = None
        if not keep_capture:
            await self.stop_capture()
        self.capture_pending.clear()
        self.onset=None
        if self.early is not None:await self.early.close()
        self.fence.cancel();self.phase='cancelled'
        if previous!='played':
            if self.key and previous!='failed':self.records.state(self.key,'cancelled',reason)
            if token:self.store.cancel_turn(token['turn_id'])
            if self.receipt:self.inbox.finish(self.receipt,'cancelled',reason)
        if self.task and not self.task.done():self.task.cancel();await asyncio.gather(self.task,return_exceptions=True)
        self.evaluate('end',self.end_reason or reason)
        if previous not in ('played','failed'):
            self.evaluate('update',outcome='interrupted' if reason=='SESSION_CLOSED' else 'cancelled',error=reason)
        self.key=None;self.receipt=None;self.token=None
        if self.character:self.character.cancel()
        if keep_capture:return
        await self.send({'kind':'reaction_reset','input_id':input_id})
        await self.send({'kind':'cancelled','code':reason,'input_id':input_id})
    async def close(self):
        if self.closed:return
        self.closed=True;await self.cancel('SESSION_CLOSED');self.inbox.close();await asyncio.to_thread(self.memory.close)
        if self.character:self.character.dispose()

    async def maybe_initiate(self):
        if (not self.character or not self.s.character_initiative_enabled or self.closed
                or self.phase not in ('idle','played') or self.task and not self.task.done()):return False
        thread = self.character.take_followup()
        if not self.store.can_initiate(thread,self.s.mode):
            return False
        input_id=uuid.uuid4().hex
        text=thread.message
        self.prepare(input_id,'text',text.encode())
        self.followup=thread
        self.initiative=True;self.phase='responding'
        await self.send({'kind':'initiative','input_id':input_id,'topic':thread.topic,
                         'sample_rate':self.output_rate(self.conversation_language)})
        self.task=asyncio.create_task(self.respond(text,self.conversation_language))
        return True
