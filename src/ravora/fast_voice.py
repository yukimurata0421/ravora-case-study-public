"""本人用の会話セッション。マイク、ターンの有効性、再生確認、取り消しを管理する。"""

import asyncio
import hashlib
import threading
import uuid
from collections import deque
from dataclasses import replace
from functools import cache
from pathlib import Path

from ravora import voice_db_trace, voice_trace
from ravora.comments import CommentInbox, clean
from ravora.dell_microphone import open_microphone
from ravora.input_records import InputRecords
from ravora.developer_identity import viewer_key
from ravora.early_reaction import EarlyReactions, normalized
from ravora.edge_grpc import EdgeClients, EdgeError
from ravora.voice.draft import VoiceLead
from ravora.listening_face import MODES as FACE_MODES
from ravora.listening_face import FaceSender, ListeningFace, listening_expression
from ravora.memory_worker import MemoryWorker
from ravora.persona import AVATAR_NAME, JAPANESE_QUESTION_WINDOW, conversation_prompt
from ravora.ray_character import CharacterRuntime
from ravora.safety import TurnFence
from ravora.settings import CONVERSATION_LANGUAGES, streaming_voice
from ravora.voice import audio_input, microphone, playback, recognition, response, utterance
from ravora.voice.capture import EarlyFinish as EarlyFinish
from ravora.voice.capture import InputFrames, SpeechOnset as SpeechOnset
from ravora.voice.endpoint import SpeechEndpoint
from ravora.voice.errors import error_code as error_code
from ravora.voice.response import _leading_quiet_frames as _leading_quiet_frames
from ravora.voice_clauses import request_focus, speaker_dialects


# 既存の再現試験が使う関数名。規則の実装は voice.utterance に集約する。
_brief_agreement = utterance.brief_agreement
_complete_revision = utterance.complete_revision
_context_question = utterance.context_question
_opening_only = utterance.opening_only
_reply_boundary = utterance.reply_boundary
_resumed_focus = utterance.resumed_focus
_resumed_statement = utterance.resumed_statement
_thinking_only = utterance.thinking_only
_closed_question = utterance.closed_question
_postposed_request = utterance.postposed_request


@cache
def _warm_owner_request():
    """最初の発声前に本人用の要求組立だけを一度通す。返り値や本文は保持しない。"""
    from ravora import jawiki
    from ravora.llm.openai.voice import build

    # 資料・セッション・送信クライアントを使わず、遅延importと正規表現の準備を済ませる。
    with jawiki.bind():
        build(
            '冬の朝は何が好き？',
            'ja-JP',
            host=True,
            acting=True,
            classify=False,
            focus=True,
            private_voice=True,
            owner_trial='B3',
        )


