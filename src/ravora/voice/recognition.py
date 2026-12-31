"""Stream recognition, continuation and final transcript handling."""

import asyncio
import hashlib
import time
from array import array
from types import SimpleNamespace

from ravora.comments import clean
from ravora.developer_identity import viewer_key
from ravora.edge_grpc import EdgeClients, EdgeError
from ravora.host_pipeline import VoiceLead, asks_for_reply, turn_cue
from ravora.voice.capture import EarlyFinish
from ravora.voice.errors import error_code
from ravora.voice.recognition_preview import RecognitionPreview


async def recognize(session, key, language, *, endpoint_factory):
    """Finalize a single input before releasing it to the reply path."""
    begin = time.monotonic()
    input_id = session.input_id
    early = session.early

    def lookup(text):
        if not session.s.memory_enabled:
            return ()
        owner = viewer_key('developer-mock' if session.mock else 'developer', session.s.developer_id)
        notes, _ = session.store.conversation_memories(owner, text, session.s)
        return [item['memory_id'] for item in notes]

    lead = (
        VoiceLead(lookup, adaptive=session.s.voice_adaptive_preview)
        if language == 'ja-JP' and early
        else None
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
    stream = _RecognitionStream(preview, language, begin)
    try:
        text, diagnostics = await session.clients.transcribe_frames(
            stream.frames(),
            stream.emit,
            model=session.s.voice_stt_model,
            timeout=session.s.stt_timeout,
            language=language,
            billing_usage=stream.billing_usage,
            **stream.stream_limit,
        )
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
        if getattr(session, 'flow', None):
            session.flow.mark('final')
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
        if early is not None:
            early.seal(clean(text, 1000))
        if not session.input_current(key):
            return
        await session.respond(clean(text, 1000), language, lead=lead, draft=preview.draft)
        early = None  # respond owns final reaction cleanup once it accepts the transcript.
    except BaseException as exc:
        code = error_code(exc)
        if session.key == key:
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
        if early is not None:
            await early.close()
            early = None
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
            await session.send({'kind': 'error', 'code': code, 'input_id': input_id})
    finally:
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
        if early is not None and not session.input_current(key):
            await early.close()
        if session.key == key and session.phase == 'failed' and session.monitor:
            await session.stop_monitor()


class _RecognitionStream:
    """Use one time base for audio packets, including a resumed utterance."""

    def __init__(self, preview, language, begin):
        self.preview = preview
        self.language = language
        self.begin = begin
        session = preview.session
        self.reflex = session.reflex
        session.reflex = None
        # The file upload limit remains independent of the live streaming limit.
        self.stream_limit = (
            {'max_seconds': session.max_input_seconds} if session.max_input_seconds > 30 else {}
        )
        self.billing_usage = {}
        self.onset_settings = (
            {'handsfree_onset_dbfs': session.s.handsfree_onset_dbfs}
            if session.end_mode == 'handsfree'
            else {}
        )
        self.queue = session.queue
        self.overlap = preview.local_overlap and preview.detector is not None

        self.tail_check = None
        if self.overlap and session.endpoint and session.s.voice_tail_check:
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
            self.preview.consider()
            self.prime()
            return
        self.preview.sent += len(value) / 32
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
            self.preview.consider()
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
        if not (settled or behind) or not session.records.can_dispatch(
            session.max_input_seconds - int(self.preview.sent / 1000), session.s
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
        early = self.preview.early
        if session.input_current(self.preview.key):
            if value.get('kind') == 'input_complete' and self.preview.split and not session.audio_end:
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
                if self.preview.detector and not session.audio_end:
                    self.preview.detector.transcript(value, min(limit, session.audio_size / 32))
                if session.listening_face:
                    session.update_listening_face(value)
                if early is not None and not self.preview.defer_reaction():
                    early.offer(value)
                if lead:
                    lead.observe(value, min(limit, self.preview.sent))
                    self.preview.consider(True)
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
        session.records.prepare_audio(
            rest,
            SimpleNamespace(duration=seconds),
            session.s,
            'cloud_speech_grpc',
            session.s.voice_stt_model,
        )
        if not session.records.dispatch(rest, session.s):
            raise EdgeError(session.records.info(rest)['code'] or 'STT_SESSION_LIMIT')
        billing = {}
        started = time.monotonic()
        state, code = 'completed', None
        try:
            value, _ = await session.clients.transcribe_frames(
                self.preview.split.frames(),
                emit_rest,
                model=session.s.voice_stt_model,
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
                self.preview.consider(True)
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
