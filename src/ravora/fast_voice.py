"""Streaming developer conversations with durable calls, playback fencing and memory."""
import asyncio
from array import array
from collections import deque
from contextlib import aclosing
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import re
import threading
import time
from types import SimpleNamespace
import uuid

from ravora.comments import Comment,CommentInbox,clean
from ravora.dell_microphone import open_microphone
from ravora.input_records import InputRecords
from ravora.edge_grpc import EdgeClients,EdgeError,pcm_wave
from ravora.early_reaction import EarlyReactions, normalized
from ravora.listening_face import FaceSender, ListeningFace, MODES as FACE_MODES, listening_expression
from ravora.host_pipeline import PhrasePause, VoiceLead, asks_for_reply, continuation_request, turn_cue
from ravora.developer_identity import viewer_key
from ravora.memory_worker import MemoryWorker
from ravora.relationships import viewer_details_supplied
from ravora.persona import storage_direction
from ravora.persona import (AVATAR_NAME, DEVELOPER_SPEAKER, JAPANESE_QUESTION_WINDOW, asked_listener_in_japanese,
                           conversation_prompt, japanese_question_direction, listener_instruction)
from ravora.providers import ProviderError
from ravora.conversation_grounding import current_evidence, dialogue_evidence, followup_subject, opening_evidence
from ravora.safety import TurnFence
from ravora.voice_activity import QuietSpeech
from ravora.voice_resume import ReplyMonitor
from ravora.settings import CONVERSATION_LANGUAGES, streaming_voice
from ravora.semantic_memory import load_speech_background
from ravora.conversation import SentenceBuffer
from ravora.ray_character import CharacterError,CharacterRuntime,PublicDecoder,PublicOutput,public_prompt
from ravora.dialogue_router import DialogueRoute
from ravora.ray_memory import claim_hook


def error_code(exc):
    if isinstance(exc,(EdgeError,ProviderError,CharacterError)):return str(exc)
    code=getattr(exc,'code',None)
    if isinstance(code,int):return 'PROVIDER_HTTP_'+str(code)
    return {'TimeoutError':'TURN_DEADLINE','DeadlineExceeded':'PROVIDER_DEADLINE','ServiceUnavailable':'PROVIDER_CONNECTION_FAILED',
        'CancelledError':'TURN_CANCELLED'}.get(type(exc).__name__,'VOICE_PIPELINE_FAILED')


_INVITE = re.compile(r'(?:ください|くれる|もらえる|お願い|聞かせて|教えて|どう思う|どうかな|'
                     r'できますか|てほしい|て欲しい|どうですか|どうする|いいですか)(?:よ|ね|かな)?[。！!？?]?$')
_THINKING = re.compile(r'(?:っけ|だろう|かな|よね|というか|待って(?:よ|ね)?|なくてもいい)[。？?…]*$')
_CONTINUING = re.compile(r'(?:えー*っ?と|あの[ーね]?|うーん|その|つまり|けど|だけど|'
                         r'途中|から|ので|とか|例えば|それで|待って(?:ね|よ)?|[をがはもとに、,])[。！!…]*$')


class SpeechEndpoint:
    """Per-input speech activity, measured on the captured 16 kHz audio timeline."""

    def __init__(self, silence_ms, *, local_onset=False, japanese=False, adaptive=False, preview=False,
                 prefix=''):
        self.silence_ms = silence_ms
        self.local_onset = local_onset
        self.event_ms = -1
        self.speech_ended = False
        self.last_loud_ms = 0 if local_onset else None
        self.has_text = False
        self.japanese = japanese
        self.adaptive = adaptive
        self.pause = PhrasePause(120 if preview else 200) if adaptive and japanese else None
        self.prefix = prefix + ' ' if prefix and preview and self.pause else ''
        self.resumed_request = False
        self.changed_at = self.previous_change = None
        self.interim = ''
        self.stable = False
        self.segment_final = False
        self.heard_until = -1
        self.last_end = ''
        self.repeated_end = False
        self.short_split = False
        self.quiet_speech = QuietSpeech() if self.pause else None

    @property
    def diagnostics(self):
        detector = self.quiet_speech
        return dict(silero=bool(detector and detector.model),
                    quiet_voice_ms=detector.added_ms if detector else 0,
                    ignored_bursts=detector.ignored_bursts if detector else 0)

    def split_here(self):
        if self.quiet_speech:
            self.quiet_speech.split = True
            self.short_split = bool(self.last_loud_ms and self.last_loud_ms < 8000)

    def transcript(self, message, end_ms):
        text = message.get('text', '').strip()
        if not text:
            return
        self.has_text = True
        if self.interim != text:
            prefix = self.interim.rstrip('。？！!?')
            self.previous_change = self.changed_at if prefix and text.startswith(prefix) else None
            self.changed_at = end_ms
        self.interim = text
        self.heard_until = end_ms
        ending = text.rstrip('。！!？?')[-6:]
        self.repeated_end = len(ending) >= 4 and self.last_end == ending
        self.last_end = ending
        self.segment_final = message.get('segment_final') is True
        self.stable = self.segment_final or (message.get('stability') or 0) >= .8
        if self.prefix:
            self.resumed_request = (text.startswith(self.prefix)
                                    and continuation_request(text[len(self.prefix):], stable=self.stable))

    def observe_samples(self, end_ms, samples, power):
        if not self.japanese:
            self.observe_pcm(end_ms, power, len(samples))
            return
        # Preserve a quiet tail inside a 100 ms network packet. A later voiced
        # window always vetoes an earlier END, even inside the same packet.
        for pos in range(0, len(samples), 160):
            block = samples[pos:pos+160]
            stop = end_ms - (len(samples)-pos-len(block))/16
            self.observe_pcm(stop, sum(x*x for x in block), len(block), block)

    def activity(self, event):
        offset = event['offset_ms']
        if offset < self.event_ms:
            return
        self.event_ms = offset
        self.speech_ended = event['type'] == 'SPEECH_ACTIVITY_END'

    def observe_pcm(self, end_ms, power, samples, block=None):
        # Local energy vetoes a late cloud END if the speaker has already resumed.
        voiced = power >= samples * (32768 * .01) ** 2  # -40 dBFS RMS
        if self.quiet_speech and block is not None:
            quiet = end_ms - (self.last_loud_ms or end_ms)
            voiced = self.quiet_speech.observe(block, power, quiet, end_ms, voiced)
        if self.pause:
            if (voiced and self.resumed_request and self.last_loud_ms is not None
                    and end_ms - self.last_loud_ms >= self.pause.minimum_ms):
                # 弱い語尾で区切りが立たない場合も、再発声後は新しい認識を待つ。
                self.resumed_request = False
            self.pause.feed(end_ms, voiced, samples / 16)
        if voiced:
            self.last_loud_ms = end_ms

    def recognizer_behind(self, end_ms):
        """長い無音中にも未確定部分が伸びる場合、STTのみ閉じて残りを受け取る。"""
        voice = self.last_loud_ms
        if (not self.pause or not self.pause.active or not voice or voice < 8000
                or len(self.interim) < 100 or self.segment_final or self.stable
                or not self.quiet_speech.model or self.quiet_speech.waiting(end_ms)
                or self.quiet_speech.probability >= .20 or end_ms - voice < 650
                or self.previous_change is None or self.previous_change < voice + 300
                or self.changed_at - self.previous_change < 60 or end_ms - self.changed_at > 150):
            return False
        tail = self.interim.rstrip('。').rsplit('。', 1)[-1]
        return bool(tail and turn_cue(tail) != 'wait' and not _THINKING.search(tail)
                    and not _CONTINUING.search(tail))

    def can_finish_segment(self, end_ms, draft_text):
        """長尺の分割認識で、末尾の無音待ちと最後のSTT区間の確定を重ねられるか。

        入力停止・発話許可には使わない。呼出側は入力を継続し、再発声時は
        保持した末尾を次の認識区間へ渡し、全文を再照合する必要がある。
        """
        # 短い言い直しは先読みができても認識を分割しない。再訂正も同じ入力へ送る。
        if self.prefix and (self.last_loud_ms or 0) < 8000:
            return False
        # Long complete requests already have a draft and a stable transcript
        # window. Closing only the first RPC does not end capture.
        minimum_quiet = 400 if self.last_loud_ms and self.last_loud_ms >= 8000 and len(self.interim) >= 100 else 550
        if (not self.pause or self.quiet_speech.burst_start is not None or self.quiet_speech.attack_power is not None
                or not self.last_loud_ms or not self.interim or not draft_text
                or self.changed_at is None or end_ms - self.changed_at < 120
                or self.heard_until < self.last_loud_ms - 100
                or end_ms - self.last_loud_ms < minimum_quiet
                or ' '.join(self.interim.split()) != draft_text):
            return False
        tail = self.interim.rstrip('。').rsplit('。', 1)[-1]
        cue = turn_cue(tail)
        if cue == 'wait' or _CONTINUING.search(tail) or (_THINKING.search(tail) and cue != 'request'):
            return False
        if cue == 'feedback':
            return self.speech_ended and self.event_ms >= self.last_loud_ms
        return bool(cue == 'request' or _INVITE.search(tail) or asks_for_reply(tail)
                    or re.search(r'(?:[てで]よ|[てで]るの[？?])[。？！!?]?$', tail))

    def can_prepare_voice(self, end_ms, text):
        """マイクの停止や認識の確定を待たずに、破棄可能な端末内合成を始められるか。"""
        if (not self.pause or not self.last_loud_ms
                or (not self.pause.active and end_ms-self.last_loud_ms < 200)
                or not text or not self.interim or self.changed_at is None
                or self.heard_until < self.last_loud_ms - 100
                or ' '.join(self.interim.split()) != text
                or self.quiet_speech.waiting(end_ms)):
            return False
        cue = turn_cue(text)
        if cue == 'wait' or _CONTINUING.search(text) or (_THINKING.search(text) and cue != 'request'):
            return False
        if not (self.resumed_request or cue in ('request', 'feedback') or asks_for_reply(text) or _INVITE.search(text)
                or self.segment_final or self.can_finish_segment(end_ms, text)):
            return False
        return self.stable or self.repeated_end or end_ms - self.changed_at >= 120

    def end_reason(self, end_ms):
        # Short requests are frequently followed by a correction after a breath.
        # STT can already finish in parallel; do not hand the floor over yet.
        if self.short_split and self.last_loud_ms and end_ms - self.last_loud_ms < 1050:
            return None
        if self.quiet_speech and self.quiet_speech.waiting(end_ms):
            return None
        if self.speech_ended:
            pause = self.silence_ms
            reason = 'speech_activity_end'
        elif self.last_loud_ms is not None and (self.has_text or self.local_onset):
            # A noise-triggered hands-free input may receive neither text nor activity events.
            pause = max(1500, 2 * self.silence_ms)
            reason = 'transcript_silence' if self.has_text else 'onset_silence'
        else:
            return None
        if self.japanese and self.has_text:
            tail = self.interim.rstrip('。').rsplit('。', 1)[-1]
            thinking = _THINKING.search(tail)
            incomplete = _CONTINUING.search(tail)
            voiced_until = self.last_loud_ms or 0
            fresh = self.heard_until >= voiced_until - 100
            long_turn = voiced_until >= 8000 or len(self.interim) >= 40
            setup = incomplete and (voiced_until >= 800 or re.search(r'えっと|うーん|待って|あのー', tail))
            explicit = _INVITE.search(tail)
            question = re.search(r'(?:ですか|ますか|[てで]るの)[？?]$', tail)
            if self.adaptive and voiced_until > 0:
                # 発話権を渡す前に、言い直しの余地を残す。仮案の準備は別に進める。
                quiet = end_ms - voiced_until
                # 区切り後の80ms未満の単発音にも仮案は失効させる。
                # 長尺で、終了通知と直近の認識が揃う場合のみ、待機の起点を戻せる。
                burst = self.pause.before_burst
                short_burst = (long_turn and burst is not None and quiet >= 450
                               and end_ms - burst >= 850 and self.speech_ended
                               and self.event_ms >= burst and self.heard_until >= voiced_until)
                if quiet < 850 and not short_burst:
                    return None
                settled = self.changed_at is not None and end_ms-self.changed_at >= 180
                current = self.heard_until >= voiced_until and (self.stable or self.changed_at >= voiced_until)
                # 完結した依頼の直後に弱い語末が残る場合も、クラウドの終了を照合する。
                if fresh and self.speech_ended and self.event_ms >= voiced_until and (self.stable or self.resumed_request):
                    current = True
                cue = turn_cue(tail) if self.pause.active or self.segment_final else ''
                if cue == 'wait':
                    thinking = True
                # 話し直した後の中止などは、対応する音声終了通知も待つ。
                resumed = (self.resumed_request and self.pause.count and quiet >= 850
                           and self.speech_ended and self.event_ms >= voiced_until)
                if (settled and current and not incomplete and len(tail) >= 4
                        and (not thinking or cue == 'request')
                        and (resumed or explicit or question or cue == 'request' or asks_for_reply(tail)
                             or re.search(r'(?:お願いし(?:ます|たい)|[てで]よ)[。？！!?]?$', tail))):
                    if self.speech_ended and self.event_ms >= voiced_until:
                        return 'speech_activity_end'
                    return 'request_silence'
                # 長い説明に続く評価は、クラウドの区間確定と終了通知の両方を待つ。
                if (cue == 'feedback' and self.segment_final and settled and current
                        and self.speech_ended and self.event_ms >= voiced_until):
                    return 'speech_activity_end'
                if quiet < 850:
                    return None
                # 短い返事は文字数だけで長い独白と扱わない。クラウドの区間確定も必要。
                if (self.pause.active and voiced_until < 8000 and quiet >= 1200
                        and self.segment_final and settled and current and self.speech_ended
                        and self.event_ms >= voiced_until and not (thinking or incomplete)):
                    return 'speech_activity_end'
                # STTの古い末尾を再発声後の終話に流用しない。
                if self.heard_until < voiced_until:
                    pause = max(pause, 1600)
                if long_turn or thinking or setup:
                    # 発話の初めに待つよう言って考え込んだ場合も、途中の間を保つ。
                    waiting = thinking and re.search(r'待って|えー*っ?と|うーん', self.interim[-40:])
                    pause = max(pause, 3000 if long_turn or waiting or voiced_until >= 3000 else 1600)
            elif (fresh and len(tail) >= 4 and not (incomplete or thinking)
                    and (self.stable or (self.speech_ended and self.repeated_end))
                    and (explicit or question) and (self.speech_ended or self.event_ms < 0)):
                # Cloud END can include its own hangover. Count the already
                # observed quiet frames once, never before the latest local voice.
                if self.last_loud_ms and end_ms - self.last_loud_ms >= (360 if explicit else 500):
                    return reason
            elif long_turn or (fresh and (thinking or setup)):
                # A long explanation may contain full sentences and several
                # seconds of thinking. Do not take a VAD break as a handover.
                pause = max(pause, 3000 if long_turn or voiced_until >= 3000 else 1600)
        if end_ms - max(self.event_ms, self.last_loud_ms or 0) >= pause:
            return reason
        return None