class FastVoiceSession:
    def __init__(
        self,
        settings,
        store,
        output,
        clients,
        send_json,
        send_pcm,
        *,
        mock=False,
        phone_aligner=None,
        dialogue_reactions=False,
        end_silence_ms=800,
        evaluation=None,
        owner_pause=False,
    ):
        self.s = replace(settings, mode='offline' if mock else 'cloud', comment_source='developer')
        self.conversation_language = self.s.voice_input_language
        self.recent_questions = deque(maxlen=JAPANESE_QUESTION_WINDOW)
        self.generated_asked = None
        self.prompts = {
            lang: conversation_prompt(
                self.s.persona, self.s.persona_file, reply_style=self.s.reply_style, language=lang
            )
            for lang in CONVERSATION_LANGUAGES
        }
        self.spoken_prompt = (
            conversation_prompt(
                self.s.persona,
                self.s.persona_file,
                reply_style=self.s.reply_style,
                language='ja-JP',
                spoken_cohost=True,
            )
            if self.s.voice_cohost_preview
            else None
        )
        self.store = store
        self.output = Path(output)
        self.clients = clients
        self.send = send_json
        self.send_pcm = send_pcm
        self.mock = mock
        self.luna = getattr(clients, 'luna', None) if isinstance(clients, EdgeClients) else None
        if self.luna is not None:
            from ravora.llm.openai.voice import settings_for_voice

            self.s = settings_for_voice(self.s)
            if (
                owner_pause
                and not mock
                and getattr(self.luna, 'owner_trial', None) == 'B3'
                and getattr(self.luna, 'early_dispatch', False)
                and getattr(store, 'console_allowance', None)
            ):
                _warm_owner_request()
        self.mic_trial = bool(mock and getattr(clients, 'mic_trial', False))
        self.phone_aligner = phone_aligner
        self.dialogue_reactions = dialogue_reactions
        inbox_type = getattr(store, 'private_inputs', CommentInbox)
        self.inbox = inbox_type(
            store,
            capacity=settings.comment_queue_size,
            ttl=settings.comment_ttl,
            scope=self.s.mode,
            relationships_enabled=self.s.memory_enabled and self.s.relationship_enabled,
        )
        self.records = InputRecords(
            store,
            self.inbox.session,
            'mock' if mock else 'cloud',
            reaction_limit=self.s.early_reaction_max_requests,
        )
        self.memory = MemoryWorker(store, self.s)
        self.memory.wake()
        self.fence = TurnFence()
        self.token = None
        self.playout = self.cut_confirmation = None
        self.task = None
        self.phase = 'idle'
        self.input_id = None
        self.key = None
        self.receipt = None
        self.viewer = None
        self.expected_frames = 0
        self.cancelled = threading.Event()
        self.queue = None
        self.audio_end = False
        self.audio_size = 0
        self.power = 0
        self.hash = None
        self.closed = False
        self.early = None
        self.jev_link = None
        self.listening_face = None
        self.capture_task = None
        self.input_source = None
        self.capture_pending = bytearray()
        self.monitor = self.capture_id = self.resume_from = None
        self.prefix = self.recognized = ''
        self.luna_prefix = ''
        self.luna_sent = set()
        self.duplex = False
        self.owner_pause = owner_pause
        self.face_mode = 'off'
        self.active_draft = None
        self.end_silence_ms = end_silence_ms
        self.endpoint = None
        self.onset = None
        self.end_reason = None
        self.wait_for_quiet = False
        self.mic_muted = False
        self.evaluation = evaluation
        self.observer = self.flow = self.movie = None
        self.analyzer = self.review_input = None
        self.character = (
            CharacterRuntime(
                idle_seconds=self.s.character_idle_seconds, max_initiatives=self.s.character_max_initiatives
            )
            if self.s.character_enabled
            else None
        )
        self.character_epoch = 0
        self.initiative = False
        self.followup = None

    @property
    def session_memory(self):
        return bool(
            self.owner_pause
            and self.input_source == 'dell'
            and not self.mock
            and not self.initiative
            and getattr(self.luna, 'early_dispatch', False)
            and self.s.memory_enabled
            and self.s.context_enabled
            and getattr(self.store, 'console_allowance', None)
        )

    @property
    def nano_step_ms(self):
        model = self.recognizer
        step = getattr(model, 'chunk_ms', None)
        if (
            getattr(model, 'model', None) == 'cohere-transcribe-2.0-nano'
            and getattr(getattr(model, 'engine', None), 'fixed_frames', 0) == 801
            and type(step) is int
        ):
            return step
        return None

    def open_trace(self, source, previous=False):
        if self.observer is not None:
            parent = self.flow.number if previous and self.flow else 0
            self.flow = self.observer.start(source, parent)
            interval = getattr(self.recognizer, 'chunk_ms', 0)
            # 旧記録で80はNemotronを指す。8秒幅のNanoは1000+周期として区別する。
            if self.nano_step_ms is not None:
                interval += 1000
            self.flow.mark(
                'route',
                interval if type(interval) is int else 0,
                0 if self.mock else (1 if self.luna else 2),
                self.s.voice_input_chunk_ms,
            )
            voice_db_trace.policy(self.store, self.flow)
            if parent:
                self.flow.mark('resume', parent)

    def evaluate(self, method, *args, **kwargs):
        if self.evaluation is not None:
            return self.evaluation.call(method, self.key, *args, **kwargs)

    def local_speech(self, language):
        return self.clients.local_speech(language) if isinstance(self.clients, EdgeClients) else None

    def reply_prompt(self, language, text, *, spoken):
        extra = ''
        # The dedicated voice request supplies its own style. Do not fetch
        # another provider's prompt or broadcast history for this route.
        if (
            self.luna is None
            and language == 'ja-JP'
            and not self.mock
            and self.s.memory_enabled
            and self.s.developer_id
            and not self.initiative
        ):
            from ravora.ray_speech import conversation_choice

            owner = self.s.mode + ':' + viewer_key('developer', self.s.developer_id)
            if getattr(self, '_speech_key', None) != self.key:
                with self.store.connect() as db:
                    self._speech_choice = conversation_choice(db, owner=owner)
                self._speech_key = self.key
            if getattr(self, '_speech_choice', None):
                extra = '\n' + self._speech_choice.delivery()
        # 仮案と確定経路で、長い日本語音声にだけ同じ共演用の指示を使う。
        if (
            self.spoken_prompt
            and spoken
            and language == 'ja-JP'
            and len(text) >= 100
            and self.local_speech(language) is not None
        ):
            return self.spoken_prompt + extra
        return self.prompts[language] + extra

    @property
    def max_input_seconds(self):
        return self.s.voice_stream_max_seconds or self.s.stt_max_seconds

    def output_rate(self, language):
        return getattr(self.local_speech(language), 'sample_rate', 24000)

    @property
    def reply_model(self):
        if self.mic_trial:
            return 'fixed-check'
        return self.luna.model if self.luna is not None else self.s.gemini_model

    @property
    def recognizer(self):
        return self.clients.recognizer if isinstance(self.clients, EdgeClients) else None

    @property
    def recognition_model(self):
        if self.mic_trial and not self.recognizer:
            return 'faster-whisper-base-cpu'
        return self.recognizer.model if self.recognizer else self.s.voice_stt_model

    @property
    def pause_snapshots(self):
        return getattr(self.recognizer, 'pause_snapshots', False) is True and self.recognizer.local

    @property
    def incremental_voice(self):
        return (
            self.s.voice_adaptive_preview
            and (self.luna is not None or self.mic_trial)
            and (getattr(self.recognizer, 'append_only', False) is True or self.pause_snapshots)
            and self.recognizer.local
        )

    def public(self):
        local = self.local_speech(self.s.voice_input_language)
        return {
            'profile': 'fast_streaming',
            'avatar_name': AVATAR_NAME,
            'api_enabled': self.s.api_enabled,
            'stt_api_enabled': self.s.stt_api_enabled,
            'mic_trial': self.mic_trial,
            'local_backchannel': bool(
                self.incremental_voice
                and self.s.voice_resume
                and callable(getattr(self.recognizer, 'reply_probe', None))
            ),
            'input_language': self.s.voice_input_language,
            'stt_region': (
                'local'
                if self.mic_trial or (self.recognizer and self.recognizer.local)
                else 'openai'
                if self.recognizer
                else self.s.voice_stt_region
            ),
            'stt_model': self.recognition_model,
            'nano_step_ms': self.nano_step_ms,
            'llm_model': self.reply_model,
            'persona': self.s.persona,
            'reply_style': self.s.reply_style,
            'tts_voice': local.voice
            if local
            else streaming_voice(self.s.voice_tts_voice, self.s.voice_input_language),
            'tts_region': 'local' if local else self.s.voice_tts_region,
            'tts_pitch_semitones': 0 if self.mock or local else self.s.pitch,
            'tts_speaking_rate': 1.0 if local else self.s.speaking_rate,
            'sample_rate': self.output_rate(self.s.voice_input_language),
            'sample_rates': {lang: self.output_rate(lang) for lang in CONVERSATION_LANGUAGES},
            'input_chunk_ms': self.s.voice_input_chunk_ms,
            'jitter_buffer_ms': self.s.voice_jitter_buffer_ms,
            'handsfree_onset_dbfs': self.s.handsfree_onset_dbfs,
            'voice_resume': self.s.voice_resume,
            'adaptive_preview': self.s.voice_adaptive_preview and not self.mic_trial,
            'classify_delivery': self.s.voice_classify_delivery and not self.mic_trial,
            'max_seconds': self.max_input_seconds,
            'memory_enabled': self.s.memory_enabled,
            'early_reaction_enabled': self.s.early_reaction_enabled,
            'early_reaction_max_requests': self.s.early_reaction_max_requests,
            'phone_alignment': self.phone_aligner is not None,
            'mock': self.mock,
        }

    def allowed(self):
        if self.closed:
            raise EdgeError('SESSION_CLOSED')
        if not self.mock and not (self.s.api_enabled and self.s.stt_api_enabled):
            raise EdgeError('API_DISABLED')
        if (
            self.phase not in ('idle', 'played', 'failed', 'cancelled')
            or self.task
            and not self.task.done()
        ):
            raise EdgeError('DEVELOPER_BUSY')

    def prepare(self, input_id, kind, payload, *, source=3, previous=False):
        self.allowed()
        self.open_trace(source, previous)
        with voice_trace.bind(self.flow), voice_db_trace.stage(4):
            try:
                key = self.records.from_client(input_id)
                try:
                    self.records.info(key)
                except ValueError:
                    pass
                else:
                    raise EdgeError('INPUT_ALREADY_RECORDED')
                key, _ = self.records.create(input_id, kind, payload)
            except Exception:
                voice_trace.mark('failed')
                raise
        self.luna_prefix = ''
        # 下書きと本返答で共有するのはこの入力だけ。未精算でも同じ要求を再送しない。
        self.luna_sent = set()
        self.stop_listening_face()
        self.fence.cancel()
        self.token = None
        self.playout = None
        self.input_id = input_id
        self.key = key
        self.cancelled = threading.Event()
        self.receipt = None
        self.expected_frames = 0
        self.initiative = False
        self.followup = None
        self.review_input = None
        if self.character:
            self.character.cancel(keep_thread=True)
            self.character_epoch = self.character.epoch
        self.early = None
        return key

    def luna_continuation(self, text):
        """認識が確定した継ぎ目に限る。一般の空白や句読点で発話を分割しない。"""
        if self.luna_prefix and text.startswith(self.luna_prefix + ' '):
            return text[len(self.luna_prefix) + 1 :]
        return ''

    def input_current(self, key):
        return (
            self.key == key
            and not self.closed
            and not self.cancelled.is_set()
            and self.phase not in ('played', 'failed', 'cancelled')
        )

    def make_reactions(self, key, input_id):
        def current():
            return self.input_current(key) and (
                self.token is None or self.source_current(self.token['turn_id'])
            )

        async def emit(value):
            if not current():
                return
            if value.get('kind') == 'reaction':
                if self.listening_face and (
                    self.listening_face.mode != 'sound' or value.get('phase') == 'final'
                ):
                    value = {**value, 'face_reaction': listening_expression(value)}
                if (
                    self.character
                    and not value.get('visual_only')
                    and not (self.pause_snapshots and value.get('phase') == 'partial')
                ):
                    self.character.react(self.character_epoch, value.get('reaction'))
            if self.token is not None:
                value = {**value, 'token': self.token}
            await self.send(value)

        return EarlyReactions(
            self.s,
            self.store,
            key,
            input_id,
            current,
            emit,
            mock=self.mock,
            dialogue=self.dialogue_reactions,
        )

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
        if (
            self.early
            and self.early.face_prefix
            and not normalized(value['text']).startswith(self.early.face_prefix)
        ):
            self.early.face_prefix = None
            face.notify(dict(kind='listen_signal', cue='revise', at_ms=face.position))

    async def start_audio(
        self, input_id, language, *, dell_device=None, end_mode='manual', listening_face='off', duplex=False
    ):
        if self.mic_muted:
            return
        if end_mode not in ('auto', 'manual', 'handsfree'):
            raise EdgeError('INVALID_END_MODE')
        if language not in CONVERSATION_LANGUAGES or (self.pause_snapshots and language != 'ja-JP'):
            raise EdgeError('INVALID_INPUT_LANGUAGE')
        if listening_face not in FACE_MODES or (listening_face != 'off' and language != 'ja-JP'):
            raise EdgeError('INVALID_LISTENING_FACE')
        if type(duplex) is not bool:
            raise EdgeError('INVALID_DUPLEX_MODE')
        if self.initiative and self.phase in ('responding', 'generated'):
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
                await self.send({'kind': 'armed', 'input_id': input_id})
            else:
                await self.start_stt(key, input_id, language)
        else:
            self.phase = 'opening'
            self.capture_pending.clear()
            self.capture_task = asyncio.create_task(self.capture_dell(key, input_id, language, dell_device))

    def _prepare_audio(self, input_id, *, prefix='', previous=None, buffered_bytes=0):
        listening_face = self.face_mode
        language, end_mode = self.input_language, self.end_mode
        key = self.prepare(
            input_id, 'audio', b'', source=1 if self.input_source == 'windows' else 2, previous=previous
        )
        self.prefix, self.recognized = prefix, ''
        self.resume_from = previous
        if previous and self.luna:
            self.luna_prefix = prefix
        self.monitor = None
        if listening_face != 'off':
            self.listening_face = ListeningFace(
                listening_face, FaceSender(input_id, lambda: self.input_current(key), self.send)
            )
        self.end_reason = None
        handsfree = end_mode == 'handsfree'
        # CPUのマイク試験は録音中に途中認識が届かない。続きの短い一節を
        # 単独で閉じず、文面がない場合の無音判定と同じ余裕を取る。
        silence_ms = max(1500, self.end_silence_ms) if self.mic_trial and previous else self.end_silence_ms
        # 再生前のマイク監視はヘッドホン設定と独立。本人用Dellマイクでのみ追加の終話規則を使う。
        owner = (
            self.owner_pause
            and self.input_source == 'dell'
            and not self.mock
            and self.s.voice_resume
            and self.s.voice_local_overlap
            and self.pause_snapshots
            and self.luna is not None
            and self.s.developer_id
            and getattr(self.store, 'console_allowance', None)
            and self.store.console_owner == viewer_key('developer', self.s.developer_id)
        )
        self.endpoint = (
            SpeechEndpoint(
                silence_ms,
                local_onset=handsfree,
                japanese=language == 'ja-JP',
                adaptive=self.s.voice_speculative,
                preview=self.s.voice_adaptive_preview,
                client_vad=self.recognizer is not None,
                incremental=self.incremental_voice,
                dialects=self.s.voice_dialects,
                owner_pause=owner,
                flow=self.flow if self.pause_snapshots and self.incremental_voice else None,
                monitored=(
                    self.duplex
                    and self.s.voice_resume
                    and not self.mic_trial
                    and self.s.voice_local_overlap
                    and (self.pause_snapshots or getattr(self.recognizer, 'tail_preview', False) is True)
                ),
                prefix=prefix if previous else '',
            )
            if end_mode != 'manual'
            else None
        )
        if self.endpoint and owner and getattr(self.luna, 'owner_trial', None) == 'B3':
            self.endpoint.owner_b3 = True
        self.onset = (
            SpeechOnset(self.s.handsfree_onset_dbfs, wait_for_quiet=self.wait_for_quiet)
            if handsfree and not previous
            else None
        )
        self.wait_for_quiet = False
        # 前半のSTT確定を待っていた間の、長さを確認済みの音声だけ別枠で収める。
        self.queue = InputFrames(buffered_bytes)
        self.audio_end = False
        self.audio_size = self.power = 0
        self.hash = hashlib.sha256()
        # 画面のヘッドホン設定が違う試行を同一条件の統計に混ぜない。
        watch = bool(self.s.voice_resume and self.endpoint and language == 'ja-JP')
        monitor_mode = 0 if not watch else (2 if self.duplex else 1)
        endpoint_mode = (
            2
            if self.endpoint and self.endpoint.owner_resume
            else 1
            if self.endpoint and self.endpoint.owner_pause
            else 0
        )
        if self.flow:
            self.flow.mark('input_mode', monitor_mode, endpoint_mode, int(self.session_memory))
        self.evaluate(
            'start',
            input_id,
            self.inbox.session,
            source=self.input_source,
            end_mode=end_mode,
            language=language,
            settings=self.s,
            llm_model=self.reply_model,
            monitor_mode=('off', 'before', 'duplex')[monitor_mode],
            endpoint_mode=('standard', 'owner', 'owner_resume')[endpoint_mode],
        )
        local = self.local_speech(language)
        if local and self.evaluation:
            self.evaluate('update', tts_voice=local.voice)
        if self.evaluation and self.mic_trial:
            self.evaluate(
                'update',
                stt_model=self.recognition_model,
                classify_delivery=False,
                adaptive_preview=False,
                provenance=(
                    'synthetic_fixture'
                    if self.evaluation.config.provenance == 'synthetic_fixture'
                    else 'offline_mic_trial'
                ),
            )
        elif self.evaluation and self.recognizer:
            self.evaluate('update', stt_model=self.recognition_model)
        if previous:
            self.evaluate('update', resumed_from=previous)
        return key

    async def stop_capture(self):
        return await microphone.stop_capture(self)

    async def stop_monitor(self):
        return await microphone.stop_monitor(self)

    def playout_started(self, token):
        """音声を送った時点では早い。再生開始通知のある同じ返答だけを対象にする。"""
        return microphone.playout_started(self, token)

    def stopping_playout(self, token):
        return playback.stopping_playout(self, token)

    def stopped_playout(self, token, next_id, frames, fade):
        return playback.stopped_playout(self, token, next_id, frames, fade)

    async def _stop_reply(self, watch, next_id):
        return await playback.stop_reply(self, watch, next_id)

    def _remember_playout(self, token, *, voice_cut=None):
        return playback.remember_playout(self, token, voice_cut=voice_cut)

    async def monitor_audio(self, data):
        """自動終話後の音声は、再発声が確定するまで端末内にだけ保持する。"""
        return await microphone.monitor_audio(self, data)

    def flush_capture(self, input_id):
        return microphone.flush_capture(self, input_id)

    async def capture_dell(self, key, input_id, language, device):
        return await microphone.capture_dell(
            self, key, input_id, language, device, open_device=open_microphone
        )

    def _dispatch_recognition(self, key, seconds):
        return audio_input.dispatch_recognition(self, key, seconds)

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

    async def audio_run(self, key, language):
        from ravora import jawiki, owner_preview

        groups = self.s.voice_dialects if language == 'ja-JP' and self.incremental_voice else ()
        with (
            self.store.voice_input_connection(),
            speaker_dialects(groups),
            owner_preview.bind(),
            jawiki.bind(),
            request_focus(
                self.session_memory,
                short_lead=getattr(self.luna, 'first_sentence', False),
                owner_trial=getattr(self.luna, 'owner_trial', None),
            ),
        ):
            # 判定タスクにもこの入力専用の接続を継承させる。各書き込みの
            # コミット、送信前の使用枠確認と失効確認は従来どおり独立して行う。
            if self.s.voice_cohost_preview and self.input_current(key):
                self._start_reactions(key, language)
            recovery = await self._recognize_and_respond(key, language)
        if recovery is None:
            return
        failure, link = recovery

        def current():
            if (
                self.phase != 'failed'
                or self.key != key
                or self.input_id != failure['input_id']
                or self.closed
                or self.cancelled.is_set()
                or self.task is not asyncio.current_task()
            ):
                return False
            token = failure.get('token')
            return self.current(token) if token else self.token is None

        # 前の発話の認識、先行処理、マイク監視、DB接続をすべて片付けてから復帰する。
        if current():
            if link is None:
                # 失敗した入力の再送や接続の再作成は不要。新規の発声だけを待てる。
                self.task = None
                await self.send(dict(failure, handsfree_ready=True))
                return
            ready = await self.luna.reconnect(link)
            if current():
                # 通知直後の audio_start が前のタスクを見て BUSY にならないようにする。
                self.task = None
                await self.send(dict(failure, kind='luna_recovered' if ready else 'luna_unavailable'))

    def _can_split_recognition(self, remaining_seconds):
        # Google の区間確定だけに使う。端末内認識と OpenAI は同じ入力を
        # 息継ぎで閉じず、追加の予約を作らずに最後まで同じ状態で聞く。
        return self.recognizer is None and self.records.can_dispatch(remaining_seconds, self.s)

    def _voice_lead(self, lookup):
        # 一括確定・逐次認識ともに、訂正のたびに送ると確定文用の枠を使い切る。
        # 既存のGoogleと端末内の認識では従来の更新回数を保つ。
        alternative_cloud = self.recognizer is not None and not self.recognizer.local
        return VoiceLead(
            lookup,
            adaptive=self.s.voice_adaptive_preview,
            incremental=getattr(self, 'incremental_voice', False),
            max_drafts=1 if alternative_cloud and self.luna is not None else 2,
        )

    async def _recognize_and_respond(self, key, language):
        return await recognition.recognize(self, key, language, endpoint_factory=SpeechEndpoint)

    def select_language(self, language):
        if language not in CONVERSATION_LANGUAGES or (self.pause_snapshots and language != 'ja-JP'):
            raise EdgeError('INVALID_INPUT_LANGUAGE')
        self.conversation_language = language

    async def start_text(self, input_id, text, *, language=None):
        if language is not None and (
            language not in CONVERSATION_LANGUAGES or self.pause_snapshots and language != 'ja-JP'
        ):
            raise EdgeError('INVALID_INPUT_LANGUAGE')
        text = clean(text, 1000)
        if self.initiative and self.phase in ('responding', 'generated'):
            await self.cancel('HUMAN_INPUT')
        self.prepare(input_id, 'text', text.encode())
        self.phase = 'responding'
        if language is not None:
            self.conversation_language = language
        with voice_trace.bind(self.flow):
            self.task = asyncio.create_task(self._text_run(text, self.conversation_language))

    async def _text_run(self, text, language):
        # 文字入力も本人向けの構造化出力に合わせる。音声検出・先行生成は起動しない。
        from ravora import jawiki

        trial = getattr(self.luna, 'owner_trial', None)
        short_lead = bool(trial and getattr(self.luna, 'first_sentence', False))
        with jawiki.bind(), request_focus(bool(trial), short_lead=short_lead, owner_trial=trial):
            await self.respond(text, language, typed=True)

    def current(self, token):
        return self.fence.current(token) and not self.cancelled.is_set() and not self.closed

    def source_current(self, turn):
        if self.followup and not self.store.can_initiate(self.followup, self.s.mode):
            return False
        from ravora.voice_source import available

        return available(self.store, turn)

    async def respond(self, text, language, *, lead=None, draft=None, handsfree=False, typed=False):
        return await response.respond(
            self, text, language, lead=lead, draft=draft, handsfree=handsfree, typed=typed
        )

    def played(self, token, frames):
        with voice_trace.bind(self.flow), voice_db_trace.stage(5):
            return playback.confirm(self, token, frames)

    async def cancel(self, reason='DEVELOPER_CANCELLED', *, keep_capture=False):
        self.review_input = None
        self.stop_listening_face()
        previous = self.phase
        self.cancelled.set()
        token = self.token
        input_id = self.input_id
        self.monitor = None
        if self.flow and previous not in ('played', 'failed', 'idle', 'cancelled'):
            if self.onset and self.input_source == 'dell':
                self.onset.observe(self.flow)
            self.flow.mark(
                'interrupted'
                if reason == 'VOICE_RESUMED'
                else ('muted' if reason == 'MIC_MUTED' else 'cancelled')
            )
        if not keep_capture:
            await self.stop_capture()
        self.capture_pending.clear()
        self.onset = None
        if self.early is not None:
            await self.early.close()
        self.fence.cancel()
        self.phase = 'cancelled'
        if previous != 'played':
            if self.key and previous != 'failed':
                self.records.state(self.key, 'cancelled', reason)
            if token:
                self.store.cancel_turn(token['turn_id'])
            if self.receipt:
                self.inbox.finish(self.receipt, 'cancelled', reason)
        if self.task and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        self.evaluate('end', self.end_reason or reason)
        if previous not in ('played', 'failed'):
            self.evaluate(
                'update', outcome='interrupted' if reason == 'SESSION_CLOSED' else 'cancelled', error=reason
            )
        self.key = None
        self.receipt = None
        self.token = None
        self.playout = None
        if self.character:
            self.character.cancel()
        if keep_capture:
            return
        await self.send({'kind': 'reaction_reset', 'input_id': input_id})
        await self.send({'kind': 'cancelled', 'code': reason, 'input_id': input_id})

    async def close(self):
        if self.closed:
            return
        self.closed = True
        if self.jev_link is not None:
            self.jev_link.close()
        await self.cancel('SESSION_CLOSED')
        self.inbox.close()
        await asyncio.to_thread(self.memory.close)
        if self.character:
            self.character.dispose()

    async def maybe_initiate(self):
        if (
            not self.character
            or not self.s.character_initiative_enabled
            or self.closed
            or self.phase not in ('idle', 'played')
            or self.task
            and not self.task.done()
        ):
            return False
        thread = self.character.take_followup()
        if not self.store.can_initiate(thread, self.s.mode):
            return False
        input_id = uuid.uuid4().hex
        text = thread.message
        self.prepare(input_id, 'text', text.encode(), source=4)
        self.followup = thread
        self.initiative = True
        self.phase = 'responding'
        await self.send(
            {
                'kind': 'initiative',
                'input_id': input_id,
                'topic': thread.topic,
                'sample_rate': self.output_rate(self.conversation_language),
            }
        )
        with voice_trace.bind(self.flow):
            self.task = asyncio.create_task(self.respond(text, self.conversation_language))
        return True
