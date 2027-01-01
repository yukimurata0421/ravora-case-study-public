"""高速会話用の非公開の一案。確定経路で同一入力・文脈・出力を確認してから利用する。"""
from ravora import voice_trace
import asyncio
from copy import copy
from threading import Event
from contextlib import aclosing
import time
import uuid

from ravora.conversation_grounding import current_evidence, dialogue_evidence
from ravora.developer_identity import viewer_key
from ravora.host_delivery import request_spelling
from ravora.reference_trace import capture
from ravora.host_pipeline import PrivateSpeech
from ravora.voice import draft_retry, draft_status
from ravora.voice.draft_retry import draft_words as _draft_words
from ravora.luna_transport import PreviewExpired, VoiceLinkError
from ravora.persona import DEVELOPER_SPEAKER, japanese_question_direction, storage_direction
from ravora.ray_character import CharacterError, PUBLIC_PROTOCOL
from ravora.semantic_memory import load_speech_background
from ravora.settings import streaming_voice


# モニターには理由番号とその案の要求数だけを渡す。公開済みの番号は変更しない。
SKIP_REASON = {
    'reference_unavailable': 1, 'reference_required': 2, 'input_accepted': 3,
    'history_unavailable': 4, 'shift_to_hook': 5, 'memory_required': 6,
    'previous_unverified': 7, 'insufficient_grounding': 8, 'final_request_reserved': 9,
    'reference_expired': 10, 'invalid_output': 11, 'context_changed': 12,
    'voice_resumed': 13, 'transcript_changed': 14, 'cancelled': 15,
}