class EarlyFinish:
    """先に閉じた認識区間と、その後の音声。再発声がなければ音声は破棄する。"""
    def __init__(self, mark):
        self.mark = mark
        self.resumed = False
        self.decided = asyncio.Event()
        self.audio = asyncio.Queue()
        self.task = None

    async def frames(self):
        while (value := await self.audio.get()) is not None:
            yield value


class SpeechOnset:
    """Keep 240 ms of local PCM and require 80 ms of consecutive voiced energy."""
    def __init__(self, threshold_dbfs, *, wait_for_quiet=False, sample_rate=16000):
        samples = sample_rate // 50
        self.frame_bytes = samples * 2
        self.frame_power_threshold = samples * 32768**2 * 10**(threshold_dbfs / 10)
        self.history = deque(maxlen=12)
        self.pending = bytearray()
        self.voiced = 0
        self.quiet_needed = 10 if wait_for_quiet else 0
        self.texture = deque(maxlen=4)
        self.texture_threshold = samples * (32768 * 10 ** ((threshold_dbfs-7)/20))**2

    def feed(self, data, *, visual=False):
        self.pending.extend(data)
        while len(self.pending) >= self.frame_bytes:
            frame = bytes(self.pending[:self.frame_bytes])
            del self.pending[:self.frame_bytes]
            self.history.append(frame)
            samples = array('h', frame)
            if __import__('sys').byteorder != 'little':
                samples.byteswap()
            loud = sum(x*x for x in samples) >= self.frame_power_threshold
            if visual:
                # 起動直後の低域の衝撃だけで顔が反応しないよう、4窓中2窓で差分の強さも確認。
                self.texture.append(sum((b-a)**2 for a,b in zip(samples,samples[1:])) >= self.texture_threshold)
            if self.quiet_needed:
                # If STT rejected a still-open utterance, do not submit its tail as a new one.
                self.quiet_needed = 10 if loud else self.quiet_needed - 1
                if not self.quiet_needed:
                    self.history.clear()
                continue
            self.voiced = self.voiced + 1 if loud else 0
            if self.voiced >= 4 and (not visual or sum(self.texture)>=2):
                return b''.join(self.history) + bytes(self.pending)
        return None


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
        task = self.capture_task
        if task is None or task is asyncio.current_task():
            return
        self.capture_task = None
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def stop_monitor(self):
        watch, self.monitor = self.monitor, None
        if watch:
            watch.clear.set()
            await self.stop_capture()
            await self.send({'kind':'monitor_ended', 'input_id':self.input_id})

    async def monitor_audio(self, data):
        """自動終話後の音声は、再発声が確定するまで端末内にだけ保持する。"""
        watch = self.monitor
        if not watch or not self.input_current(self.key) or self.mic_muted:
            return
        if not data or len(data) > 6400 or len(data) % 2:
            raise EdgeError('INPUT_AUDIO_LIMIT')
        was_pending = bool(watch.continuation)
        watch.feed(data)
        if not watch.continuation:
            if watch.position >= 60000:
                await self.stop_monitor()
            return
        if not was_pending:
            if self.active_draft:
                self.active_draft.lead.resumed()
                self.active_draft.discard()
            self.stop_listening_face()
            if self.early:
                self.early.stop()
            self.evaluate('event', {'kind':'voice_resumed', 'offset_ms':watch.position})
        # 前半の確定が遅れても、追加の入力1回分まで音声を受け続ける。
        # 未確定の前半に答えたり、末尾だけに答えたりしない。
        if len(watch.continuation) > self.max_input_seconds*32000:
            await self.cancel('INPUT_AUDIO_LIMIT')
            return
        if not self.recognized:
            return
        previous, prefix = self.key, self.recognized
        buffered_end_ms = time.monotonic()*1000
        old, next_id = self.input_id, uuid.uuid4().hex
        # 取消の通知を重い後片付けより先に送る。音声・表示・旧ACKを同時に失効。
        self.cancelled.set()
        self.fence.cancel()
        await self.send({'kind':'resumed', 'input_id':old, 'next_id':next_id,
                         'offset_ms':watch.position})
        await self.cancel('VOICE_RESUMED', keep_capture=True)
        if self.closed or self.mic_muted:
            return
        buffered = bytes(watch.continuation)
        key = self._prepare_audio(next_id, prefix=prefix, previous=previous, buffered_bytes=len(buffered))
        await self.start_stt(key, next_id, self.input_language, initial=buffered)
        if not self.input_current(key):
            return
        for pos in range(0, len(buffered), 3200):
            chunk = buffered[pos:pos+3200]
            # 認識待ちの音声は最後に届いた時刻から逆算し、待った時間も評価に含める。
            captured = buffered_end_ms - (len(buffered)-pos-len(chunk))/32
            self.accept_pcm(next_id, chunk, source=self.input_source, captured_ms=captured)
        if self.audio_size == self.max_input_seconds*32000:
            await self.finish_capture(next_id,'duration_limit')

    def flush_capture(self, input_id):
        # Only the incomplete final sample, if any, is discarded at release.
        size = len(self.capture_pending) & ~1
        if size:
            self.accept_pcm(input_id, bytes(self.capture_pending[:size]), source='dell')
            del self.capture_pending[:size]

    async def capture_dell(self, key, input_id, language, device):
        # The WebSocket remains responsive while the device opens. Reserve STT only after PCM arrives.
        chunk_bytes = self.s.voice_input_chunk_ms * 32
        limit = self.max_input_seconds * 32000
        loop = asyncio.get_running_loop()
        reason = 'duration_limit'
        try:
            async with open_microphone(device) as stream:
                first = await asyncio.wait_for(stream.readexactly(min(640, chunk_bytes)), 2)
                if self.onset:
                    self.phase = 'armed'
                    await self.send({'kind':'armed','input_id':input_id})
                    buffered = self.onset.feed(first)
                    while buffered is None:
                        buffered = self.onset.feed(await asyncio.wait_for(stream.readexactly(640), 2))
                    first = buffered
                    self.onset = None
                await self.start_stt(key, input_id, language, initial=first)
                if not self.input_current(key):
                    return
                self.capture_pending.extend(first)
                while len(self.capture_pending) >= chunk_bytes:
                    self.accept_pcm(input_id, bytes(self.capture_pending[:chunk_bytes]), source='dell')
                    del self.capture_pending[:chunk_bytes]
                deadline = loop.time() + self.max_input_seconds
                while self.input_current(key):
                    if self.audio_end:
                        if not self.monitor:
                            break
                        block = await asyncio.wait_for(stream.readexactly(640), 2)
                        await self.monitor_audio(block)
                        if key != self.key:
                            key, input_id = self.key, self.input_id
                            deadline = loop.time() + self.max_input_seconds
                        continue
                    if self.audio_size == limit:
                        break
                    size = min(chunk_bytes, limit - self.audio_size) - len(self.capture_pending)
                    if not size:
                        self.flush_capture(input_id)
                        if self.endpoint:
                            detected = self.endpoint.end_reason(self.audio_size / 32)
                            if detected:
                                await self.finish_capture(input_id, detected)
                        continue
                    if loop.time() >= deadline:
                        break
                    try:
                        async with asyncio.timeout_at(min(deadline, loop.time() + 2)):
                            data = await stream.read(size)
                    except TimeoutError:
                        if loop.time() >= deadline:
                            break
                        raise
                    if not data:
                        raise EdgeError('DELL_MIC_UNAVAILABLE')
                    self.capture_pending.extend(data)
            if self.input_current(key) and not self.audio_end:
                await self.finish_capture(input_id, reason)
        except Exception as exc:
            if self.input_current(self.key) and self.capture_task is asyncio.current_task():
                code = ('DELL_MIC_UNAVAILABLE' if isinstance(exc, (TimeoutError, EOFError, OSError))
                        else error_code(exc))
                await self.cancel(code)
        finally:
            self.capture_pending.clear()

    async def start_stt(self, key, input_id, language, initial=b''):
        self.phase = 'listening'
        self.reflex=SpeechOnset(self.s.handsfree_onset_dbfs) if language=='ja-JP' and not self.listening_face else None
        if initial and self.reflex and self.reflex.feed(initial,visual=True) is not None:
            # SpeechOnset.feed の連続4フレーム検出直後。RPC・台帳準備を待たせない。
            self.reflex=None
            await self.send({'kind':'listen_onset','input_id':input_id})
            if not self.input_current(key):return
        elif initial and self.reflex:
            # 同じ先頭サンプルを STT 送信キューで二重に数えない。
            self.reflex=SpeechOnset(self.s.handsfree_onset_dbfs)
        # Reserve the maximum duration before an open-ended microphone RPC.
        # Actual transmitted duration is separately retained in diagnostics, never refunded.
        trial = self.mic_trial
        self.records.prepare_audio(key,SimpleNamespace(duration=self.max_input_seconds),self.s,
                                   'local_cpu' if trial else 'cloud_speech_grpc',
                                   'faster-whisper-base' if trial else self.s.voice_stt_model)
        if not self.mock and not self.records.dispatch(key,self.s):
            code = self.records.info(key)['code']
            self.phase = 'failed'
            self.audio_end = True
            self.evaluate('end',code)
            self.evaluate('update',outcome='held',error=code)
            await self.send({'kind':'error','input_id':input_id,'code':code})
            return
        if self.mock:self.records.state(key,'simulated')
        if not self.s.voice_cohost_preview:
            self._start_reactions(key, language)
        self.task=asyncio.create_task(self.audio_run(key,language))
        await self.send({'kind':'listening','input_id':input_id})

    def _start_reactions(self, key, language):
        if self.s.early_reaction_enabled:
            self.early=self.make_reactions(key,self.input_id)
            self.early.japanese_voice = language == 'ja-JP' and (not self.mock or self.listening_face is not None)
            self.early.short_face = bool(self.listening_face and self.listening_face.mode in ('early','preview')
                                         and self.s.early_reaction_max_requests == 2)
            self.early.warm_final_connection()

    async def finish_capture(self, input_id, reason):
        key = self.key
        await self.end_audio(input_id, reason=reason)
        if self.input_current(key):
            await self.send({'kind':'capture_ended','input_id':input_id,'reason':reason,
                             'monitor':bool(self.monitor), 'duplex':self.duplex})

    async def audio_chunk(self, input_id, data):
        if self.mic_muted:return
        # 音声デバイスを開き直さずに入力IDだけを交代する。遅延した別録音の
        # パケットは引き継がない。
        if self.input_source == 'windows' and input_id == self.capture_id:
            input_id = self.input_id
        # Windows may have PCM in flight when the server seals an automatic input.
        if self.input_source == 'windows' and self.endpoint and self.audio_end and input_id == self.input_id:
            await self.monitor_audio(data)
            return
        if self.phase == 'armed':
            if self.input_source != 'windows' or input_id != self.input_id:
                raise EdgeError('MIC_SOURCE_MISMATCH')
            if not data or len(data) > 6400 or len(data) % 2:
                raise EdgeError('INPUT_AUDIO_LIMIT')
            data = self.onset.feed(data)
            if data is None:
                return
            self.onset = None
            await self.start_stt(self.key, input_id, self.input_language, initial=data)
            if self.phase != 'listening':
                return
            while len(data) > 3200:
                self.accept_pcm(input_id, data[:3200], source='windows')
                data = data[3200:]
        limit = self.max_input_seconds * 32000
        if self.endpoint and 0 < len(data) <= 6400 and len(data) % 2 == 0:
            data = data[:limit-self.audio_size]
        self.accept_pcm(input_id, data, source='windows')
        if self.endpoint:
            reason = self.endpoint.end_reason(self.audio_size / 32)
            if reason or self.audio_size == limit:
                await self.finish_capture(input_id, reason or 'duration_limit')

    def accept_pcm(self,input_id,data,*,source,captured_ms=None):
        if source!=self.input_source:raise EdgeError('MIC_SOURCE_MISMATCH')
        if input_id!=self.input_id or self.phase!='listening' or self.audio_end:raise EdgeError('STALE_MIC_AUDIO')
        if not data or len(data)%2 or len(data)>6400 or self.audio_size+len(data)>self.max_input_seconds*32000:raise EdgeError('INPUT_AUDIO_LIMIT')
        samples=array('h');samples.frombytes(data)
        if __import__('sys').byteorder!='little':samples.byteswap()
        power=sum(x*x for x in samples)
        self.power+=power;self.audio_size+=len(data);self.hash.update(data)
        if self.endpoint:self.endpoint.observe_samples(self.audio_size/32,samples,power)
        try:self.queue.put_nowait(data)
        except asyncio.QueueFull:raise EdgeError('INPUT_BACKPRESSURE_LIMIT') from None
        self.evaluate('pcm',data,captured_ms=captured_ms)
        if self.listening_face:
            detector = self.endpoint.quiet_speech if self.endpoint else None
            speech = detector.probability if detector and detector.model else None
            self.listening_face.feed(samples, speech_probability=speech)
    async def end_audio(self,input_id,*,reason='client_end'):
        if self.mic_muted:return
        if self.monitor and input_id == self.input_id and reason == 'client_end':
            if self.monitor.continuation:
                await self.cancel('DEVELOPER_CANCELLED')
            else:
                await self.stop_monitor()
            return
        if (self.input_source=='dell' or self.endpoint) and input_id==self.input_id and self.audio_end:return
        if input_id!=self.input_id or self.phase!='listening' or self.audio_end:raise EdgeError('STALE_MIC_END')
        if self.input_source=='dell':self.flush_capture(input_id)
        self.audio_end=True;self.end_reason=reason
        audio = self.evaluate('end',reason)
        rms=(self.power/max(1,self.audio_size//2))**.5/32768
        if self.audio_size<6400 or rms<self.s.stt_min_rms:
            if self.end_mode=='handsfree' and reason in ('duration_limit','client_end'):
                self.wait_for_quiet=True
            await self.cancel('NO_SPEECH');return
        try:self.queue.put_nowait(None)
        except asyncio.QueueFull:raise EdgeError('INPUT_BACKPRESSURE_LIMIT') from None
        self.phase='transcribing'
        if self.listening_face:
            self.listening_face.seal()
        if (self.analyzer and audio and self.input_language == 'ja-JP' and not self.mock
                and self.evaluation.rows[self.key]['pcm_sha256'] == self.hash.hexdigest()):
            self.review_input = (self.analyzer.start(audio), audio)
        if (self.s.voice_resume and self.endpoint and self.input_language == 'ja-JP'
                and reason not in ('client_end', 'duration_limit')):
            self.monitor = ReplyMonitor(self.s.handsfree_onset_dbfs)
        else:
            await self.stop_capture()
    async def audio_run(self,key,language):
        with self.store.voice_input_connection():
            # 判定タスクにもこの入力専用の接続を継承させる。各書き込みの
            # コミット、送信前の使用枠確認と失効確認は従来どおり独立して行う。
            if self.s.voice_cohost_preview and self.input_current(key):
                self._start_reactions(key, language)
            await self._recognize_and_respond(key, language)

    async def _recognize_and_respond(self,key,language):
        begin=time.monotonic();input_id=self.input_id;early=self.early
        def lookup(text):
            if not self.s.memory_enabled:
                return ()
            owner=viewer_key('developer-mock' if self.mock else 'developer',self.s.developer_id)
            notes,_=self.store.conversation_memories(owner,text,self.s)
            return [item['memory_id'] for item in notes]
        lead=VoiceLead(lookup, adaptive=self.s.voice_adaptive_preview) if language=='ja-JP' and early else None
        draft=None
        if (lead and self.s.voice_speculative and self.s.monthly_reply_llm_usd
                and not self.mock and self.character and isinstance(self.clients,EdgeClients)
                and getattr(self.clients.generate,'ray_public_output',False)):
            from ravora.fast_draft import FastDraft
            draft=FastDraft(self,key,lead)
            if self.s.voice_classify_delivery and self.s.voice_parallel_delivery:
                from ravora.voice_delivery import ParallelDelivery
                lead.delivery = ParallelDelivery(self, key)
        def prepare_draft(text,estimate):
            nonlocal draft
            if lead.attempts>1:draft=draft.renew()
            self.active_draft = draft
            if self.listening_face:
                self.listening_face.preparing_reply(text)
            if not self.listening_face or self.listening_face.mode != 'preview':
                return draft.prepare(text,estimate,classify=self.s.voice_classify_delivery)

            async def show_checked_expression(active):
                candidate = await active.prepare(text,estimate,classify=self.s.voice_classify_delivery)
                face = self.listening_face
                # 本文の閉じ引用符ではまだ早い。構造と発話の検査がすべて済んだ一案に限る。
                if (face and candidate is draft and candidate is not None and candidate.valid
                        and candidate.current() and lead.binding and lead.binding[0] == text
                        and self.token is None and not candidate.speech.reply.corrected):
                    face.preview(text, candidate.speech.final.expression)
                return candidate
            return show_checked_expression(draft)
        local_overlap = bool(self.s.voice_local_overlap and draft and self.local_speech(language) is not None)
        manual_preview = bool(local_overlap and self.s.voice_cohost_preview and self.end_mode == 'manual')
        # 手動時は入力側に endpoint を取り付けない。無音はSTTの区切りにだけ使う。
        energy = self.endpoint or SpeechEndpoint(800, japanese=True, adaptive=manual_preview,
                                                  preview=self.s.voice_adaptive_preview)
        detector = energy if self.endpoint or manual_preview else None
        sent=0
        stopped_at=None
        reflex=self.reflex
        self.reflex=None
        def defer_reaction():
            # 続きの依頼が完結した時点で新たに途中判定を始めると、同じ文で
            # 確定判定と競合する。既に走っている判定には訂正を伝え続ける。
            return energy.prefix and not early.partial_started and (self.audio_end or energy.resumed_request)
        def react_to_pause(message):
            # 話し直しでは、前半の確定文字数を足している。取り消した発話だけで
            # 表情を再判定すると、後から届いた表情が新しい案の文脈を変えてしまう。
            if energy.prefix and (defer_reaction() or message.get('final_chars', 0) <= len(energy.prefix)):
                return
            early.offer_pause(message)
        def consider(update=False):
            if not lead or not self.input_current(key):return
            if self.monitor and self.monitor.continuation:return
            if energy.pause:
                lead.checkpoint(energy.pause, sent, react_to_pause)
            if not draft:return
            if lead.metrics.get('draft_result') == 'voice_resumed' and not draft.discarded:
                if self.listening_face:self.listening_face.withdraw()
                draft.discard()
            after=0 if stopped_at is None else (time.monotonic()-stopped_at)*1000
            hint = early.delivery.get('partial') if self.s.voice_classify_delivery else None
            lead.offer(sent,sent-(energy.last_loud_ms or sent)+after,stopped_at is not None,
                       hint,prepare_draft,update=update,pause=energy.pause,
                       continuation=not self.audio_end and energy.resumed_request)
            if (self.s.voice_adaptive_preview and local_overlap and lead.binding
                    and not draft.discarded and not draft.audio_allowed.is_set()
                    and not (split and split.resumed)
                    and energy.can_prepare_voice(sent, lead.binding[0])):
                draft.prime_pause(lead.binding[0])
        # The file upload limit remains independent of the live streaming limit.
        stream_limit = {'max_seconds': self.max_input_seconds} if self.max_input_seconds > 30 else {}
        billing_usage = {}
        onset_settings = {'handsfree_onset_dbfs':self.s.handsfree_onset_dbfs} if self.end_mode=='handsfree' else {}
        queue=self.queue
        split=None
        overlap = local_overlap and detector is not None

        tail_check = None
        if overlap and self.endpoint and self.s.voice_tail_check:
            from ravora.voice_tail import TailCheck
            tail_check = TailCheck(self, key, input_id, lead)

        def prime():
            # 入力キューを最後まで消費し、再発声がないときに限る。
            if not overlap or stopped_at is None or (split and split.resumed):
                return
            latest = lead.latest
            if latest and latest.get('segment_final'):
                draft.prime_local(latest['text'], 'primary_final')
            elif (latest and tail_check and not draft.audio_allowed.is_set()
                  and tail_check.matches(latest['text'], energy.last_loud_ms)):
                draft.prime_local(latest['text'], 'tail_agreement')
            elif (manual_preview and not split and latest and len(latest['text']) >= 100
                  and energy.last_loud_ms and sent - energy.last_loud_ms >= 200
                  and 0 <= sent - lead.position <= 300 and lead.position >= energy.last_loud_ms
                  and turn_cue(latest['text']) != 'wait' and asks_for_reply(latest['text'])):
                # 停止操作の後、質問の語尾まで届いていればローカル音声だけ先行できる。
                # STTの訂正や推定・文脈の相違があれば確定時の照合で捨てる。
                draft.prime_local(latest['text'], 'stopped_question')

        async def arrive(value):
            nonlocal sent,stopped_at,reflex
            if value is None:
                stopped_at=time.monotonic()
                consider()
                prime()
                return
            sent+=len(value)/32
            if tail_check and not split:
                tail_check.add(value)
            if reflex and reflex.feed(value,visual=True) is not None:
                reflex=None
                if self.input_current(key) and not self.audio_end:
                    await self.send({'kind':'listen_onset','input_id':input_id})
            if lead and (draft or energy.pause):
                if not self.endpoint:
                    samples=array('h')
                    samples.frombytes(value)
                    energy.observe_samples(sent,samples,0)
                if split and not split.resumed and (energy.last_loud_ms or 0)>split.mark:
                    # 手動入力はこのフレームで初めて音量を観測する。直後の停止でも取りこぼさない。
                    split.resumed=lead.metrics['stt_resumed']=True
                    lead.resumed()
                    lead.latest=None
                    split.decided.set()
                consider()
                if tail_check and not split and not self.audio_end:
                    tail_check.consider(sent, energy, lead.latest, prime)
        def can_finish_early():
            # 再発声分を送れない場合は閉じない。手動では長い依頼の末尾だけを対象にする。
            if not draft or not detector or self.audio_end:
                return False
            if manual_preview and (sent < 8000 or len(energy.interim) < 100):
                return False
            settled = lead.binding and energy.can_finish_segment(sent,lead.binding[0])
            behind = not manual_preview and not settled and energy.recognizer_behind(sent)
            if not (settled or behind) or not self.records.can_dispatch(
                    self.max_input_seconds-int(sent/1000), self.s):
                return False
            if behind:
                lead.metrics['stt_close_for_lag'] = True
            return True
        async def keep_listening():
            try:
                while True:
                    value=await queue.get()
                    await arrive(value)
                    if value is None:
                        await emit({'kind':'input_complete','input_seconds':sent/1000})
                        return
                    split.audio.put_nowait(value)
            finally:
                split.audio.put_nowait(None)
                split.decided.set()
        async def frames():
            nonlocal split
            while True:
                value=await queue.get()
                await arrive(value)
                if value is None:return
                yield value
                if can_finish_early():
                    split=EarlyFinish(sent)
                    energy.split_here()
                    lead.metrics['stt_early_finish_ms']=round(sent)
                    split.task=asyncio.create_task(keep_listening())
                    return
        async def emit(value):
            if self.input_current(key):
                if value.get('kind')=='input_complete' and split and not self.audio_end:return
                if value.get('kind')=='stt_activity':
                    self.evaluate('event',{'kind':'stt_activity','type':value.get('type'),'offset_ms':value.get('offset_ms')})
                    if detector and not self.audio_end:detector.activity(value)
                    return
                if value.get('kind')=='stt_partial':
                    if self.prefix:
                        if not value['text'].strip():
                            return
                        value = {**value, 'text':self.prefix+' '+value['text'],
                                 'final_chars':len(self.prefix)+1+value.get('final_chars',0)}
                    # 先に閉じた区間の遅い結果を、その後の発声まで聞き取ったものとして扱わない。
                    offset = value.pop('fixed_until_ms', None)
                    if tail_check and not split:
                        tail_check.observe(offset)
                    first_part = split and not value.pop('tail',False)
                    if first_part and split.resumed:
                        return  # 遅着した前半の結果を、訂正後の仮案には使わない。
                    limit=split.mark if first_part else float('inf')
                    if detector and not self.audio_end:detector.transcript(value,min(limit,self.audio_size/32))
                    if self.listening_face:self.update_listening_face(value)
                    if early is not None and not defer_reaction():
                        early.offer(value)
                    if lead:
                        lead.observe(value,min(limit,sent))
                        consider(True)
                        if tail_check and not split and not self.audio_end:
                            tail_check.consider(sent, energy, value, prime)
                        prime()
                await self.send({**value,'input_id':input_id,'stt_elapsed_ms':(time.monotonic()-begin)*1000})
        async def transcribe_rest(prefix):
            """再発声後の認識。時刻と文面は発話全体のものに直してから渡す。"""
            async def emit_rest(value):
                kind=value.get('kind')
                if kind=='input_complete':return
                if kind=='stt_activity':value={**value,'offset_ms':value['offset_ms']+split.mark}
                if kind=='stt_partial':
                    if value['text'].strip():
                        energy.quiet_speech.words = True
                    value={**value,'text':prefix+' '+value['text'],'final_chars':len(prefix)+1+value.get('final_chars',0),'tail':True}
                await emit(value)
            seconds=self.max_input_seconds-int(split.mark/1000)
            rest,_=self.records.create(hashlib.sha256((input_id+':rest').encode()).hexdigest()[:32],'audio',b'')
            self.records.prepare_audio(rest,SimpleNamespace(duration=seconds),self.s,'cloud_speech_grpc',self.s.voice_stt_model)
            if not self.records.dispatch(rest,self.s):raise EdgeError(self.records.info(rest)['code'] or 'STT_SESSION_LIMIT')
            billing={};started=time.monotonic();state,code='completed',None
            try:
                value,_=await self.clients.transcribe_frames(split.frames(),emit_rest,model=self.s.voice_stt_model,
                    timeout=self.s.stt_timeout,language=language,billing_usage=billing,**stream_limit)
                return value
            except BaseException as exc:
                code=error_code(exc)
                if code=='STT_NO_FINAL_TRANSCRIPT':
                    # 咳や物音だけなら、先に確定した文面をそのまま使う。
                    state='empty'
                    tail = energy.quiet_speech
                    if tail.words or tail.speech_ms >= 100:
                        # Do not answer the pre-correction request when the rest is unresolved.
                        raise
                    # 追加区間が無発話と確認できてから、確定済みの前半だけで新しく作り直す。
                    # 破棄済みの音声や判定を復活させない。
                    lead.observe(dict(text=prefix, final_chars=len(prefix), segment_final=True), sent)
                    consider(True)
                    return ''
                state='outcome_unknown' if 'CONNECTION' in code or 'DEADLINE' in code else 'failed'
                raise
            finally:
                self.records.usage(rest,{'local_diagnostics':{**billing,'part_of':key,'offset_ms':split.mark}},(time.monotonic()-started)*1000)
                self.records.state(rest,state,code,language=language)
        try:
            text,diagnostics=await self.clients.transcribe_frames(frames(),emit,model=self.s.voice_stt_model,
                timeout=self.s.stt_timeout,language=language,billing_usage=billing_usage,**stream_limit)
            if split:
                if manual_preview:
                    draft.prime_segment(text, split)
                await split.decided.wait()
                if split.resumed:
                    if self.luna and self.input_current(key):
                        self.luna_prefix = ' '.join((self.prefix+' '+text).split())
                    text=' '.join(part for part in (text,await transcribe_rest(text)) if part)
                    if len(text)>1000:raise EdgeError('STT_TRANSCRIPT_TOO_LONG')
                await split.task
                diagnostics.update(early_finish_ms=split.mark,resumed_after_finish=split.resumed)
            if (self.input_source=='dell' or detector) and not self.audio_end:raise EdgeError('STT_ENDED_BEFORE_INPUT')
            if self.prefix:
                if not text.strip():
                    raise EdgeError('STT_NO_FINAL_TRANSCRIPT')
                text = self.prefix + ' ' + text
                if len(text) > 1000:
                    raise EdgeError('STT_TRANSCRIPT_TOO_LONG')
                diagnostics['resumed_from'] = self.resume_from
            if detector:diagnostics.update(detector.diagnostics)
            diagnostics.update(**billing_usage,**onset_settings,input_source=self.input_source,end_mode=self.end_mode,end_reason=self.end_reason,
                actual_audio_seconds=self.audio_size/32000,pcm_sha256=self.hash.hexdigest(),reserved_audio_seconds=self.max_input_seconds)
            self.records.usage(key,{'local_diagnostics':diagnostics},(time.monotonic()-begin)*1000)
            self.evaluate('update',transcript=clean(text,1000),stt_complete_server_ms=time.monotonic()*1000,stt_pcm_sha256=self.hash.hexdigest())
            with self.store.connect() as db:db.execute('UPDATE developer_inputs SET payload_sha256=? WHERE id=?',(self.hash.hexdigest(),key))
            self.recognized = clean(text,1000)
            if self.monitor and self.monitor.continuation:
                return
            if self.listening_face:self.update_listening_face({'text':clean(text,1000),'segment_final':True})
            if early is not None:early.seal(clean(text,1000))
            if not self.input_current(key):return
            await self.respond(clean(text,1000),language,lead=lead,draft=draft)
            early=None  # respond owns final reaction cleanup once it accepts the transcript.
        except BaseException as exc:
            code=error_code(exc)
            if self.key==key:
                self.evaluate('end',self.end_reason or code)
                self.evaluate('update',outcome='empty' if code=='STT_NO_FINAL_TRANSCRIPT' else 'failed',error=code)
            if self.input_current(key):
                if self.end_mode=='handsfree' and (not self.audio_end or self.end_reason in ('duration_limit','client_end')):
                    self.wait_for_quiet=True  # The rejected input may still be audible.
                self.audio_end=True  # Discard browser PCM already in flight while cleanup runs.
                self.phase='failed'
                state='outcome_unknown' if 'CONNECTION' in code or 'DEADLINE' in code else 'failed'
                self.records.state(key,'empty' if code=='STT_NO_FINAL_TRANSCRIPT' else state,code)
            if early is not None:
                await early.close()
                early=None
            self.records.usage(key,{'local_diagnostics':{**billing_usage,**onset_settings,'input_source':self.input_source,'end_mode':self.end_mode,
                'end_reason':self.end_reason,'actual_audio_seconds':self.audio_size/32000,
                'reserved_audio_seconds':self.max_input_seconds}},(time.monotonic()-begin)*1000)
            if self.key==key and self.phase=='failed' and not self.cancelled.is_set() and not self.closed:
                await self.stop_capture();await self.send({'kind':'reaction_reset','input_id':input_id})
                await self.send({'kind':'error','code':code,'input_id':input_id})
        finally:
            if split and not split.task.done():
                split.task.cancel()
                await asyncio.gather(split.task,return_exceptions=True)
            if tail_check:await tail_check.close()
            if lead:await lead.close()
            if draft:await draft.close()
            if self.active_draft is draft:self.active_draft = None
            if early is not None and not self.input_current(key):await early.close()
            if self.key == key and self.phase == 'failed' and self.monitor:
                await self.stop_monitor()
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
    async def respond(self,text,language,*,lead=None,draft=None):
        key=self.key;input_id=self.input_id;begin=time.monotonic();token=None;tasks=[];stop=asyncio.Event();queue=asyncio.Queue(maxsize=4);errors=[];reply=[];audio=bytearray()
        failure=None
        host_reply = None
        adopted = None
        delivery_job = lead.delivery if lead else None
        metrics={'profile':'fast_streaming','first_text_ms':None,'first_pcm_ms':None,'characters':0,'pcm_packets':0,'provider_requests':0}
        try:
            comment=Comment('ray-initiative' if self.initiative else 'developer-mock' if self.mock else 'developer',
                self.inbox.session,input_id,'ray' if self.initiative else self.s.developer_id,'Ray' if self.initiative else 'Developer',text,time.time())
            if self.inbox.put(comment)!='queued':raise EdgeError('INPUT_NOT_QUEUED')
            selected=self.inbox.take()
            if not selected or selected['receipt']!=comment.receipt:raise EdgeError('INPUT_QUEUE_MISMATCH')
            _,viewer=self.inbox.claimed(comment.receipt);token=self.fence.begin(uuid.uuid4().hex);self.token=token;turn=token['turn_id']
            if not self.inbox.bind(comment.receipt,turn):raise EdgeError('COMMENT_NO_LONGER_AVAILABLE')
            self.receipt=comment.receipt;self.viewer=viewer;self.phase='responding'
            if self.character:
                self.character_epoch=self.character.begin(key,text,initiative=self.initiative,viewer=viewer,opening=self.followup)
                # begin() incorporates the final transcript; preserve the face already shown while listening.
                if self.early and self.early.value:
                    self.character.react(self.character_epoch,self.early.value['reaction'])
            self.memory.wake()
            self.records.state(key,'accepted',language=language,source=comment.receipt)
            self.evaluate('update',turn_id=turn,transcript=text,outcome='responding')
            developer_speaker=self.store.start(turn,self.s.mode+':'+viewer,text,developer_id=self.s.developer_id)
            if self.review_input:
                from ravora.emotion_review import eligible
                if not developer_speaker or language != 'ja-JP' or not eligible(text):
                    self.review_input = None
            if self.early is None:self.early=self.make_reactions(key,input_id)
            self.early.bind(turn)
            sample_rate = self.output_rate(language)
            packet_bytes = sample_rate * 2 // 10  # 100 ms
            metrics['sample_rate'] = sample_rate
            await self.send({'kind':'turn','input_id':input_id,'token':token,'sample_rate':sample_rate,
                             'text':'' if self.initiative else text})
            route = DialogueRoute()
            if self.character:
                route_history = await asyncio.to_thread(self.store.history,self.s.mode+':'+viewer,4,turn_id=turn)
                route_history += self.store.opening_history(self.character,self.character_epoch,self.s.mode)
                route = self.character.route(self.character_epoch,text,route_history,initiative=self.initiative)
            rag = route.allow_retrieval(metrics, text)
            owner_lookup = (developer_speaker and self.s.memory_enabled and self.s.context_enabled
                            and getattr(self.store, 'needs_reference', lambda _: False)(text))
            semantic_enabled=rag and self.s.memory_enabled and self.s.semantic_memory_mode!='off'
            candidates = ()
            if semantic_enabled:
                self.early.semantic_viewer=viewer
                lookup=time.monotonic()
                candidates=await asyncio.to_thread(self.store.episode_candidates,viewer,text,scope=self.s.mode,
                    limit=self.s.semantic_candidate_limit,max_chars=self.s.semantic_max_chars)
                metrics['semantic_lookup_ms']=round((time.monotonic()-lookup)*1000,3)
                metrics['semantic_candidates']=len(candidates)
                if self.s.semantic_memory_mode=='jev':self.early.candidates=candidates
                self.early.previous_message=self.store.semantic_previous_message(viewer,scope=self.s.mode,turn_id=turn) if candidates else ''
            if not self.initiative:
                self.early.finalize(text)
            metrics['memory_wait_ms'] = 0.0
            decision_deadline=time.monotonic()+self.s.semantic_wait_ms/1000
            elapsed=lambda:(time.monotonic()-begin)*1000
            async def emit(value):
                if self.current(token):await self.send({**value,'token':token,'input_id':input_id,'server_elapsed_ms':elapsed()})
            def prepare(provider,operation,model,*,local=False):
                call=self.store.prepare_call(turn,provider,operation,{'profile':'fast_streaming'},model=model,mode='local' if local else self.s.mode)
                if not self.current(token) or not self.source_current(turn):
                    self.store.call_state(call,'cancelled_before_send');raise EdgeError('TURN_CANCELLED')
                if provider=='gemini' and not self.mock and self.s.monthly_reply_llm_usd:return call
                self.store.call_state(call,'dispatched' if not self.mock else 'simulated',attempted=not self.mock)
                if not self.mock and not local:metrics['provider_requests']+=1
                return call
            def prepare_reply():
                if self.luna is None:
                    return prepare('gemini','stream_generate',self.s.gemini_model)
                if not self.current(token) or not self.source_current(turn):
                    raise EdgeError('TURN_CANCELLED')
                return self.luna.prepare(self.store,turn,'voice_reply')
            def failed(call,exc):
                code=error_code(exc);unknown='CONNECTION' in code or 'DEADLINE' in code or code=='TURN_CANCELLED'
                self.store.call_state(call,'outcome_unknown' if unknown else 'failed',code=code)
            async def put(value):
                while not stop.is_set():
                    try:await asyncio.wait_for(queue.put(value),.1);return
                    except TimeoutError:pass
            async def generate():
                nonlocal host_reply,adopted
                call=None
                usage={}
                generation_started=False
                try:
                    if getattr(self.store, 'console_allowance', None) is not None:
                        from ravora.developer_reference import held
                        if held(text):
                            if draft:
                                draft.discard()
                            metrics['private_input_held'] = True
                            line = ('個人情報や投稿の内容は扱わないようにしているの。' if language == 'ja-JP'
                                    else 'I keep sensitive details and viewer messages private.')
                            output = PublicOutput(line,'neutral','none')
                            reply.append(line)
                            metrics.update(characters=len(line),first_text_ms=elapsed(),public_output_ready_ms=elapsed())
                            await emit({'kind':'character_action',**output.action()})
                            await emit({'kind':'text','text':line})
                            await put(output)
                            return
                    # Bound the final JEV wait independently of provider setup.
                    wait_started=time.monotonic()
                    if self.early.candidates:
                        try:await asyncio.wait_for(self.early.final_done.wait(),max(0,decision_deadline-wait_started))
                        except TimeoutError:pass
                        metrics['semantic_wait_ms']=round((time.monotonic()-wait_started)*1000,3)
                    arrived=self.early.semantic_ready_at
                    semantic_decision=self.early.semantic if arrived is not None and arrived<=decision_deadline else None
                    # 仮案の照合だけなら、同じ応答用にもう一度 API 呼出を登録しない。
                    # 記憶・文脈の参照を記録する前、または実際の再生成前には必ず作る。
                    if self.s.voice_cohost_preview and draft and lead.draft:
                        if not self.current(token) or not self.source_current(turn):
                            raise EdgeError('TURN_CANCELLED')
                    else:
                        call=prepare_reply()
                    notes,strategy=self.store.conversation_memories(viewer,text,self.s,judgment=semantic_decision) if rag else ([], 'dialogue_gate')
                    notes = self.store.prior_viewer_notes(notes,viewer,self.s.mode,turn)
                    if lead:
                        prefetched = lead.candidates(text)
                        metrics['voice_lead'] = lead.metrics
                        lead.metrics['revalidated'] = sum(n['memory_id'] in (prefetched or ()) for n in notes)
                    if rag and metrics['knowledge_rag'] != 'explicit_recall' and developer_speaker:
                        notes+=self.store.developer_banter_memory(viewer,self.s)
                    metrics['memory_strategy']=strategy
                    if semantic_enabled:
                        self.store.record_semantic_retrieval(turn,text,candidates,semantic_decision,used=semantic_decision is not None)
                    if notes and not call:
                        call=prepare_reply()
                    self.store.record_retrievals(turn,notes,context_prepared=True,strategy=strategy,call_id=call)
                    metrics['memory_ids']=[x['memory_id'] for x in notes]
                    def read_context():
                        if not (owner_lookup or (rag and self.s.memory_enabled and self.s.context_enabled)):return []
                        return self.store.recall_context(viewer,text,scope=self.s.mode,developer_id=self.s.developer_id,
                            limit=self.s.context_max_items,max_chars=self.s.context_max_chars,turn_id=turn)
                    history,context=load_speech_background(self.s,text,bool(self.early.candidates),semantic_decision,
                        lambda:self.store.history(self.s.mode+':'+viewer,self.s.memory_turns,turn_id=turn),
                        (lambda: []) if owner_lookup else read_context,selected=notes)
                    if owner_lookup:
                        context = read_context()
                    ground = dialogue_evidence(text, history) if not self.initiative and self.character else None
                    opening = (self.store.opening_history(self.character,self.character_epoch,self.s.mode)
                               if self.followup is None else [])
                    if not ground and not history and not self.initiative and followup_subject(text) == '':
                        ground = opening_evidence(opening)
                    if not ground and self.character and not self.initiative and not notes and not candidates:
                        ground = current_evidence(text, history)
                    def grounded_output(output):
                        if ground:
                            if ground.mode == 'public_opening':
                                if opening_evidence(self.store.opening_history(self.character,self.character_epoch,self.s.mode)) != ground:
                                    raise EdgeError('CONVERSATION_GROUNDING_SOURCE_REVOKED')
                            elif ground.mode not in ('current_turn', 'unresolved_reference'):
                                fresh, _ = load_speech_background(self.s,text,bool(self.early.candidates),semantic_decision,
                                    lambda:self.store.history(self.s.mode+':'+viewer,self.s.memory_turns,turn_id=turn),
                                    lambda:[],selected=notes)
                                if dialogue_evidence(text, fresh) != ground:
                                    raise EdgeError('CONVERSATION_GROUNDING_SOURCE_REVOKED')
                            wording = ground.check(output.speech, language[:2], text)
                            if wording != output.speech:
                                metrics['conversation_grounding_repaired'] = True
                                return PublicOutput(wording, output.expression, output.motion)
                        return output
                    own_detail = viewer_details_supplied(history,context,notes)
                    if self.followup is not None:
                        history = self.store.followup_history(self.followup,self.s.mode)
                        context = []
                    else:
                        history = history + opening
                    if context and not call:
                        call=prepare_reply()
                    self.store.record_context_retrievals(turn,context,call_id=call,prepared=True)
                    metrics['context_tiers']=[e['tier'] for e in context];metrics['context_items']=len(context)
                    lookup=time.monotonic()
                    background=self.store.relationship_context(viewer,scope=self.s.mode,turn_id=turn) if self.s.memory_enabled and self.s.relationship_enabled else None
                    if background is not None:
                        background['viewer_details_supplied'] = own_detail
                    metrics['relationship_lookup_ms']=round((time.monotonic()-lookup)*1000,3)
                    reaction=(self.early.value or {}).get('reaction') if semantic_decision else None
                    prompt=self.reply_prompt(language, text, spoken=developer_speaker and self.early.japanese_voice)
                    prompt+=listener_instruction(strategy,reaction)+storage_direction(text,self.s.memory_ttl_days)
                    if developer_speaker:prompt+=DEVELOPER_SPEAKER
                    delivery = None
                    classify = self.s.voice_classify_delivery
                    if classify and developer_speaker and self.early.japanese_voice and self.key == key:
                        from ravora.host_delivery import select
                        delivery = select(text, self.early.delivery.get('partial'), self.early.delivery.get('final'))
                        if delivery:
                            metrics['host_delivery'] = dict(label=delivery.label, partial=delivery.partial,
                                                           candidate=delivery.candidate, score=delivery.score)
                    if classify and self.review_input and self.key == key and not (delivery and delivery.label):
                        from ravora.emotion_review import LABELS
                        features, _ = self.analyzer.collect(self.review_input[0])
                        hint = LABELS.get(features.expression) if features else None
                        if hint:
                            prompt += f'\n声の表出候補は「{hint}」。誤認もある。言葉と文脈を優先し、分析に触れず、内心・同意・演技指示と解釈しない。'
                    character_begin=time.monotonic()
                    character_memories=self.memory.character_memories(viewer,route,text) if self.character else ()
                    hook=await asyncio.to_thread(claim_hook,self.store,self.s.mode,viewer,turn,text,
                                                 route.unspoken_hooks) if route.dialogue_policy=='SHIFT_TO_HOOK' else ''
                    plan=self.character.plan(text,character_memories,background,initiative=self.initiative,epoch=self.character_epoch,
                                             host_speaking=developer_speaker,hook=hook) if self.character else None
                    structured=bool(plan and getattr(self.clients.generate,'ray_public_output',False))
                    if (structured and developer_speaker and self.early.japanese_voice
                            and isinstance(self.clients, EdgeClients)):
                        from ravora.host_reply import HostReply
                        native = getattr(self.local_speech(language), 'native_acting', False) is True
                        if delivery_job:
                            delivery_job.offer(text, final=True)
                        host_reply = HostReply(delivery, self.s.max_reply_chars, kanon=native,
                                               focus=draft is not None or not classify, source=text,
                                               classify=classify)
                    elif delivery:
                        prompt += delivery.instruction()
                    decoder=PublicDecoder(structured=structured,buffer=SentenceBuffer(self.s.sentence_chars),plan=plan,limit=self.s.max_reply_chars) if plan else None
                    if host_reply:
                        from ravora.ray_character import PUBLIC_PROTOCOL
                        decoder.expand_wire = host_reply.expand
                        prompt += plan.instruction() + '\n' + PUBLIC_PROTOCOL + host_reply.instruction()
                    elif plan:
                        prompt=public_prompt(prompt,plan) if structured else prompt+plan.instruction()
                    if plan:
                        self.memory.character_referenced(character_memories)
                    if language=='ja-JP' and not self.initiative:
                        prompt+=japanese_question_direction(self.recent_questions, text)
                    metrics['character_prepare_ms']=round((time.monotonic()-character_begin)*1000,3)
                    metrics['llm_generate_start_ms']=round(elapsed(),3)
                    timing_args={}
                    if self.luna:
                        timing_args['luna_sent'] = self.luna_sent
                    if host_reply:
                        timing_args['host_reply'] = True
                        if self.luna:
                            timing_args['continuation'] = self.luna_continuation(text)
                        if not host_reply.classify:
                            timing_args['classify_host'] = False
                        if host_reply.focus:
                            timing_args['focus_host_tail'] = True
                            if self.luna is None and self.s.voice_hedge_ms != 1300:
                                timing_args['voice_hedge_ms'] = self.s.voice_hedge_ms
                    if ground:
                        timing_args['grounding'] = ground
                        metrics['conversation_grounding'] = ground.mode
                    if isinstance(self.clients,EdgeClients):
                        timing_args['timings']=metrics.setdefault('luna_stream' if self.luna else 'gemini_stream',{})
                        timing_args['usage']=usage
                    if not self.mock and self.s.monthly_reply_llm_usd:
                        if not isinstance(self.clients,EdgeClients):raise EdgeError('REPLY_LLM_BUDGET_MODEL_NOT_PRICED')
                        def before_send(size,output,attempts):
                            if not self.current(token) or not self.source_current(turn):raise EdgeError('TURN_CANCELLED')
                            if self.luna:
                                self.luna.dispatch(self.store,call,size,output,attempts,self.s.monthly_reply_llm_usd,
                                                   lambda: self.current(token) and self.source_current(turn))
                            else:
                                self.store.dispatch_budgeted_reply(call,size,output,attempts,self.s.monthly_reply_llm_usd)
                            metrics['provider_requests']+=1
                        timing_args['before_send']=before_send
                    pending = lead.take(text,delivery) if lead and host_reply else None
                    options = dict(prompt=prompt,history=history,grounding=ground)
                    if (pending and draft and not (notes or context or background or candidates)
                            and (draft.options is None or draft.matches(text,host_reply,options))):
                        if draft.options is not None:
                            draft.authorize()
                        candidate = await pending
                        if candidate and candidate.matches(text,host_reply,options):
                            candidate.authorize()
                            adopted = candidate
                            if call:self.store.call_state(call,'cancelled_before_send')
                            call=None
                    if draft and lead.draft:
                        lead.metrics['adopted'] = bool(adopted)
                        if not adopted:
                            if self.listening_face:self.listening_face.withdraw()
                            draft.discard()
                    if adopted:
                        stream = adopted.replay()
                    else:
                        if not call:
                            call=prepare_reply()
                        generation_started=True
                        model = self.luna.model if self.luna else self.s.gemini_model
                        stream = self.clients.generate(text,**timing_args,developer_speaker=developer_speaker,model=model,prompt=prompt,history=history,memories=notes,context=context,relationship=background,language=language)
                    async for delta in stream:
                        if not self.current(token) or not self.source_current(turn):raise EdgeError('TURN_CANCELLED')
                        if metrics['first_text_ms'] is None:metrics['first_text_ms']=elapsed()
                        if decoder:
                            outputs=decoder.feed(delta)
                            if host_reply and not adopted and (not ground or ground.mode == 'current_turn'):
                                preview = host_reply.preview_output(decoder.raw)
                                if preview and grounded_output(preview) == preview:
                                    metrics['preview_ready_ms'] = elapsed()
                                    await put(preview)
                                elif preview:
                                    host_reply.preview = None
                            for output in outputs:
                                output = grounded_output(output)
                                metrics['characters']+=len(output.speech)
                                if metrics['characters']>self.s.max_reply_chars:raise EdgeError('REPLY_CHARACTER_LIMIT')
                                metrics.setdefault('public_output_ready_ms',elapsed())
                                reply.append((' ' if reply else '')+output.speech)
                                await emit({'kind':'character_action',**output.action()})
                                await emit({'kind':'text','text':output.speech});await put(output)
                        else:
                            metrics['characters']+=len(delta)
                            if metrics['characters']>self.s.max_reply_chars:raise EdgeError('REPLY_CHARACTER_LIMIT')
                            reply.append(delta);await emit({'kind':'text','text':delta});await put(delta)
                    if decoder:
                        for output in decoder.feed('',final=True):
                            output = grounded_output(output)
                            metrics['characters']+=len(output.speech)
                            if metrics['characters']>self.s.max_reply_chars:raise EdgeError('REPLY_CHARACTER_LIMIT')
                            metrics.setdefault('public_output_ready_ms',elapsed())
                            reply.append((' ' if reply else '')+output.speech)
                            await emit({'kind':'character_action','anticipate':bool(host_reply),**output.action()})
                            await emit({'kind':'text','text':output.speech})
                            if not host_reply or not host_reply.preview:
                                await put(output)
                            if host_reply:
                                if host_reply.classify:
                                    metrics['host_delivery_selected'] = host_reply.decision
                                    metrics['host_delivery_model'] = host_reply.model_choice
                                else:
                                    metrics['host_delivery_disabled'] = True
                                if host_reply.kanon:
                                    metrics['voice_acting'] = host_reply.acting
                                metrics['host_capability_corrected'] = host_reply.corrected
                        metrics['character_state_updates']=self.character.metrics()['state_updates']
                    if call and self.luna:
                        self.luna.accept(self.store,call,usage)
                    elif call:
                        self.store.call_state(call,'accepted')
                except BaseException as exc:
                    if isinstance(exc,CharacterError):
                        self.character.format_error()
                        metrics['character_output_format_errors']=1
                        exc=EdgeError(str(exc))
                    if call and self.luna:
                        self.luna.failed(self.store,call)
                    elif call:
                        failed(call,exc)
                    errors.append(error_code(exc))
                finally:
                    if call and generation_started and not self.luna:
                        self.store.call_usage(call,usage if isinstance(self.clients,EdgeClients) else getattr(self.clients,'llm_usage',{}))
                    await put(None)
            local_voice=self.local_speech(language)
            # ローカル合成は文字数枠を使わない。Google へ切り替える時に確保する。
            deferred_reserve=bool(lead and lead.draft or local_voice)
            reservation=self.store.reserve(self.s.max_reply_chars,self.s.monthly_tts_chars) if not self.mock and not deferred_reserve else None
            tasks=[asyncio.create_task(generate())]
            call=None
            first_delta=None
            async def texts():
                if first_delta is not None:
                    yield first_delta.speech if isinstance(first_delta,PublicOutput) else first_delta
                while True:
                    value=await queue.get()
                    if value is None:
                        if errors:raise EdgeError(errors[0])
                        return
                    if self.character and not isinstance(value,PublicOutput):raise EdgeError('PUBLIC_OUTPUT_TYPE_REQUIRED')
                    yield value.speech if isinstance(value,PublicOutput) else value
            try:
                async with asyncio.timeout(self.s.turn_timeout):
                    if self.character or self.early.candidates or (not self.mock and self.s.monthly_reply_llm_usd):
                        # An unadmitted generation cannot dispatch TTS. The wire adapter also waits for text.
                        first_delta=await queue.get()
                        if first_delta is None:raise EdgeError(errors[0] if errors else 'EMPTY_GENERATED_REPLY')
                    if adopted:
                        audio_stream=adopted.audio(first_delta)
                    elif local_voice:
                        call=prepare('tts','synthesize_parts',local_voice.voice,local=True)
                        metrics['tts_route']=getattr(local_voice, 'route', 'kanon')
                        def fallback(remaining,exc):
                            nonlocal call,reservation
                            code=error_code(exc)
                            self.store.call_state(call,'failed',code=code);call=None
                            metrics.update(tts_route='google_after_local',tts_fallback=code)
                            reservation=self.store.reserve(self.s.max_reply_chars,self.s.monthly_tts_chars)
                            call=prepare('tts','streaming_synthesize',streaming_voice(self.s.voice_tts_voice,language))
                            return self.clients.synthesize_stream(remaining,language=language)
                        if host_reply and host_reply.kanon:
                            local_voice = local_voice.with_acting(lambda: host_reply.acting)
                        audio_stream=local_voice.stream(texts(),fallback)
                    else:
                        if deferred_reserve and not self.mock:
                            reservation=self.store.reserve(self.s.max_reply_chars,self.s.monthly_tts_chars)
                        call=prepare('tts','streaming_synthesize',streaming_voice(self.s.voice_tts_voice,language))
                        tts_options={'language':language} if isinstance(self.clients,EdgeClients) else {}
                        audio_stream=self.clients.synthesize_stream(texts(),**tts_options)
                    async with aclosing(audio_stream) as packets:
                        async for pcm in packets:
                            if host_reply and host_reply.preview and not audio:
                                await tasks[0]
                                if errors or reply != [host_reply.preview.speech]:
                                    raise EdgeError(errors[0] if errors else 'PUBLIC_OUTPUT_PREVIEW_MISMATCH')
                            if not self.current(token) or not self.source_current(turn):raise EdgeError('TURN_CANCELLED')
                            if len(pcm)%2 or len(audio)+len(pcm)>30*2*sample_rate:raise EdgeError('PCM_LIMIT_OR_ALIGNMENT')
                            if metrics['first_pcm_ms'] is None:
                                if self.monitor:
                                    # 息継ぎ後の立ち上がりを第一声に被せない。無音時の固定待ちはない。
                                    await asyncio.wait_for(self.monitor.clear.wait(), timeout=.6)
                                    if not self.current(token) or not self.source_current(turn):
                                        raise EdgeError('TURN_CANCELLED')
                                    if not self.duplex:
                                        await self.stop_monitor()
                                metrics['first_pcm_ms']=elapsed()
                                if host_reply and delivery_job:
                                    # 最初の送出時点で判定を固定。遅着時に演技や履歴を上書きしない。
                                    choice = delivery_job.ready(text)
                                    metrics['host_delivery_fallback'] = host_reply.decision
                                    metrics['host_delivery_parallel'] = choice
                                    if choice:
                                        host_reply.decision = choice
                                        metrics['host_delivery_selected'] = choice
                            audio.extend(pcm)
                            for index in range(0,len(pcm),packet_bytes):
                                if not self.current(token):raise EdgeError('TURN_CANCELLED')
                                await self.send_pcm(token,pcm[index:index+packet_bytes]);metrics['pcm_packets']+=1
                    await asyncio.gather(*tasks)
                if errors:raise EdgeError(errors[0])
                if not audio or not reply:raise EdgeError('EMPTY_GENERATED_REPLY')
                if call:self.store.call_state(call,'accepted')
                if reservation:self.store.usage_complete(reservation)
            except BaseException as exc:
                if call:failed(call,exc)
                raise
            if not self.source_current(turn):raise EdgeError('COMMENT_NO_LONGER_AVAILABLE')
            path=self.output/(turn+'-0.wav');path.write_bytes(pcm_wave(audio,sample_rate));self.expected_frames=len(audio)//2
            metrics['first_audio_ready_ms']=elapsed()
            self.store.record_utterance(turn,0,''.join(reply),path,self.expected_frames/sample_rate)
            # The worklet can drain a short reply while its phonemes are still being estimated.
            await emit({'kind': 'audio_end', 'frames': self.expected_frames})
            if self.phone_aligner is not None and language=='en-US':
                try:
                    aligned = await asyncio.to_thread(self.phone_aligner, ''.join(reply), bytes(audio))
                except Exception:
                    aligned = {'status': 'alignment_failed'}
                if not self.current(token) or not self.source_current(turn):
                    raise EdgeError('TURN_CANCELLED')
                metrics['phone_alignment'] = aligned['status']
                if aligned['status'] == 'aligned':
                    metrics['phone_alignment_ms'] = aligned['elapsed_ms']
                await emit({'kind': 'phonemes', **aligned})
            metrics.update(jev_requests=self.early.sequence,
                early_reaction_requests=self.early.phase_requests['partial'],final_reaction_requests=self.early.phase_requests['final'],
                early_reactions_emitted=self.early.phase_emitted['partial'])
            if adopted and adopted.tts_route:metrics.update(adopted.tts_route)
            if draft:
                lead.metrics['draft_requests'] = draft.total_requests
                metrics['provider_requests'] += draft.total_requests
            if delivery_job:
                metrics['classification_requests'] = delivery_job.requests
                metrics['provider_requests'] += delivery_job.requests
            if not self.mock:metrics['provider_requests']+=self.early.sequence
            metrics.update(total_ms=elapsed(),pcm_frames=self.expected_frames)
            if self.character:
                metrics['character']=self.character.metrics()
                with self.memory.lock:metrics['character_memory']=dict(self.memory.character_counts)
            spoken_reply=''.join(reply)
            self.generated_asked=asked_listener_in_japanese(spoken_reply) if language=='ja-JP' else None
            self.store.finish(turn,spoken_reply,'completed',metrics);self.inbox.finish(self.receipt,'generated');self.phase='generated'
            self.evaluate('update',reply=spoken_reply,backend=metrics,outcome='generated')
            await emit({'kind':'complete','metrics':metrics})
        except BaseException as exc:
            code=error_code(exc)
            if self.key==key:self.evaluate('update',outcome='failed',error=code)
            if token:
                self.store.finish(token['turn_id'],''.join(reply),'cancelled' if self.cancelled.is_set() else 'failed',metrics)
                if self.receipt:self.inbox.finish(self.receipt,'cancelled' if self.cancelled.is_set() else 'failed',code)
            if not self.cancelled.is_set():
                self.phase='failed'
                failure={'kind':'error','code':code,'input_id':input_id,'token':token}
                if metrics.get('character_output_format_errors') and code.startswith('PUBLIC_'):
                    failure['reply_rejected']=True
        finally:
            stop.set()
            for task in tasks:
                if not task.done():task.cancel()
            if tasks:await asyncio.gather(*tasks,return_exceptions=True)
            if self.early is not None and not self.input_current(key):await self.early.close()
        if failure and self.key==key and not self.cancelled.is_set():
            if self.character:self.character.cancel(event=key)
            await self.send(failure)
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
