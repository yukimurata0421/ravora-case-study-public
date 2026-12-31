"""Manage one reply from input admission through synthesis and cleanup."""

import asyncio
import time
import uuid
from contextlib import aclosing

from ravora.comments import Comment
from ravora.dialogue_router import DialogueRoute
from ravora.edge_grpc import EdgeClients, EdgeError, pcm_wave
from ravora.persona import asked_listener_in_japanese
from ravora.ray_character import PublicOutput
from ravora.settings import streaming_voice
from ravora.voice import reply_text
from ravora.voice.errors import error_code


async def respond(session, text, language, *, lead=None, draft=None):
    """Reserve, generate and synthesize one turn. Playback requires a separate acknowledgement."""
    return await _Response(session, text, language, lead, draft).run()


class _Response:
    """Keep this turn's token, queue, producer and cleanup together."""

    def __init__(self, session, text, language, lead, draft):
        self.session = session
        self.text = text
        self.language = language
        self.lead = lead
        self.draft = draft
        self.key = session.key
        self.input_id = session.input_id
        self.begin = time.monotonic()
        self.token = None
        self.tasks = []
        self.stop = asyncio.Event()
        self.queue = asyncio.Queue(maxsize=4)
        self.errors = []
        self.reply = []
        self.audio = bytearray()
        self.host_reply = None
        self.adopted = None
        self.delivery_job = lead.delivery if lead else None
        self.metrics = {
            'profile': 'fast_streaming',
            'first_text_ms': None,
            'first_pcm_ms': None,
            'characters': 0,
            'pcm_packets': 0,
            'provider_requests': 0,
        }

    def elapsed(self):
        return (time.monotonic() - self.begin) * 1000

    async def accept(self):
        """Claim the input before announcing a new turn."""
        session = self.session
        key = self.key
        input_id = self.input_id
        text = self.text
        language = self.language
        metrics = self.metrics
        comment = Comment(
            'ray-initiative' if session.initiative else 'developer-mock' if session.mock else 'developer',
            session.inbox.session,
            input_id,
            'ray' if session.initiative else session.s.developer_id,
            'Ray' if session.initiative else 'Developer',
            text,
            time.time(),
        )
        if session.inbox.put(comment) != 'queued':
            raise EdgeError('INPUT_NOT_QUEUED')
        selected = session.inbox.take()
        if not selected or selected['receipt'] != comment.receipt:
            raise EdgeError('INPUT_QUEUE_MISMATCH')
        _, self.viewer = session.inbox.claimed(comment.receipt)
        self.token = session.fence.begin(uuid.uuid4().hex)
        session.token = self.token
        self.turn = self.token['turn_id']
        if not session.inbox.bind(comment.receipt, self.turn):
            raise EdgeError('COMMENT_NO_LONGER_AVAILABLE')
        session.receipt = comment.receipt
        session.viewer = self.viewer
        session.phase = 'responding'
        if session.character:
            session.character_epoch = session.character.begin(
                key, text, initiative=session.initiative, viewer=self.viewer, opening=session.followup
            )
            # begin() incorporates the final transcript; preserve the face already shown while listening.
            if session.early and session.early.value:
                session.character.react(session.character_epoch, session.early.value['reaction'])
        session.memory.wake()
        session.records.state(key, 'accepted', language=language, source=comment.receipt)
        session.evaluate('update', turn_id=self.turn, transcript=text, outcome='responding')
        self.developer_speaker = session.store.start(
            self.turn, session.s.mode + ':' + self.viewer, text, developer_id=session.s.developer_id
        )
        if session.review_input:
            from ravora.emotion_review import eligible

            if not self.developer_speaker or language != 'ja-JP' or not eligible(text):
                session.review_input = None
        if session.early is None:
            session.early = session.make_reactions(key, input_id)
        session.early.bind(self.turn)
        self.sample_rate = session.output_rate(language)
        self.packet_bytes = self.sample_rate * 2 // 10  # 100 ms
        metrics['sample_rate'] = self.sample_rate
        await session.send(
            {
                'kind': 'turn',
                'input_id': input_id,
                'token': self.token,
                'sample_rate': self.sample_rate,
                'text': '' if session.initiative else text,
            }
        )

    async def retrieve(self):
        """Choose the dialogue route and bound the time spent waiting for context."""
        session = self.session
        text = self.text
        viewer = self.viewer
        developer_speaker = self.developer_speaker
        metrics = self.metrics
        turn = self.turn
        self.route = DialogueRoute()
        if session.character:
            route_history = await asyncio.to_thread(
                session.store.history, session.s.mode + ':' + viewer, 4, turn_id=turn
            )
            route_history += session.store.opening_history(
                session.character, session.character_epoch, session.s.mode
            )
            self.route = session.character.route(
                session.character_epoch, text, route_history, initiative=session.initiative
            )
        self.rag = self.route.allow_retrieval(metrics, text)
        self.owner_lookup = (
            developer_speaker
            and session.s.memory_enabled
            and session.s.context_enabled
            and getattr(session.store, 'needs_reference', lambda _: False)(text)
        )
        self.semantic_enabled = (
            self.rag and session.s.memory_enabled and session.s.semantic_memory_mode != 'off'
        )
        self.candidates = ()
        if self.semantic_enabled:
            session.early.semantic_viewer = viewer
            lookup = time.monotonic()
            self.candidates = await asyncio.to_thread(
                session.store.episode_candidates,
                viewer,
                text,
                scope=session.s.mode,
                limit=session.s.semantic_candidate_limit,
                max_chars=session.s.semantic_max_chars,
            )
            metrics['semantic_lookup_ms'] = round((time.monotonic() - lookup) * 1000, 3)
            metrics['semantic_candidates'] = len(self.candidates)
            if session.s.semantic_memory_mode == 'jev':
                session.early.candidates = self.candidates
            session.early.previous_message = (
                session.store.semantic_previous_message(viewer, scope=session.s.mode, turn_id=turn)
                if self.candidates
                else ''
            )
        if not session.initiative:
            session.early.finalize(text)
        metrics['memory_wait_ms'] = 0.0
        self.decision_deadline = time.monotonic() + session.s.semantic_wait_ms / 1000

    async def emit(self, value):
        session = self.session
        if session.current(self.token):
            await session.send(
                {
                    **value,
                    'token': self.token,
                    'input_id': self.input_id,
                    'server_elapsed_ms': self.elapsed(),
                }
            )

    def prepare(self, provider, operation, model, *, local=False):
        session = self.session
        turn = self.turn
        call = session.store.prepare_call(
            turn,
            provider,
            operation,
            {'profile': 'fast_streaming'},
            model=model,
            mode='local' if local else session.s.mode,
        )
        if not session.current(self.token) or not session.source_current(turn):
            session.store.call_state(call, 'cancelled_before_send')
            raise EdgeError('TURN_CANCELLED')
        if provider == 'gemini' and not session.mock and session.s.monthly_reply_llm_usd:
            return call
        session.store.call_state(
            call, 'dispatched' if not session.mock else 'simulated', attempted=not session.mock
        )
        if not session.mock and not local:
            self.metrics['provider_requests'] += 1
        return call

    def prepare_reply(self):
        session = self.session
        turn = self.turn
        if session.luna is None:
            return self.prepare('gemini', 'stream_generate', session.s.gemini_model)
        if not session.current(self.token) or not session.source_current(turn):
            raise EdgeError('TURN_CANCELLED')
        return session.luna.prepare(session.store, turn, 'voice_reply')

    def failed(self, call, exc):
        session = self.session
        code = error_code(exc)
        unknown = 'CONNECTION' in code or 'DEADLINE' in code or code == 'TURN_CANCELLED'
        session.store.call_state(call, 'outcome_unknown' if unknown else 'failed', code=code)

    async def put(self, value):
        while not self.stop.is_set():
            try:
                await asyncio.wait_for(self.queue.put(value), 0.1)
                return
            except TimeoutError:
                pass

    async def synthesize(self):
        """Consume checked sentences and account for the audio actually produced."""
        session = self.session
        language = self.language
        lead = self.lead
        turn = self.turn
        token = self.token
        text = self.text
        audio = self.audio
        reply = self.reply
        sample_rate = self.sample_rate
        metrics = self.metrics
        local_voice = session.local_speech(language)
        # ローカル合成は文字数枠を使わない。Google へ切り替える時に確保する。
        deferred_reserve = bool(lead and lead.draft or local_voice)
        reservation = (
            session.store.reserve(session.s.max_reply_chars, session.s.monthly_tts_chars)
            if not session.mock and not deferred_reserve
            else None
        )
        self.tasks = [asyncio.create_task(reply_text.generate(self))]
        call = None
        first_delta = None

        async def texts():
            if first_delta is not None:
                yield first_delta.speech if isinstance(first_delta, PublicOutput) else first_delta
            while True:
                value = await self.queue.get()
                if value is None:
                    if self.errors:
                        raise EdgeError(self.errors[0])
                    return
                if session.character and not isinstance(value, PublicOutput):
                    raise EdgeError('PUBLIC_OUTPUT_TYPE_REQUIRED')
                yield value.speech if isinstance(value, PublicOutput) else value

        try:
            async with asyncio.timeout(session.s.turn_timeout):
                if (
                    session.character
                    or session.early.candidates
                    or (not session.mock and session.s.monthly_reply_llm_usd)
                ):
                    # An unadmitted generation cannot dispatch TTS. The wire adapter also waits for text.
                    first_delta = await self.queue.get()
                    if first_delta is None:
                        raise EdgeError(self.errors[0] if self.errors else 'EMPTY_GENERATED_REPLY')
                if self.adopted:
                    audio_stream = self.adopted.audio(first_delta)
                elif local_voice:
                    call = self.prepare('tts', 'synthesize_parts', local_voice.voice, local=True)
                    metrics['tts_route'] = getattr(local_voice, 'route', 'kanon')

                    def fallback(remaining, exc):
                        nonlocal call, reservation
                        code = error_code(exc)
                        session.store.call_state(call, 'failed', code=code)
                        call = None
                        metrics.update(tts_route='google_after_local', tts_fallback=code)
                        reservation = session.store.reserve(
                            session.s.max_reply_chars, session.s.monthly_tts_chars
                        )
                        call = self.prepare(
                            'tts',
                            'streaming_synthesize',
                            streaming_voice(session.s.voice_tts_voice, language),
                        )
                        return session.clients.synthesize_stream(remaining, language=language)

                    if self.host_reply and self.host_reply.kanon:
                        local_voice = local_voice.with_acting(lambda: self.host_reply.acting)
                    audio_stream = local_voice.stream(texts(), fallback)
                else:
                    if deferred_reserve and not session.mock:
                        reservation = session.store.reserve(
                            session.s.max_reply_chars, session.s.monthly_tts_chars
                        )
                    call = self.prepare(
                        'tts', 'streaming_synthesize', streaming_voice(session.s.voice_tts_voice, language)
                    )
                    tts_options = {'language': language} if isinstance(session.clients, EdgeClients) else {}
                    if getattr(session, 'flow', None):
                        session.flow.mark('tts_part')
                    audio_stream = session.clients.synthesize_stream(texts(), **tts_options)
                async with aclosing(audio_stream) as packets:
                    async for pcm in packets:
                        if self.host_reply and self.host_reply.preview and not audio:
                            await self.tasks[0]
                            if self.errors or reply != [self.host_reply.preview.speech]:
                                raise EdgeError(
                                    self.errors[0] if self.errors else 'PUBLIC_OUTPUT_PREVIEW_MISMATCH'
                                )
                        if not session.current(token) or not session.source_current(turn):
                            raise EdgeError('TURN_CANCELLED')
                        if len(pcm) % 2 or len(audio) + len(pcm) > 30 * 2 * sample_rate:
                            raise EdgeError('PCM_LIMIT_OR_ALIGNMENT')
                        if metrics['first_pcm_ms'] is None:
                            if session.monitor:
                                # 息継ぎ後の立ち上がりを第一声に被せない。無音時の固定待ちはない。
                                await asyncio.wait_for(session.monitor.clear.wait(), timeout=0.6)
                                if not session.current(token) or not session.source_current(turn):
                                    raise EdgeError('TURN_CANCELLED')
                                if not session.duplex:
                                    await session.stop_monitor()
                            if getattr(session, 'flow', None):
                                session.flow.mark('tts_pcm')
                            metrics['first_pcm_ms'] = self.elapsed()
                            if self.host_reply and self.delivery_job:
                                # 最初の送出時点で判定を固定。遅着時に演技や履歴を上書きしない。
                                choice = self.delivery_job.ready(text)
                                metrics['host_delivery_fallback'] = self.host_reply.decision
                                metrics['host_delivery_parallel'] = choice
                                if choice:
                                    self.host_reply.decision = choice
                                    metrics['host_delivery_selected'] = choice
                        audio.extend(pcm)
                        for index in range(0, len(pcm), self.packet_bytes):
                            if not session.current(token):
                                raise EdgeError('TURN_CANCELLED')
                            await session.send_pcm(token, pcm[index : index + self.packet_bytes])
                            metrics['pcm_packets'] += 1
                await asyncio.gather(*self.tasks)
            if self.errors:
                raise EdgeError(self.errors[0])
            if not audio or not reply:
                raise EdgeError('EMPTY_GENERATED_REPLY')
            if call:
                session.store.call_state(call, 'accepted')
            if reservation:
                session.store.usage_complete(reservation)
        except BaseException as exc:
            if call:
                self.failed(call, exc)
            raise

    async def complete(self):
        """Record generated audio. The session still owns the playback receipt."""
        session = self.session
        token = self.token
        language = self.language
        turn = self.turn
        audio = self.audio
        reply = self.reply
        sample_rate = self.sample_rate
        metrics = self.metrics
        draft = self.draft
        lead = self.lead
        if not session.source_current(turn):
            raise EdgeError('COMMENT_NO_LONGER_AVAILABLE')
        path = session.output / (turn + '-0.wav')
        path.write_bytes(pcm_wave(audio, sample_rate))
        session.expected_frames = len(audio) // 2
        metrics['first_audio_ready_ms'] = self.elapsed()
        session.store.record_utterance(turn, 0, ''.join(reply), path, session.expected_frames / sample_rate)
        # The worklet can drain a short reply while its phonemes are still being estimated.
        await self.emit({'kind': 'audio_end', 'frames': session.expected_frames})
        if session.phone_aligner is not None and language == 'en-US':
            try:
                aligned = await asyncio.to_thread(session.phone_aligner, ''.join(reply), bytes(audio))
            except Exception:
                aligned = {'status': 'alignment_failed'}
            if not session.current(token) or not session.source_current(turn):
                raise EdgeError('TURN_CANCELLED')
            metrics['phone_alignment'] = aligned['status']
            if aligned['status'] == 'aligned':
                metrics['phone_alignment_ms'] = aligned['elapsed_ms']
            await self.emit({'kind': 'phonemes', **aligned})
        metrics.update(
            jev_requests=session.early.sequence,
            early_reaction_requests=session.early.phase_requests['partial'],
            final_reaction_requests=session.early.phase_requests['final'],
            early_reactions_emitted=session.early.phase_emitted['partial'],
        )
        if self.adopted and self.adopted.tts_route:
            metrics.update(self.adopted.tts_route)
        if draft:
            lead.metrics['draft_requests'] = draft.total_requests
            metrics['provider_requests'] += draft.total_requests
        if self.delivery_job:
            metrics['classification_requests'] = self.delivery_job.requests
            metrics['provider_requests'] += self.delivery_job.requests
        if not session.mock:
            metrics['provider_requests'] += session.early.sequence
        metrics.update(total_ms=self.elapsed(), pcm_frames=session.expected_frames)
        if session.character:
            metrics['character'] = session.character.metrics()
            with session.memory.lock:
                metrics['character_memory'] = dict(session.memory.character_counts)
        spoken_reply = ''.join(reply)
        session.generated_asked = asked_listener_in_japanese(spoken_reply) if language == 'ja-JP' else None
        session.store.finish(turn, spoken_reply, 'completed', metrics)
        session.inbox.finish(session.receipt, 'generated')
        session.phase = 'generated'
        session.evaluate('update', reply=spoken_reply, backend=metrics, outcome='generated')
        await self.emit({'kind': 'complete', 'metrics': metrics})

    async def run(self):
        session = self.session
        key = self.key
        input_id = self.input_id
        metrics = self.metrics
        failure = None
        try:
            await self.accept()
            await self.retrieve()
            await self.synthesize()
            await self.complete()
        except BaseException as exc:
            code = error_code(exc)
            if session.key == key:
                session.evaluate('update', outcome='failed', error=code)
            if self.token:
                session.store.finish(
                    self.token['turn_id'],
                    ''.join(self.reply),
                    'cancelled' if session.cancelled.is_set() else 'failed',
                    metrics,
                )
                if session.receipt:
                    session.inbox.finish(
                        session.receipt, 'cancelled' if session.cancelled.is_set() else 'failed', code
                    )
            if not session.cancelled.is_set():
                session.phase = 'failed'
                failure = {'kind': 'error', 'code': code, 'input_id': input_id, 'token': self.token}
                if metrics.get('character_output_format_errors') and code.startswith('PUBLIC_'):
                    failure['reply_rejected'] = True
        finally:
            self.stop.set()
            for task in self.tasks:
                if not task.done():
                    task.cancel()
            if self.tasks:
                await asyncio.gather(*self.tasks, return_exceptions=True)
            if session.early is not None and not session.input_current(key):
                await session.early.close()
        if failure and session.key == key and not session.cancelled.is_set():
            if session.character:
                session.character.cancel(event=key)
            await session.send(failure)
