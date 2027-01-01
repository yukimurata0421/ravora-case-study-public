"""Sentence-at-a-time speech controller, bounded queues, and local SQLite memory."""
from copy import copy
from dataclasses import replace
from pathlib import Path
import queue
import threading
import time
import uuid

from ravora.reply_generation import ReplyGeneration, SentenceBuffer, host_greeting_reply as host_greeting_reply
from ravora.turn_audio import synthesize
from ravora.twitch_language_hint import reply_language as clear_reply_language
from .spoken_language import explicit_content_pace
# The scheduled playout check probes these bindings on the conversation module.
from .spoken_language import RecordedReply as RecordedReply, japanese_reply_parts as japanese_reply_parts
from ravora.providers import ProviderError, JevReaction, adapters
from .providers import GeminiText, GeminiStreamConnection
from ravora.developer_identity import viewer_key
from ravora.memory_worker import MemoryWorker
from ravora.conversation_context import sensitive
# 配信の起動時に照合する名前は、会話の入口にも残す。
from ravora import (
    ray_self_disclosure as ray_self_disclosure,
    session_window,
    spoken_taste as spoken_taste,
    studio_take,
    turn_context,
    turn_history,
    twitch_recall,
    twitch_viewer_role,
    viewer_dialogue as viewer_dialogue,
    viewer_subject,
)
from ravora.ray_character import CharacterError, CharacterRuntime


# 既存の会話・配信入口からも同一の台帳と費用計算を利用できる。
from ravora.storage.turns import MemoryStore as MemoryStore
from ravora.storage.usage import (
    JA_PREWRITE_MICROUSD as JA_PREWRITE_MICROUSD,
    JA_FOLLOWUP_MICROUSD as JA_FOLLOWUP_MICROUSD,
    JA_NEWS_PREP_MICROUSD as JA_NEWS_PREP_MICROUSD,
    JA_NEWS_PREP_SHORT_MICROUSD as JA_NEWS_PREP_SHORT_MICROUSD,
    JA_NEWS_PREP_SHORT_PURPOSES as JA_NEWS_PREP_SHORT_PURPOSES,
    JA_FOLLOWUP_PURPOSES as JA_FOLLOWUP_PURPOSES,
    check_news_reservation as check_news_reservation,
    reply_reservation as reply_reservation,
    reply_cost as reply_cost,
)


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
        return turn_history.load_history(self)

    def read_window(self, *, touch=False):
        return turn_history.read_window(self, touch=touch)

    def prior(self, count):
        return turn_history.prior(self, count)

    def resolve_grounding(self, recent):
        return turn_history.resolve_grounding(self, recent)

    def grounding_current(self):
        return turn_history.grounding_current(self)

    def select_memories(self):
        return turn_history.select_memories(self)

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
        return turn_context.prepare_context(self, key, repair=repair)

    def prepare_character(self, recent, memories, background):
        return turn_context.prepare_character(self, recent, memories, background)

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
