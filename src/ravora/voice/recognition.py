"""音声認識開始から言い直し、確定、旧入力の破棄まで。"""

import asyncio
import hashlib
import time
from array import array

from ravora import voice_trace
from ravora.chat.messages import clean
from ravora.developer_identity import viewer_key
from ravora.edge_grpc import EdgeClients, EdgeError
from ravora.voice.capture import EarlyFinish
from ravora.voice.errors import error_code
from ravora.voice.intent import asks_for_reply, turn_cue
from ravora.voice.recognition_preview import RecognitionPreview
from ravora.voice.recognition_sources import RecognitionSources
from ravora.voice_clauses import update_focus


async def recognize(session, key, language, *, endpoint_factory):
    """音声入力1件の認識と先行生成を所有し、発話確定後にだけ返答へ渡す。"""
    begin = time.monotonic()
    input_id = session.input_id
    early = session.early

    def lookup(text):
        if not session.s.memory_enabled:
            return ()
        if session.incremental_voice and getattr(session.store, 'console_allowance', None):
            from ravora.developer_reference import held, source_block_reason

            if held(text) or source_block_reason(text):
                return ()
            if not session.input_current(key) or not session.store._active_audio(
                key, session.inbox.session
            ):
                return ()
        owner = viewer_key('developer-mock' if session.mock else 'developer', session.s.developer_id)
        notes, _ = session.store.conversation_memories(owner, text, session.s)
        return [item['memory_id'] for item in notes]

    lead = session._voice_lead(lookup) if language == 'ja-JP' and early else None
    hints = None
    if (
        lead
        and session.pause_snapshots
        and not session.mock
        and session.s.memory_enabled
        and session.s.context_enabled
        and getattr(session.store, 'console_allowance', None)
        and (
            getattr(getattr(session.store, 'article_candidates', None), 'cache', None) is not None
            or getattr(getattr(session.store, 'article_candidates', None), 'semantic', None) is not None
        )
        and session.store.console_owner == viewer_key('developer', session.s.developer_id)
    ):
        from ravora.article_lookup import WindowHints

        hints = WindowHints(
            session.store, key, session.inbox.session, lambda: session.input_current(key), lead.metrics
        )
    draft = None
    if (
        lead
        and session.s.voice_speculative
        and session.s.monthly_reply_llm_usd
        and not session.mock
        and session.character
        and isinstance(session.clients, EdgeClients)
        and getattr(session.clients.generate, 'ray_public_output', False)
    ):
        from ravora.fast_draft import FastDraft

        draft = FastDraft(session, key, lead)
        if session.s.voice_classify_delivery and session.s.voice_parallel_delivery:
            from ravora.voice_delivery import ParallelDelivery

            lead.delivery = ParallelDelivery(session, key)

    preview = RecognitionPreview(
        session,
        key,
        input_id,
        language,
        early=early,
        lead=lead,
        draft=draft,
        endpoint_factory=endpoint_factory,
    )
    stream = _RecognitionStream(preview, language, hints, begin)
    try:
        text, diagnostics = await session.clients.transcribe_frames(
            stream.frames(),
            stream.emit,
            model=session.recognition_model,
            timeout=session.s.stt_timeout,
            language=language,
            billing_usage=stream.billing_usage,
            **stream.stream_limit,
        )
        if hints:
            hints.close()
        if preview.split:
            if preview.manual_preview:
                preview.draft.prime_segment(text, preview.split)
            await preview.split.decided.wait()
            if preview.split.resumed:
                if session.luna and session.input_current(key):
                    session.luna_prefix = ' '.join((session.prefix + ' ' + text).split())
                text = ' '.join(part for part in (text, await stream.transcribe_rest(text)) if part)
                if len(text) > 1000:
                    raise EdgeError('STT_TRANSCRIPT_TOO_LONG')
            await preview.split.task
            diagnostics.update(
                early_finish_ms=preview.split.mark, resumed_after_finish=preview.split.resumed
            )
        if (session.input_source == 'dell' or preview.detector) and not session.audio_end:
            raise EdgeError('STT_ENDED_BEFORE_INPUT')
        if session.prefix:
            if not text.strip():
                raise EdgeError('STT_NO_FINAL_TRANSCRIPT')
            text = session.prefix + ' ' + text
            if len(text) > 1000:
                raise EdgeError('STT_TRANSCRIPT_TOO_LONG')
            diagnostics['resumed_from'] = session.resume_from
        if preview.detector:
            diagnostics.update(preview.detector.diagnostics)
        diagnostics.update(
            **stream.billing_usage,
            **stream.onset_settings,
            input_source=session.input_source,
            end_mode=session.end_mode,
            end_reason=session.end_reason,
            actual_audio_seconds=session.audio_size / 32000,
            pcm_sha256=session.hash.hexdigest(),
            reserved_audio_seconds=session.max_input_seconds,
        )
        session.records.usage(key, {'local_diagnostics': diagnostics}, (time.monotonic() - begin) * 1000)
        held = preview.held_sound
        reviewed = bool(held and preview.energy.quiet_speech.ambiguous_after(held[0]))
        preview.resolve_sound(text if reviewed else None)
        if preview.offered_snapshot is not None:
            # 本文・ハッシュは保存せず、最後の有効候補との完全一致だけを残す。
            through = preview.offered_snapshot['snapshot_until_ms']
            matched = preview.offered_snapshot['text'] == text and (
                reviewed or (preview.energy.last_loud_ms or 0) <= through
            )
            voice_trace.mark('turn_check', through, int(matched))
        voice_trace.mark('final', preview.sent, len(text))
        session.evaluate(
            'update',
            transcript=clean(text, 1000),
            stt_complete_server_ms=time.monotonic() * 1000,
            stt_pcm_sha256=session.hash.hexdigest(),
        )
        with session.store.connect() as db:
            db.execute(
                'UPDATE developer_inputs SET payload_sha256=? WHERE id=?', (session.hash.hexdigest(), key)
            )
        session.recognized = clean(text, 1000)
        if session.monitor and session.monitor.continuation:
            return
        if session.listening_face:
            session.update_listening_face({'text': clean(text, 1000), 'segment_final': True})
        if preview.early is not None:
            preview.early.seal(clean(text, 1000))
        if not session.input_current(key):
            return
        if session.session_memory and preview.draft:
            preview.draft.begin_final(clean(text, 1000))
        recovery = await session.respond(
            clean(text, 1000),
            language,
            lead=lead,
            draft=preview.draft,
            handsfree=session.end_mode == 'handsfree',
        )
        preview.early = None  # respond owns final reaction cleanup once it accepts the transcript.
        if recovery:
            return recovery
        if (
            session.session_memory
            and preview.draft
            and (preview.draft.discarded or lead.retired)
            and preview.draft.total_requests
            and session.phase == 'generated'
            and session.input_current(key)
        ):
            # 本文と全音声は送出済み。旧案の明細だけが少し遅れて届く場合に備える。
            # 次の入力や切断を妨げず、期限後は通常の終了処理で予約を残す。
            receiving = [task for task in (lead.draft, *lead.retired) if task and not task.done()]
            if receiving:
                await asyncio.wait(receiving, timeout=0.35)
    except BaseException as exc:
        code = error_code(exc)
        # 話し直しの後半に確認できる声も文字もない。前半を復活させず、
        # 元の音声認識エラーと区別して、新しい発声を待つ。
        no_voice = (
            code == 'STT_NO_FINAL_TRANSCRIPT'
            and session.endpoint is not None
            and session.endpoint.owner_resume
            and session.end_reason == 'onset_silence'
            and not session.endpoint.last_loud_ms
            and not session.endpoint.has_text
        )
        if no_voice:
            stream.billing_usage['unconfirmed_continuation'] = True
        if session.key == key:
            if not session.cancelled.is_set() and not isinstance(exc, asyncio.CancelledError):
                voice_trace.mark('failed', 1)
            session.evaluate('end', session.end_reason or code)
            session.evaluate(
                'update', outcome='empty' if code == 'STT_NO_FINAL_TRANSCRIPT' else 'failed', error=code
            )
        if session.input_current(key):
            if session.end_mode == 'handsfree' and (
                not session.audio_end or session.end_reason in ('duration_limit', 'client_end')
            ):
                session.wait_for_quiet = True  # The rejected input may still be audible.
            session.audio_end = True  # Discard browser PCM already in flight while cleanup runs.
            session.phase = 'failed'
            state = 'outcome_unknown' if 'CONNECTION' in code or 'DEADLINE' in code else 'failed'
            session.records.state(key, 'empty' if code == 'STT_NO_FINAL_TRANSCRIPT' else state, code)
        if preview.early is not None:
            await preview.early.close()
            preview.early = None
        session.records.usage(
            key,
            {
                'local_diagnostics': {
                    **stream.billing_usage,
                    **stream.onset_settings,
                    'input_source': session.input_source,
                    'end_mode': session.end_mode,
                    'end_reason': session.end_reason,
                    'actual_audio_seconds': session.audio_size / 32000,
                    'reserved_audio_seconds': session.max_input_seconds,
                }
            },
            (time.monotonic() - begin) * 1000,
        )
        if (
            session.key == key
            and session.phase == 'failed'
            and not session.cancelled.is_set()
            and not session.closed
        ):
            await session.stop_capture()
            await session.send({'kind': 'reaction_reset', 'input_id': input_id})
            if (
                session.end_mode == 'handsfree'
                and (no_voice or code == 'NANO_TOKEN_LIMIT')
                and session.token is None
            ):
                return {
                    'kind': 'error',
                    'code': 'NO_SPEECH' if no_voice else code,
                    'input_id': input_id,
                }, None
            await session.send({'kind': 'error', 'code': code, 'input_id': input_id})
    finally:
        await stream.sources.close()
        if hints:
            hints.close()
        if preview.split and not preview.split.task.done():
            preview.split.task.cancel()
            await asyncio.gather(preview.split.task, return_exceptions=True)
        if stream.tail_check:
            await stream.tail_check.close()
        if lead:
            await lead.close()
        if preview.draft:
            await preview.draft.close()
        if session.active_draft is preview.draft:
            session.active_draft = None
        if preview.early is not None and not session.input_current(key):
            await preview.early.close()
        if session.key == key and session.phase == 'failed' and session.monitor:
            await session.stop_monitor()