class FastDraft:
    """音声は外部送信・再生せず最大30秒までメモリに保持。費用は破棄時も計上。"""
    def __init__(self, session, key, lead, previous=None):
        self.session = session
        self.flow = voice_trace.current()
        self.trace_number = 0
        self.key = key
        self.lead = lead
        self.store = session.store
        self.settings = session.s
        self.turn = uuid.uuid4().hex
        self.voice = None
        self.packets = asyncio.Queue()
        self.completed_parts = []
        self.private_pcm = False
        self.options = None
        self.luna_identity = None
        self.unanswered = None
        self.final_only = None
        self.skip_reason = None
        self.finalizing = False
        self.final_check = None
        self.final_decided = Event()
        self.reservation_started = Event()
        self.reference_count = None
        self.recent = None
        self.preview = self.preview_binding = self.material = None
        self._retired_previews = []
        self._preview_after = 0
        self.history_job = None
        self.ledger_job = None
        self.requests = 0
        self.started = None
        self.valid = False
        self.invalid_output = False
        self.link_failure = None
        self.discarded = False
        self.audio_allowed = asyncio.Event()
        self.confirmed = asyncio.Event()
        self.output_checked = asyncio.Event()
        self.previous = previous
        self.restarted = False
        self.expired_through = None
        self.tts_route = {}
        self.head = None
        self.pending_head = None

    @property
    def total_requests(self):
        return sum(part.requests for part in self._chain())

    def _chain(self):
        return draft_retry.chain(self)

    def failed_duplicate(self, exc):
        return draft_retry.failed_duplicate(self, exc)

    def rejected_duplicate(self, exc):
        return draft_retry.rejected_duplicate(self, exc)

    def skip(self, reason):
        if self.skip_reason is None:
            self.skip_reason = reason
            self.lead.metrics['draft_skipped'] = reason
            if self.flow and self.trace_number:
                self.flow.mark('draft_skip', SKIP_REASON[reason], self.requests, branch=self.trace_number)

    def begin_final(self, text):
        if ((self.restarted or (self.previous and self.lead.prepare_only)) and self.lead.binding
                and request_spelling(self.lead.binding[0]) != request_spelling(text)):
            # 初案の送信前に取り消して作り直した場合も、DB照会前に異なる案を止める。
            self.lead.binding = None
            self.lead.metrics['draft_result'] = 'transcript_changed'
            self.discard()
        # 入力登録で dispatched が消える前に同じ発話だけを引継ぎ候補にする。
        # 確定文の一致だけでは送信できない。確定経路の matches と原本照合も必要。
        self.finalizing = bool(self.current() and not self.requests and self.lead.binding
                               and self.lead.binding[0] == text and self.recent is not None
                               and self.recent.query == text)

    def bind_final(self, context):
        from ravora.developer_profile import SessionExcerpts
        # 呼出元は同じ確定文、送信本文、履歴、根拠を確認済み。
        if (self.finalizing and self.current() and not self.requests
                and isinstance(context, SessionExcerpts) and not context.preview
                and context.allowance == self.recent.allowance == self.session.luna.limits
                and context.query == self.recent.query and context.events == self.recent.events):
            self.final_check = context.current
        self.final_decided.set()

    def dispatch_context(self):
        # 送信前の2回の照合は予算予約用スレッドで行う。切替中だけ上限付きで
        # 確定経路を待ち、取消・不一致では通常経路へ戻す。途中資料の権限は延長しない。
        recent = self.recent
        def current():
            if not self.finalizing:
                valid = recent.current()
                if not self.finalizing:
                    return valid
            started = time.monotonic_ns()
            if not self.final_decided.wait(.75) or not self.final_check or not self.may_dispatch():
                return False
            checking = time.monotonic_ns()
            if not self.final_check() or not self.may_dispatch():
                return False
            # 成功マーカーからは直前の待ち時間を推定できない。引継ぎ待ちと再照合を別々に残す。
            voice_trace.mark('draft_recheck', 1, round((checking-started)/1e6, 3),
                             round((time.monotonic_ns()-checking)/1e6, 3), branch=self.trace_number)
            return True
        result = copy(recent)
        result.current = current
        return result

    def renew(self):
        """古い案を失効させ、状態を共有しない次の案へ移る。"""
        self.discard()
        return FastDraft(self.session, self.key, self.lead, previous=self)

    def can_restart(self, text):
        return draft_retry.can_restart(self, text)

    def restarted_for(self, text):
        return draft_retry.restarted_for(self, text)

    def pending_for(self, text):
        return draft_retry.pending_for(self, text)

    def _same_pending(self, prior, text):
        return draft_retry.same_pending(self, prior, text)

    def _final_source(self, text):
        return draft_retry.final_source(self, text)

    def current(self):
        return not self.discarded and self.session.input_current(self.key) and not self.lead.closed

    def may_dispatch(self):
        # 予算の照合中に録音側が先へ進み、認識側の取消処理が未着のことがある。
        if (not self.requests and not self.confirmed.is_set() and getattr(self.session, 'session_memory', False)
                and self.lead.binding and self.lead.draft_through is not None and getattr(self.session, 'endpoint', None)
                and (self.session.endpoint.last_loud_ms or 0) > self.lead.draft_through):
            return False
        if (self.restarted or (self.previous and self.lead.prepare_only)) and not self.confirmed.is_set():
            endpoint = self.session.endpoint
            binding = self.lead.binding
            if (not endpoint or not binding or self.lead.draft_through is None
                    or (endpoint.last_loud_ms or 0) > self.lead.draft_through
                    or ' '.join(endpoint.interim.split()) != binding[0]):
                return False
        token = self.session.token
        return self.current() and (token is None or self.session.source_current(token['turn_id']))

    def matches(self, text, reply, options, context=()):
        if self.discarded or self.options is None:
            return False
        if self.luna_identity is None:
            return not context and self.options == options
        # 視線などで変わる従来のプロンプトはLunaに送らない。履歴と根拠は別に照合する。
        from ravora.llm.openai.voice import draft_identity
        excerpts = ()
        if self.recent is not None and (getattr(context, 'events', None) != self.recent.events
                                       or getattr(context, 'preview', False)):
            return False
        if context:
            from ravora.developer_profile import OwnerExcerpts
            if self.reference_count != 0 or not isinstance(context, OwnerExcerpts) or context.query != text:
                return False
            # 確定時に初めて根拠が加わった場合、同じ発話でも送信内容が変わる。
            excerpts = context.projection(text)
        return (self._same_context(options)
                and self.luna_identity == draft_identity(text,reply,self.session.luna_continuation(text),
                                                       excerpts=excerpts,
                                                       private_voice=getattr(getattr(self.session,'luna',None),'early_dispatch',False),
                                                       owner_trial=getattr(getattr(self.session,'luna',None),'owner_trial',None),
                                                       preference=getattr(context,'preference',None)))

    async def revalidate(self, context):
        """受信中に資料の失効があり得る。確定後のセッションで再照合してから音声を渡す。"""
        from ravora.developer_profile import SessionExcerpts
        if not isinstance(context, SessionExcerpts):
            return True
        return (not context.preview and context.allowance == self.session.luna.limits
                and self.may_dispatch() and await asyncio.to_thread(context.current)
                and self.may_dispatch())

    def _same_context(self, options):
        return self.options is not None and self.options == {**options, 'prompt':self.options['prompt']}

    async def _receive_pending(self, previous):
        """同一入力で再照合された要求の全文だけを受信。破棄した音声や判定は引き継がない。"""
        await asyncio.shield(previous.unanswered or previous.final_only)
        if not previous.valid or not self.may_dispatch():
            return
        # 新しい表出推定と返答先を使って最初から検査。合成は確定入力との照合後に行う。
        self.speech.feed(previous.speech.decoder.raw)
        self.speech.finish()
        self.valid = True
        self.output_checked.set()
        self.lead.metrics['draft_pending_source'] = previous.trace_number
        return self

    async def final_pending(self, text, reply, options, context):
        """再発声後、確定文と資料が一致したときだけ送信済み要求に合流できる。"""
        from ravora.developer_profile import SessionExcerpts
        s = self.session
        source = self._final_source(text)
        if (not source or not reply.focus or reply.source != text
                or (self.lead.metrics.get('draft_result') != 'voice_resumed'
                    and not (source is not self and self.restarted))
                or (source.final_only and (not getattr(s, 'session_memory', False)
                                           or source.reference_count != 0
                                           or (source.recent is not None) != isinstance(context, SessionExcerpts)))
                or source.luna_identity not in s.luna_sent
                or (context and not isinstance(context, SessionExcerpts))
                or (isinstance(context, SessionExcerpts) and (
                    context.preview or context.allowance != s.luna.limits or context.query != text))):
            return
        # 取り消した案と出力キューを共有しない。認識文、根拠、履歴、実際の要求本文をすべて照合する。
        fresh = FastDraft(s, self.key, self.lead)
        fresh.luna_identity = source.luna_identity
        fresh.recent = source.recent
        fresh.reference_count = source.reference_count
        fresh.options = source.options
        if not fresh.matches(text, reply, options, context):
            return
        fresh.speech = PrivateSpeech(reply.estimate, reply.limit, kanon=reply.kanon,
                                     source=text, classify=reply.classify)
        fresh.speech.reply.bind_edit_intervals(context)
        if not await fresh._receive_pending(source):
            return
        if not await fresh.revalidate(context):
            return
        if self._final_source(text) is source and fresh.may_dispatch() and fresh.matches(text, reply, options, context):
            self.lead.metrics['draft_result'] = 'final_rechecked'
            return fresh

    def prime_local(self, text, source):
        """終話後、照合済みの入力でローカル合成だけを先行。外部送信は許可しない。"""
        if self.session.audio_end:
            self._allow_local(text, source)

    def prime_segment(self, text, split):
        """手動停止待ち。先に終了した認識区間の全文だけで非公開の合成を許す。"""
        if (self.settings.voice_cohost_preview and self.session.end_mode == 'manual'
                and not self.session.audio_end and not split.resumed and not split.decided.is_set()):
            self._allow_local(text, 'closed_segment')

    def prime_pause(self, text):
        """安定した依頼末で私有PCMだけを許可する。確定・採用・送出の権限は付けない。"""
        if self.settings.voice_adaptive_preview and self.lead.binding:
            self._allow_local(text, 'phrase_pause')

    def _allow_local(self, text, source):
        binding = self.lead.binding
        if (self.audio_allowed.is_set() or not self.current()
                or not binding or binding[0] != ' '.join(text.split())
                or self.session.local_speech('ja-JP') is None):
            return
        if self.flow:
            self.flow.mark('tts_ready', branch=self.trace_number)
        self.lead.metrics['local_overlap'] = source
        self.audio_allowed.set()
        self._try_head()

    def authorize(self):
        self.confirmed.set()
        self.audio_allowed.set()
        self._try_head()

    def _try_head(self):
        if (not self.pending_head or self.head or self.voice or not self.audio_allowed.is_set()
                or not self.may_dispatch() or self.speech.reply.local_speech):
            return
        from ravora.local_voice import IrodoriStream, PrivateHead
        prefix, self.pending_head = self.pending_head, None
        local = self.session.local_speech('ja-JP')
        if isinstance(local, IrodoriStream):
            ticket = self._begin_local(local, len(prefix[0]))
            self.head = PrivateHead(local, *prefix, ticket, self.may_dispatch)
            self.lead.metrics['first_sentence_ready_ms'] = round(1000*(time.monotonic()-self.started),2)

    def _reserve_luna(self, call, size, output, attempts):
        # 最初の原本確認は成功済み。ここで終話すると予約処理中でも照合元が切り替わる。
        # この印は発話検知の猶予にだけ使い、送信には予約完了と2回目の照合が必要。
        self.reservation_started.set()
        try:
            self.session.luna.dispatch(self.store, call, size, output, attempts,
                                       self.settings.monthly_reply_llm_usd, self.may_dispatch)
        except BaseException:
            self.reservation_started.clear()
            raise

    def checking_reference(self, text, voiced_until, end_ms):
        return draft_status.checking_reference(self, text, voiced_until, end_ms)

    def prepared_for(self, text, voiced_until):
        return draft_status.prepared_for(self, text, voiced_until)

    def private_buffered_for(self, text, voiced_until):
        return draft_status.private_buffered_for(self, text, voiced_until)

    def _matching_audio(self, text, voiced_until):
        return draft_status.matching_audio(self, text, voiced_until)

    def generated_for(self, text, voiced_until):
        return draft_status.generated_for(self, text, voiced_until)

    def awaiting_final_for(self, text):
        return draft_status.awaiting_final_for(self, text)

    def _matching_reply(self, text, voiced_until):
        return draft_status.matching_reply(self, text, voiced_until)

    def discard(self):
        # 送信済みの要求は受信結果と費用を記録する。破棄後に新規の合成を始めない。
        if (not self.discarded and self.luna_identity is not None and self.requests == 1
                and not self.confirmed.is_set()
                and self.lead.metrics.get('draft_result') == 'voice_resumed'
                and self.lead.draft):
            if not self.voice and not self.speech.decoder.raw and not self.lead.draft.done():
                self.unanswered = self.lead.draft
            elif self.reference_count == 0 and getattr(self.session, 'session_memory', False):
                # 本人照合済みで抜粋が0件の時も、確定時に同じ要求か検査できるようにする。
                self.final_only = self.lead.draft
        abort_preview = (self.settings.voice_adaptive_preview and not self.confirmed.is_set()
                         and self.voice and not self.voice.done())
        if self.flow and not self.discarded and self.trace_number:
            self.flow.mark('drop', branch=self.trace_number)
        if not self.discarded and self.trace_number:
            reason = self.lead.metrics.get('draft_result')
            self.skip(reason if reason in ('voice_resumed', 'transcript_changed') else
                      'context_changed' if reason == 'matched' else 'cancelled')
        self.discarded = True
        self.final_decided.set()
        self.pending_head = None
        self.material = self.preview_binding = None
        self.private_pcm = False
        self.confirmed.set()
        self.output_checked.set()
        self.audio_allowed.set()
        if abort_preview:
            self.voice.cancel()
        if self.head and self.head.call is not None:
            self.head.task.cancel()
        self.packets = asyncio.Queue()

    def history(self):
        viewer = viewer_key('developer', self.settings.developer_id)
        limit = max(4, self.settings.memory_turns)
        return self.store.history(self.settings.mode+':'+viewer, limit,
                                  developer_session=self.session.inbox.session)

    def _start_history(self):
        # DB候補の検索とは独立。確定時の履歴と照合し、一入力を越えて保持しない。
        if self.history_job is None and getattr(self.session, 'session_memory', False):
            self.history_job = asyncio.create_task(asyncio.to_thread(self.history))
            guard = getattr(self.store, 'spend_guard', None)
            if guard is not None and getattr(self.session.luna, 'owner_trial', None) == 'B3':
                from ravora.llm.openai.spend_guard import DraftLedger, SpendGuard
                if type(guard) is SpendGuard and guard.store is self.store:
                    guard.draft = DraftLedger(guard, self.turn)
                    self.ledger_job = asyncio.create_task(asyncio.to_thread(guard.draft.read))

    def _reference_binding(self, text):
        s = self.session
        return (self.key, s.inbox.session, s.s.developer_id, text, s.luna_continuation(text),
                s.s.context_max_items, s.s.context_max_chars)

    def _count(self, binding, preview=None):
        key, session, developer_id, text, rest, limit, max_chars = binding
        extra = {'preview': preview} if preview is not None else {}
        if getattr(self.session, 'session_memory', False):
            extra['dialogue'] = True
            extra['include_material'] = True
        return self.store.preview_voice(text, developer_id=developer_id, session=session,
                                        input_id=key, continuation=rest, limit=limit, max_chars=max_chars, **extra)

    def _has_material_preview(self):
        index = getattr(self.store, 'article_candidates', None)
        return bool(getattr(self.session, 'session_memory', False)
                    or getattr(self.store, 'program_window', None)
                    or getattr(index, 'window', None) or getattr(index, 'program', None))

    async def _preview_reference(self, binding, *, bound=False):
        # 同じ全文を再認識しても、再発声の前後では別の照会。照会開始時に作った
        # タプルの同一性で世代を区別し、古い結果を件数にも確定用資料にも戻さない。
        def current():
            return self.current() and (not bound or self.preview_binding is binding)

        if not current():
            return None
        preview = None
        if bound and self._has_material_preview():
            from ravora.article_lookup import MaterialPreview
            preview = MaterialPreview(self.store, *binding)
        with capture(self.lead.metrics, 'preview', current=current,
                     dispatched=bool(getattr(self.session, 'luna_sent', None))):
            count = await asyncio.to_thread(self._count, binding, preview)
        if not current():
            return None
        if preview is not None and count is not None:
            self.material = preview
        return count

    def take_material(self, text):
        """音声の再開や文字の変更がなければ、確定時に一度だけ再照合用に渡す。"""
        preview, self.material = self.material, None
        if preview is not None and self.current() and self.preview_binding == self._reference_binding(text):
            return preview

    def prefetch_reference(self, text, position, *, documents_only=False):
        """一入力内での先読み。本人用以外の下書きには資料を渡さない。"""
        s = self.session
        # 下書き開始前の先読みも同じ入力の案数まで。音声の各窓で照会を増やさない。
        if (self.preview or self.previous or self.lead.draft or not self.current()
                or position < self._preview_after or len(self._retired_previews) >= self.lead.max_drafts
                or not getattr(self.store, 'console_allowance', None) or not s.luna
                or not s.s.memory_enabled or not s.s.context_enabled or not 5 <= len(text) <= 1000):
            return
        from ravora.developer_reference import held, source_block_reason
        if held(text) or source_block_reason(text):
            return
        if documents_only:
            from ravora.article_lookup import prefetchable
            if not prefetchable(getattr(self.store, 'article_candidates', None), text, time.time(),
                                getattr(self.store, 'program_window', None)):
                return
        self.preview_binding = self._reference_binding(text)
        self.lead.metrics['reference_started_ms'] = position
        self._start_history()
        self.preview = asyncio.create_task(self._preview_reference(self.preview_binding, bound=True))

    def _retire_preview(self):
        self.material = self.preview_binding = None
        if self.preview is not None:
            # to_thread の実行中に応答を待たず、終了処理で失敗も含めて回収する。
            self._retired_previews.append(self.preview)
            self.preview = None

    def invalidate_preview(self, last_loud_ms):
        self._preview_after = max(self._preview_after, last_loud_ms)
        if self.preview_binding and last_loud_ms > self.lead.metrics['reference_started_ms']:
            self._retire_preview()

    def plan(self, text, estimate, history, *, classify=True, observation=None):
        s = self.session
        if self.reference_count is None and getattr(self.store, 'needs_reference', lambda _: False)(text):
            return self.skip('reference_required')
        viewer = viewer_key('developer', s.s.developer_id)
        character = s.character.draft_copy()
        epoch = character.begin(self.key, text, viewer=viewer)
        if s.early.value:
            character.react(epoch, s.early.value['reaction'])
        route = character.route(epoch, text, history[-8:])
        if route.dialogue_policy == 'SHIFT_TO_HOOK':
            return self.skip('shift_to_hook')
        # 本人用の抜粋はLuna送信直前と確定後に再確認。通常の記憶候補は本経路のみ。
        recall = text
        if self.reference_count == 0:
            from ravora.developer_reference import spoken_query
            recall = spoken_query(text, s.luna_continuation(text)).text
        if route.allow_retrieval({}, text) and (
                self.lead.candidates(text) or (not self.recent and route.explicit_recall(recall)
                and (s.s.memory_enabled or route.explicit_recall(recall[-100:])))):
            return self.skip('memory_required')
        scoped = history[-2*s.s.memory_turns:] if s.s.memory_turns else []
        history, _ = load_speech_background(s.s, text, False, None, lambda: scoped, lambda: [])
        ground = dialogue_evidence(text, history)
        if ground:
            # Lunaに同じ会話の照合済み抜粋を渡せる場合だけ、直前と同じ話題も準備する。
            # 送信前の権限照合、確定時の履歴・根拠の一致、再生前の出力検査は残す。
            from ravora.developer_profile import SessionExcerpts
            if not (getattr(s, 'session_memory', False) and s.luna
                    and isinstance(self.recent, SessionExcerpts) and self.recent.preview
                    and self.recent.includes_last_exchange(history)
                    and ground.mode in ('same_subject', 'continue') and not ground.earlier_request
                    and ground.listener_words == history[-2][1] and ground.ray_words == history[-1][1]):
                return self.skip('previous_unverified')
            self.lead.metrics['draft_previous'] = True
        else:
            ground = current_evidence(text, history)
            if ground is None:
                # 本人の記憶を問うときは、一般の履歴から話題を推定しない。
                # 同一セッションの本人用資料を送信直前にも確認できる場合だけ進む。
                from ravora.developer_profile import SessionExcerpts
                from ravora.developer_reference import owner_message, safe
                if not (getattr(s, 'session_memory', False) and getattr(s.luna, 'early_dispatch', False)
                        and isinstance(self.recent, SessionExcerpts) and self.recent.preview
                        and self.recent.allowance == s.luna.limits == self.store.console_allowance
                        and self.recent.query == text and safe(text) and owner_message(text) == text
                        and self.recent.projection(text)):
                    return self.skip('insufficient_grounding')
                self.lead.metrics['draft_personal'] = True
            elif ground.mode != 'current_turn':
                return self.skip('insufficient_grounding')
        plan = character.plan(text, epoch=epoch, host_speaking=True)
        local = s.local_speech('ja-JP')
        self.speech = PrivateSpeech(estimate, s.s.max_reply_chars, source=text,
                                    kanon=getattr(local, 'native_acting', False) is True,
                                    local_preview=local is not None, classify=classify)
        prompt = (s.reply_prompt('ja-JP', text, spoken=True) + storage_direction(text, s.s.memory_ttl_days) + DEVELOPER_SPEAKER
                  + plan.instruction() + '\n' + PUBLIC_PROTOCOL + self.speech.reply.instruction()
                  + japanese_question_direction(s.recent_questions, text))
        if observation is not None:
            if classify:
                raise ValueError('AMBIGUOUS_VOICE_CONDITION')
            prompt += observation.instruction()
        self.options = dict(prompt=prompt, history=history, grounding=ground)
        # 確定側でも本人資料を使う場合の grounding は None。仮合成の文面だけは
        # 通常の単独発話と同じ検査を行う。確定側の出力判定はそのまま残す。
        return ground or current_evidence(text, [])

    async def prepare(self, text, estimate, *, classify=True, observation=None):
        self.trace_number = voice_trace.branch()
        s = self.session
        if (getattr(self.store, 'console_allowance', None) and s.luna
                and s.s.memory_enabled and s.s.context_enabled):
            # 発話の受付後は途中認識の件数を参照できない。確定した照会だけを行う。
            if getattr(s, 'phase', None) == 'responding':
                self.skip('input_accepted')
                return
            self._start_history()
            # VoiceLeadが選んだ発話末の候補に限定。新しい発声に切り替われば結果を捨てる。
            started = time.monotonic()
            try:
                binding = self._reference_binding(text)
                if self.preview and self.preview_binding == binding:
                    task = self.preview
                    count = await task
                    if (not await asyncio.to_thread(self.store._active_audio, self.key, s.inbox.session)
                            or self.preview is not task or binding != self.preview_binding):
                        count = None
                        if self.preview is task:
                            self._retire_preview()
                    self.lead.metrics['reference_reused'] = count is not None
                else:
                    # 認識文の変更時も、下書きに必要な新しい照会を確定時の再検査に使える。
                    self._retire_preview()
                    if (getattr(self.lead, 'draft_through', None) is not None
                            and self.lead.binding and self.lead.binding[0] == text and self.current()
                            and self._has_material_preview()):
                        self.preview_binding = binding
                        self.lead.metrics['reference_started_ms'] = self.lead.draft_through
                        task = self.preview = asyncio.create_task(self._preview_reference(binding, bound=True))
                        count = await task
                        if self.preview is not task or self.preview_binding is not binding:
                            count = None
                    else:
                        count = await self._preview_reference(binding)
            except Exception:
                count = None
            if not self.current():
                return
            self.lead.metrics['reference_preview_ms'] = round((time.monotonic()-started)*1000, 2)
            if count is None:
                self.skip('reference_unavailable')
                return
            from ravora.developer_profile import SessionExcerpts
            if isinstance(count, SessionExcerpts):
                if not count.preview or not getattr(s, 'session_memory', False):
                    return
                self.recent, count = count, 0
                self.lead.metrics['draft_excerpts'] = len(self.recent)
            voice_trace.mark('db_count', len(self.recent) if self.recent else count, 1)
            self.reference_count = self.lead.metrics['reference_candidates'] = count
            if count:
                self.skip('reference_required')
                return
        try:
            history = await self.history_job if self.history_job else await asyncio.to_thread(self.history)
        except Exception:
            self.skip('history_unavailable')
            return
        if not self.current():
            return
        ground = self.plan(text, estimate, history, classify=classify, observation=observation)
        if not ground:
            return
        luna = getattr(s,'luna',None)
        if luna:
            from ravora.llm.openai.voice import draft_identity
            from ravora import jawiki
            excerpts = self.recent.projection(text) if self.recent else ()
            if (wiki := jawiki.active()) and (lookup := jawiki.target(
                    text, s.luna_continuation(text), getattr(luna, 'owner_trial', None))):
                await wiki.prepare(lookup, excerpts)
                if not self.current():
                    return
            if self.recent is not None:
                self.speech.reply.bind_edit_intervals(self.recent)
            self.luna_identity = draft_identity(text,self.speech.reply,s.luna_continuation(text),excerpts=excerpts,
                                                private_voice=getattr(luna,'early_dispatch',False),
                                                owner_trial=getattr(luna,'owner_trial',None),
                                                preference=getattr(self.recent,'preference',None))
            prior = self.previous
            if self._same_pending(prior, text):
                return await self._receive_pending(prior)
            if getattr(s, 'session_memory', False) and self.total_requests:
                if not (prior and self.restarted and self.lead.prepare_only
                        and self.lead.attempts == self.trace_number and prior.can_restart(text)
                        and self.luna_identity not in s.luna_sent):
                    self.skip('final_request_reserved')
                    return
        # 台帳の外部キー用。途中の発言、実際の所有者、応答、記憶は一切書き込まない。
        self.store.start(self.turn, 'voice-draft', '', usage_session=s.inbox.session)
        self.started = time.monotonic()
        usage = {}
        call = None
        try:
            if luna:
                call = luna.prepare(self.store,self.turn,'voice_draft')
            else:
                call = self.store.prepare_call(self.turn, 'gemini', 'stream_generate',
                    {'profile':'voice_draft'}, model=s.s.gemini_model, mode=s.s.mode)
            def reserve(size, output, attempts):
                if not self.may_dispatch():
                    raise asyncio.CancelledError
                if luna:
                    self._reserve_luna(call, size, output, attempts)
                else:
                    self.store.dispatch_budgeted_reply(call, size, output, attempts, s.s.monthly_reply_llm_usd)
            def publish(size, output, attempts):
                if luna and getattr(s, 'session_memory', False) and not self.may_dispatch():
                    raise asyncio.CancelledError
                voice_trace.mark('model_send', size, output)
                self.requests += 1
                if self.lead.delivery:
                    self.lead.delivery.offer(text)
            def before_send(*args):
                reserve(*args)
                publish(*args)
            if luna and getattr(s, 'session_memory', False):
                from ravora.luna_transport import VoiceReservation
                before_send = VoiceReservation(reserve, publish, discarded_draft=self.restarted)
            extra = {}
            if luna:
                extra.update(continuation=s.luna_continuation(text),luna_sent=s.luna_sent)
                if self.recent is not None:
                    extra['context'] = (self.dispatch_context() if getattr(s, 'session_memory', False)
                                        else self.recent)
            elif s.s.voice_hedge_ms != 1300:
                extra['voice_hedge_ms'] = s.s.voice_hedge_ms
            if not classify:
                extra['classify_host'] = False
            voice_trace.mark('model')
            first = True
            invalid = None
            async with aclosing(s.clients.generate(text, **self.options, developer_speaker=True,
                    host_reply=True, focus_host_tail=True, language='ja-JP', model=luna.model if luna else s.s.gemini_model, usage=usage,
                    before_send=before_send, **extra)) as stream:
                async for delta in stream:
                    voice_trace.mark('model_first' if first else 'model_delta', len(delta))
                    first = False
                    if invalid:
                        continue
                    try:
                        line = self.speech.feed(delta)
                    except CharacterError as exc:
                        if not (luna and getattr(s, 'session_memory', False)):
                            raise
                        # 不適合な本文は使わない。ストリームを途中で閉じると末尾の
                        # 使用量を失うので、同じ要求の受信と精算のみ続ける。
                        invalid = exc
                        self.invalid_output = True
                        self.skip('invalid_output')
                        self.discard()
                        continue
                    if (not line and not self.head and not self.voice
                            and getattr(luna, 'first_sentence', False) and self.may_dispatch()):
                        prefix = self.speech.reply.sentence_prefix(self.speech.decoder.raw)
                        if prefix and ground.check(prefix[0], 'ja', text) == prefix[0]:
                            self.pending_head = prefix
                            self._try_head()
                            if self.head and getattr(luna, 'owner_trial', None) == 'B3':
                                # 同時に届いた残りの出力・精算よりも一声の準備を優先。
                                await asyncio.sleep(0)
                    if line and not self.voice and self.current() and ground.check(line, 'ja', text) == line:
                        self.voice = asyncio.create_task(self._synthesize(line))
                        self.voice.add_done_callback(lambda _: self.packets.put_nowait(None))
                        if getattr(luna, 'owner_trial', None) == 'B3' and self.audio_allowed.is_set():
                            await asyncio.sleep(0)
            voice_trace.mark('model_end')
            if call and luna and getattr(self.store, 'owner_settlement', None) is not None:
                from ravora.luna_settlement import handoff
                received = handoff(self.store, call, usage)
                call = None  # 以降の取消・出力検査は受領済みの料金に影響させない。
                await received
            if call and luna and getattr(s, 'session_memory', False):
                # 同期台帳でも、最終出力の採否と受領済みの料金を分ける。
                luna.accept(self.store, call, usage)
                call = None
            if invalid:
                raise invalid
            self.speech.finish()
            if call and luna:
                luna.accept(self.store,call,usage)
            elif call:
                self.store.call_state(call, 'accepted')
            self.valid = True
            self.output_checked.set()
            if not self.discarded:
                self.lead.metrics['draft_ready_ms'] = round(1000*(time.monotonic()-self.started), 2)
            # 差分の到着順によって仮合成できなくても、検証済みの本文を
            # 確定時に再照合して通常合成に渡せる。同じLuna要求を再送しない。
            return self if self.voice or (luna and self.current()) else None
        except PreviewExpired:
            # 照合中に入力が確定した場合もある。仮案だけを破棄し、本経路の照合に任せる。
            if not luna or not call or self.requests:
                raise
            luna.failed(self.store, call)
            if self.lead.binding and self.lead.binding[0] == text:
                self.expired_through = self.lead.draft_through
            self.skip('reference_expired')
            self.discard()
            return None
        except CharacterError:
            self.invalid_output = True
            if not self.discarded:
                self.skip('invalid_output')
            self.discard()
            if call:
                self.store.call_state(call, 'failed', code='INVALID_DRAFT_OUTPUT')
            return None
        except BaseException as exc:
            voice_trace.mark('model_error')
            if luna and call:
                if isinstance(exc, VoiceLinkError):
                    self.link_failure = exc
                    luna.failed(self.store,call,exc)
                else:
                    luna.failed(self.store,call)
            elif call:
                self.store.call_state(call, 'outcome_unknown' if self.requests else 'cancelled_before_send')
            raise
        finally:
            if call and self.requests and not luna:
                self.store.call_usage(call, usage)
            self.store.finish(self.turn, '', 'held', {'profile':'voice_draft','validated':self.valid})

    def _begin_local(self, local, length):
        ticket = self.store.prepare_call(self.turn, 'tts', 'synthesize_parts',
            {'profile':'voice_draft','characters':length}, model=local.voice, mode='local')
        self.store.call_state(ticket, 'dispatched', attempted=True)
        return ticket

    async def _synthesize(self, line):
        # ローカルの仮音声は、本経路で照合するまで出力キューから取り出さない。
        await self.audio_allowed.wait()
        if not self.may_dispatch():
            return
        cfg = self.settings
        local = self.session.local_speech('ja-JP')
        sample_rate = getattr(local, 'sample_rate', 24000)
        if not local:
            await self.confirmed.wait()
            if not self.may_dispatch():
                return
        reservation = call = None
        async def cloud(source, exc=None):
            # A failed local preview must not send a partially checked utterance outside.
            await self.confirmed.wait()
            await self.output_checked.wait()
            if not self.valid or not self.may_dispatch():
                raise asyncio.CancelledError
            async with aclosing(cloud_stream(source, exc)) as stream:
                async for packet in stream:
                    yield packet
        def cloud_stream(source, exc=None):
            nonlocal call, reservation
            if exc is not None:
                from ravora.voice.errors import error_code
                code = error_code(exc)
                self.store.call_state(call, 'failed', code=code)
                call = None
                voice_trace.mark('tts_fallback')
                self.tts_route = dict(tts_route='google_after_local', tts_fallback=code)
                if not self.may_dispatch():
                    raise asyncio.CancelledError
            reservation = self.store.reserve(len(line), cfg.monthly_tts_chars)
            call = self.store.prepare_call(self.turn, 'tts', 'streaming_synthesize',
                {'profile':'voice_draft','characters':len(line)},
                model=streaming_voice(cfg.voice_tts_voice,'ja-JP'), mode=cfg.mode)
            self.store.call_state(call, 'dispatched', attempted=True)
            self.requests += 1
            return self.session.clients.synthesize_stream(source, language='ja-JP')
        async def texts():
            yield line
        size = 0
        try:
            if local:
                if self.head:
                    call = self.head.take()
                    local = local.with_head(self.head)
                else:
                    call = self._begin_local(local, len(line))
                self.tts_route = dict(tts_route=getattr(local, 'route', 'kanon'))
                if self.speech.reply.kanon:
                    local = local.with_acting(lambda: self.speech.reply.acting)
                    self.tts_route['voice_acting'] = self.speech.reply.acting
                if getattr(self.session, 'duplex', False) and hasattr(local, 'with_completed_parts'):
                    local = local.with_completed_parts(self.completed_parts)
                stream = local.stream(texts(), cloud)
            else:
                stream = cloud_stream(texts())
            async with aclosing(stream) as packets:
                async for pcm in packets:
                    voice_trace.mark('tts_pcm', len(pcm)//2, sample_rate)
                    size += len(pcm)
                    if not pcm or len(pcm)%2 or size > 30 * 2 * sample_rate:
                        raise ValueError('INVALID_DRAFT_PCM')
                    if self.current():
                        self.packets.put_nowait(pcm)
                        if local and not self.confirmed.is_set() and not self.private_pcm:
                            self.private_pcm = True
                            voice_trace.mark('tts_buffered', int(self.valid), int(self.lead.prepare_only))
            self.store.call_state(call, 'accepted')
            if reservation:
                self.store.usage_complete(reservation)
        except BaseException:
            # 最初のチャンクの後で合成が失敗した場合も、終話の根拠から外す。
            self.private_pcm = False
            if call:
                self.store.call_state(call, 'outcome_unknown')
            raise

    async def replay(self):
        yield self.speech.decoder.raw

    async def audio(self, validated):
        # 訂正の検出で無効にした直後に、古い生成が完了する場合がある。
        # 破棄中の結果は音声を1片も渡さず、通常の取消として扱う。
        cancelled = getattr(self.session, 'cancelled', None)
        if cancelled is not None and cancelled.is_set():
            raise asyncio.CancelledError
        if not self.confirmed.is_set() or not self.valid or not self.current() or validated != self.speech.final:
            raise ValueError('UNVERIFIED_VOICE_DRAFT')
        while True:
            if self.voice.done() and self.packets.empty():
                break
            pcm = await self.packets.get()
            if pcm is None:
                break
            yield pcm
        await self.voice

    async def close(self):
        self.final_decided.set()
        self.unanswered = None
        self.final_only = None
        if self.history_job is not None:
            self.history_job.cancel()
            await asyncio.gather(self.history_job, return_exceptions=True)
            self.history_job = None
        if getattr(self, 'ledger_job', None) is not None:
            await asyncio.gather(self.ledger_job, return_exceptions=True)
            self.ledger_job = None
        self._retire_preview()
        if self._retired_previews:
            for task in self._retired_previews:
                task.cancel()
            await asyncio.gather(*self._retired_previews, return_exceptions=True)
            self._retired_previews.clear()
        if self.previous:
            await self.previous.close()
        if self.voice:
            self.voice.cancel()
            await asyncio.gather(self.voice, return_exceptions=True)
        if self.head:
            await self.head.close(self.store)
            self.head = None
        self.options = None
        self.packets = asyncio.Queue()