class _RecognitionStream:
    """認識器へ渡す音声フレームと通知。一時的に認識を分割しても入力の時間軸は一つ。"""

    def __init__(self, preview, language, hints, begin):
        self.preview = preview
        self.sources = RecognitionSources(preview)
        self.language = language
        self.hints = hints
        self.begin = begin
        session = preview.session
        self.reflex = session.reflex
        session.reflex = None
        # The file upload limit remains independent of the live streaming limit.
        self.stream_limit = (
            {'max_seconds': session.max_input_seconds} if session.max_input_seconds > 30 else {}
        )
        self.tail_preview = (
            preview.local_overlap
            and session.luna
            and session.endpoint
            and session.endpoint.incremental
            and getattr(session.recognizer, 'tail_preview', False) is True
        )
        if (session.pause_snapshots or self.tail_preview) and preview.detector:
            # 自動は受信時、手動は frames() の中で観測する。同じPCMを二度解析しない。
            self.stream_limit['speech_endpoint'] = preview.detector
        self.billing_usage = {}
        self.onset_settings = (
            {'handsfree_onset_dbfs': session.s.handsfree_onset_dbfs}
            if session.end_mode == 'handsfree'
            else {}
        )
        self.queue = session.queue
        self.overlap = preview.local_overlap and preview.detector is not None

        self.tail_check = None
        if self.overlap and session.endpoint and session.s.voice_tail_check and session.recognizer is None:
            from ravora.voice_tail import TailCheck

            self.tail_check = TailCheck(session, preview.key, preview.input_id, preview.lead)

    def prime(self):
        energy = self.preview.energy
        lead = self.preview.lead
        # 入力キューを最後まで消費し、再発声がないときに限る。
        if (
            not self.overlap
            or self.preview.stopped_at is None
            or (self.preview.split and self.preview.split.resumed)
        ):
            return
        latest = lead.latest
        if latest and latest.get('segment_final'):
            self.preview.draft.prime_local(latest['text'], 'primary_final')
        elif (
            latest
            and self.tail_check
            and not self.preview.draft.audio_allowed.is_set()
            and self.tail_check.matches(latest['text'], energy.last_loud_ms)
        ):
            self.preview.draft.prime_local(latest['text'], 'tail_agreement')
        elif (
            self.preview.manual_preview
            and not self.preview.split
            and latest
            and len(latest['text']) >= 100
            and energy.last_loud_ms
            and self.preview.sent - energy.last_loud_ms >= 200
            and 0 <= self.preview.sent - lead.position <= 300
            and lead.position >= energy.last_loud_ms
            and turn_cue(latest['text']) != 'wait'
            and asks_for_reply(latest['text'])
        ):
            # 停止操作の後、質問の語尾まで届いていればローカル音声だけ先行できる。
            # STTの訂正や推定・文脈の相違があれば確定時の照合で捨てる。
            self.preview.draft.prime_local(latest['text'], 'stopped_question')

    async def arrive(self, value):
        session = self.preview.session
        energy = self.preview.energy
        lead = self.preview.lead
        if value is None:
            self.preview.stopped_at = time.monotonic()
            await self.preview.consider()
            self.prime()
            return
        self.preview.sent += len(value) / 32
        self.sources.advance(len(value) / 32)
        voice_trace.mark('stt_read', self.preview.sent, len(value) / 32)
        if self.hints and not session.audio_end:
            self.hints.advance(self.preview.sent)
        if self.tail_check and not self.preview.split:
            self.tail_check.add(value)
        if self.reflex and self.reflex.feed(value, visual=True) is not None:
            self.reflex = None
            if session.input_current(self.preview.key) and not session.audio_end:
                await session.send({'kind': 'listen_onset', 'input_id': self.preview.input_id})
        if lead and (self.preview.draft or energy.pause):
            if not session.endpoint:
                samples = array('h')
                samples.frombytes(value)
                energy.observe_samples(self.preview.sent, samples, 0)
            if (
                self.preview.split
                and not self.preview.split.resumed
                and (energy.last_loud_ms or 0) > self.preview.split.mark
            ):
                # 手動入力はこのフレームで初めて音量を観測する。直後の停止でも取りこぼさない。
                self.preview.split.resumed = lead.metrics['stt_resumed'] = True
                lead.resumed()
                lead.latest = None
                self.preview.split.decided.set()
            await self.preview.consider()
            if self.tail_check and not self.preview.split and not session.audio_end:
                self.tail_check.consider(self.preview.sent, energy, lead.latest, self.prime)

    def can_finish_early(self):
        session = self.preview.session
        energy = self.preview.energy
        lead = self.preview.lead
        # 再発声分を送れない場合は閉じない。手動では長い依頼の末尾だけを対象にする。
        if not self.preview.draft or not self.preview.detector or session.audio_end:
            return False
        if self.preview.manual_preview and (self.preview.sent < 8000 or len(energy.interim) < 100):
            return False
        settled = lead.binding and energy.can_finish_segment(self.preview.sent, lead.binding[0])
        behind = (
            not self.preview.manual_preview and not settled and energy.recognizer_behind(self.preview.sent)
        )
        if not (settled or behind) or not session._can_split_recognition(
            session.max_input_seconds - int(self.preview.sent / 1000)
        ):
            return False
        if behind:
            lead.metrics['stt_close_for_lag'] = True
        return True

    async def keep_listening(self):
        try:
            while True:
                value = await self.queue.get()
                await self.arrive(value)
                if value is None:
                    await self.emit({'kind': 'input_complete', 'input_seconds': self.preview.sent / 1000})
                    return
                self.preview.split.audio.put_nowait(value)
        finally:
            self.preview.split.audio.put_nowait(None)
            self.preview.split.decided.set()

    async def frames(self):
        energy = self.preview.energy
        lead = self.preview.lead
        while True:
            value = await self.queue.get()
            await self.arrive(value)
            if value is None:
                return
            yield value
            if self.can_finish_early():
                self.preview.split = EarlyFinish(self.preview.sent)
                energy.split_here()
                lead.metrics['stt_early_finish_ms'] = round(self.preview.sent)
                self.preview.split.task = asyncio.create_task(self.keep_listening())
                return

    async def emit(self, value):
        session = self.preview.session
        energy = self.preview.energy
        lead = self.preview.lead
        if session.input_current(self.preview.key):
            voice_trace.hypothesis(value, self.preview.sent)
            if value.get('kind') == 'stt_overlap':
                self.preview.window_preview = None
                if (
                    session.pause_snapshots
                    and self.preview.local_overlap
                    and session.luna
                    and session.endpoint
                    and energy.incremental
                    and energy.pause
                    and not energy.prefix
                    and session.s.voice_adaptive_preview
                    and not session.audio_end
                    and self.preview.stopped_at is None
                    and not lead.attempts
                    and value['text']
                    and energy.last_loud_ms
                    and energy.last_loud_ms <= value['through_ms'] <= self.preview.sent
                    and not (session.monitor and session.monitor.continuation)
                ):
                    from ravora.developer_reference import safe

                    words = ' '.join(value['text'].split())
                    if 5 <= len(words) <= 1000 and safe(words):
                        self.preview.window_preview = (value['through_ms'], words, value['anchor'])
                        lead.metrics['overlap_candidates'] = lead.metrics.get('overlap_candidates', 0) + 1
                        self.preview.offer_overlap(self.preview.sent - energy.last_loud_ms)
                return
            if value.get('kind') == 'input_complete' and self.preview.split and not session.audio_end:
                return
            if self.hints and value.get('kind') == 'stt_window' and not session.audio_end:
                self.hints.observe(value['text'], value['through_ms'], self.preview.sent)
            if value.get('kind') == 'stt_window' and not session.audio_end:
                self.sources.observe(value['text'], value['through_ms'])
            if value.get('kind') == 'stt_preview':
                # 実在する入力と確認可能な音声区間だけで仮生成を許す。
                # 表示・表情・終話は本来の stt_partial が届くまで動かさない。
                if (
                    self.tail_preview
                    and not session.audio_end
                    and self.preview.stopped_at is None
                    and energy.last_loud_ms
                    and (
                        value['through_ms'] == self.preview.sent
                        or (
                            self.preview.ready_to_draft(value['through_ms'])
                            and self.preview.sent - value['through_ms'] <= 160
                        )
                    )
                    and not energy.quiet_speech.waiting(self.preview.sent)
                    and not (session.monitor and session.monitor.continuation)
                ):
                    words = ' '.join(value['text'].split())
                    if self.sources.wiki:
                        self.sources.wiki.observe(
                            energy.prefix + words, value['through_ms'], self.preview.sent, full=True
                        )
                    lead.preview(
                        energy.prefix + words,
                        self.preview.sent,
                        self.preview.sent - energy.last_loud_ms,
                        self.preview.prepare_draft,
                        energy.pause,
                        prefix=energy.prefix,
                        early=bool(
                            self.preview.ready_to_draft(value['through_ms'])
                            and (not energy.pause.active or value['through_ms'] != self.preview.sent)
                        ),
                    )
                return
            if value.get('kind') == 'stt_block':
                # 未完の前半は画面、JEV、返答モデル、終話判定に渡さない。
                if (
                    session.pause_snapshots
                    and lead
                    and session.s.memory_enabled
                    and not session.prefix
                    and not session.audio_end
                    and 0 < value.get('through_ms', 0) <= self.preview.sent
                ):
                    lead.prefetch_block(value['text'], self.preview.sent)
                return
            if value.get('kind') == 'stt_activity':
                session.evaluate(
                    'event',
                    {
                        'kind': 'stt_activity',
                        'type': value.get('type'),
                        'offset_ms': value.get('offset_ms'),
                    },
                )
                if self.preview.detector and not session.audio_end:
                    self.preview.detector.activity(value)
                return
            if value.get('kind') == 'stt_partial':
                self.preview.window_preview = None
                if session.prefix:
                    if not value['text'].strip():
                        return
                    value = {
                        **value,
                        'text': session.prefix + ' ' + value['text'],
                        'final_chars': len(session.prefix) + 1 + value.get('final_chars', 0),
                    }
                # 先に閉じた区間の遅い結果を、その後の発声まで聞き取ったものとして扱わない。
                offset = value.pop('fixed_until_ms', None)
                if self.tail_check and not self.preview.split:
                    self.tail_check.observe(offset)
                first_part = self.preview.split and not value.pop('tail', False)
                if first_part and self.preview.split.resumed:
                    return  # 遅着した前半の結果を、訂正後の仮案には使わない。
                limit = self.preview.split.mark if first_part else float('inf')
                if session.pause_snapshots and not value.get('segment_final'):
                    # 短窓は stt_window 専用。復号中に続きを受信した場合も古い全文を使わない。
                    limit = value.get('snapshot_until_ms', 0)
                    if not (0 < limit <= self.preview.sent and limit >= (energy.last_loud_ms or 0)):
                        return
                held = self.preview.held_sound
                if held and (value['text'] != held[1] or not energy.quiet_speech.ambiguous_after(held[0])):
                    self.preview.resolve_sound(None)
                if (
                    self.hints
                    and self.hints.semantic is not None
                    and not session.audio_end
                    and not session.prefix
                    and not value.get('segment_final')
                    and 0 < limit <= self.preview.sent
                ):
                    self.hints.observe(value['text'], limit, self.preview.sent, full=True)
                if (
                    not session.audio_end
                    and not value.get('segment_final')
                    and 0 < limit <= self.preview.sent
                ):
                    self.sources.observe(value['text'], limit, full=True)
                if self.preview.detector and not session.audio_end:
                    self.preview.detector.transcript(value, min(limit, session.audio_size / 32))
                if session.listening_face:
                    session.update_listening_face(value)
                if self.preview.early is not None and not self.preview.defer_reaction():
                    self.preview.early.offer(value)
                if lead:
                    if session.session_memory:
                        focus = update_focus(value['text'])
                        if focus:
                            voice_trace.mark(
                                'request_focus',
                                len(focus.get('個数の指定', ())),
                                len(focus.get('順序・範囲の指定', ())),
                                int('言い直した箇所' in focus),
                            )
                    lead.observe(value, min(limit, self.preview.sent))
                    # 本人用の全文では履歴も先読みする。入力・権限・予算は送信直前に再確認する。
                    if (
                        session.pause_snapshots
                        and self.preview.draft
                        and not value.get('segment_final')
                        and not session.audio_end
                        and self.preview.stopped_at is None
                        and not energy.prefix
                        and energy.last_loud_ms
                        and (self.preview.private_draft or limit - energy.last_loud_ms >= 80)
                        and not (session.monitor and session.monitor.continuation)
                    ):
                        self.preview.draft.prefetch_reference(
                            ' '.join(value['text'].split()),
                            limit,
                            documents_only=not self.preview.private_draft,
                        )
                    await self.preview.consider(True)
                    if self.tail_check and not self.preview.split and not session.audio_end:
                        self.tail_check.consider(self.preview.sent, energy, value, self.prime)
                    self.prime()
            await session.send(
                {
                    **value,
                    'input_id': self.preview.input_id,
                    'stt_elapsed_ms': (time.monotonic() - self.begin) * 1000,
                }
            )

    async def transcribe_rest(self, prefix):
        """再発声後の認識。時刻と文面は発話全体のものに直してから渡す。"""
        session = self.preview.session
        energy = self.preview.energy
        lead = self.preview.lead

        async def emit_rest(value):
            voice_trace.hypothesis(value, self.preview.sent)
            kind = value.get('kind')
            if kind == 'input_complete':
                return
            if kind == 'stt_activity':
                value = {**value, 'offset_ms': value['offset_ms'] + self.preview.split.mark}
            if kind == 'stt_partial':
                if value['text'].strip():
                    energy.quiet_speech.words = True
                value = {
                    **value,
                    'text': prefix + ' ' + value['text'],
                    'final_chars': len(prefix) + 1 + value.get('final_chars', 0),
                    'tail': True,
                }
            await self.emit(value)

        seconds = session.max_input_seconds - int(self.preview.split.mark / 1000)
        rest, _ = session.records.create(
            hashlib.sha256((self.preview.input_id + ':rest').encode()).hexdigest()[:32], 'audio', b''
        )
        if not session._dispatch_recognition(rest, seconds):
            raise EdgeError(session.records.info(rest)['code'] or 'STT_SESSION_LIMIT')
        billing = {}
        started = time.monotonic()
        state, code = 'completed', None
        try:
            value, _ = await session.clients.transcribe_frames(
                self.preview.split.frames(),
                emit_rest,
                model=session.recognition_model,
                timeout=session.s.stt_timeout,
                language=self.language,
                billing_usage=billing,
                **self.stream_limit,
            )
            return value
        except BaseException as exc:
            code = error_code(exc)
            if code == 'STT_NO_FINAL_TRANSCRIPT':
                # 咳や物音だけなら、先に確定した文面をそのまま使う。
                state = 'empty'
                tail = energy.quiet_speech
                if tail.words or tail.speech_ms >= 100:
                    # Do not answer the pre-correction request when the rest is unresolved.
                    raise
                # 追加区間が無発話と確認できてから、確定済みの前半だけで新しく作り直す。
                # 破棄済みの音声や判定を復活させない。
                lead.observe(
                    dict(text=prefix, final_chars=len(prefix), segment_final=True), self.preview.sent
                )
                await self.preview.consider(True)
                return ''
            state = 'outcome_unknown' if 'CONNECTION' in code or 'DEADLINE' in code else 'failed'
            raise
        finally:
            session.records.usage(
                rest,
                {
                    'local_diagnostics': {
                        **billing,
                        'part_of': self.preview.key,
                        'offset_ms': self.preview.split.mark,
                    }
                },
                (time.monotonic() - started) * 1000,
            )
            session.records.state(rest, state, code, language=self.language)
