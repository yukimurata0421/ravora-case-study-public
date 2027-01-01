"""本人用会話の生成・合成。再生確認はセッション側で行う。"""

import asyncio
import sys
import time
import uuid
from array import array
from contextlib import aclosing

from ravora import voice_trace
from ravora.chat.messages import Comment
from ravora.dialogue_router import DialogueRoute
from ravora.edge_grpc import EdgeClients, EdgeError, pcm_wave
from ravora.persona import asked_listener_in_japanese
from ravora.ray_character import PublicOutput
from ravora.settings import streaming_voice
from ravora.voice import reply_text
from ravora.voice.errors import error_code
from ravora.voice.played_audio import VoicePlayout


def _leading_quiet_frames(pcm, rate):
    """本人用Irodoriの先頭一片。微小音だけの連続窓でも、最初の音の前を20 ms残す。"""
    if rate != 48000 or len(pcm) < rate * 2 * 70 // 1000 or len(pcm) % 2:
        return 0
    step = rate * 5 // 1000
    samples = array('h', pcm[: step * 14 * 2])
    if sys.byteorder != 'little':
        samples.byteswap()
    for n, sample in enumerate(samples):
        if abs(sample) > 16:
            return max(0, n // step - 4) * step
    return 10 * step


def _pcm_packets(pcm, size, *, combine_first):
    """すでに届いた先頭の2パケットだけをまとめる。続きは待たない。"""
    offset = 0
    if combine_first and len(pcm) > size:
        offset = 2 * size
        yield pcm[:offset]
    for index in range(offset, len(pcm), size):
        yield pcm[index:index + size]


async def respond(session, text, language, *, lead=None, draft=None, handsfree=False, typed=False):
    """現在のターンに対してのみ、原稿・反応・合成音声を順に送る。"""
    return await _Response(session, text, language, lead, draft, typed=typed).run(handsfree)


class _Response:
    """一つの入力に対する生成と合成。取り消されたターンの音声や予約を次の入力と共有しない。"""

    def __init__(self, session, text, language, lead, draft, *, typed=False):
        self.session = session
        self.text = text
        self.language = language
        self.lead = lead
        self.draft = draft
        self.typed = typed
        self.head = None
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
        self.link_failure = None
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
        # 端末内の先行合成は返答全体の検査前に外へ出さない。
        self.local_line = None

    def elapsed(self):
        return (time.monotonic() - self.begin) * 1000

    async def accept(self):
        """入力を取得し、現ターンのトークンを確保してから応答の開始を通知する。"""
        session = self.session
        input_id = self.input_id
        text = self.text
        language = self.language
        key = self.key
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
        self.metrics['sample_rate'] = self.sample_rate
        if session.session_memory and session.duplex and self.developer_speaker and language == 'ja-JP':
            session.playout = VoicePlayout(self.sample_rate, self.audio, self.reply, self.metrics)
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
        """対話の参照範囲を決定し、反応と記憶選択の期限を確定する。"""
        session = self.session
        text = self.text
        viewer = self.viewer
        lead = self.lead
        turn = self.turn
        developer_speaker = self.developer_speaker
        metrics = self.metrics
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
        self.spoken_lookup = (
            developer_speaker
            and lead is not None
            and session.luna is not None
            and bool(getattr(session.store, 'console_allowance', None))
            and session.s.memory_enabled
            and session.s.context_enabled
        )
        self.owner_lookup = (
            developer_speaker
            and session.s.memory_enabled
            and session.s.context_enabled
            and (self.spoken_lookup or getattr(session.store, 'needs_reference', lambda _: False)(text))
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
        """生成と並行してPCMを送り、検査済みの本文と音声がそろった時だけ合成を精算する。"""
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
        self.local_voice = session.local_speech(language)
        # ローカル合成は文字数枠を使わない。Google へ切り替える時に確保する。
        deferred_reserve = bool(lead and lead.draft or self.local_voice)
        reservation = (
            session.store.reserve(session.s.max_reply_chars, session.s.monthly_tts_chars)
            if not session.mock and not deferred_reserve
            else None
        )
        self.tasks = [asyncio.create_task(reply_text.generate(self))]

        async def check_preview():
            await self.tasks[0]
            expected = self.local_line or self.host_reply.preview.speech
            if self.errors or reply != [expected]:
                raise EdgeError(self.errors[0] if self.errors else 'PUBLIC_OUTPUT_PREVIEW_MISMATCH')

        call = None
        first_delta = None
        opening = ''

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
                if self.adopted and self.adopted.voice:
                    if session.playout:
                        session.playout.parts = self.adopted.completed_parts
                    audio_stream = self.adopted.audio(first_delta)
                elif self.local_voice:
                    if self.head:
                        call = self.head.take()
                        self.local_voice = self.local_voice.with_head(self.head)
                    else:
                        call = self.prepare('tts', 'synthesize_parts', self.local_voice.voice, local=True)
                    metrics['tts_route'] = getattr(self.local_voice, 'route', 'kanon')

                    def fallback(remaining, exc):
                        nonlocal call, reservation
                        code = error_code(exc)
                        session.store.call_state(call, 'failed', code=code)
                        call = None
                        metrics.update(tts_route='google_after_local', tts_fallback=code)
                        voice_trace.mark('tts_fallback')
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
                        style = ''
                        if (not self.head and self.host_reply.acting == 'normal'
                                and metrics['tts_route'] == 'irodori'):
                            from ravora.host_pipeline import owner_style

                            style = owner_style(self, self.host_reply.acting)
                            if style:
                                metrics['local_voice_acting'] = style
                        self.local_voice = self.local_voice.with_acting(lambda: style or self.host_reply.acting)

                    async def checked_fallback(remaining, exc):
                        # クラウドへの切替は合成の例外時にも、照合が済むまで許可しない。
                        await check_preview()
                        if not session.current(token) or not session.source_current(turn):
                            raise EdgeError('TURN_CANCELLED')
                        async with aclosing(fallback(remaining, exc)) as packets:
                            async for pcm in packets:
                                yield pcm

                    if session.playout and hasattr(self.local_voice, 'with_completed_parts'):
                        self.local_voice = self.local_voice.with_completed_parts(session.playout.parts)
                    audio_stream = self.local_voice.stream(
                        texts(), checked_fallback if self.local_line else fallback
                    )
                else:
                    if deferred_reserve and not session.mock:
                        reservation = session.store.reserve(
                            session.s.max_reply_chars, session.s.monthly_tts_chars
                        )
                    call = self.prepare(
                        'tts', 'streaming_synthesize', streaming_voice(session.s.voice_tts_voice, language)
                    )
                    tts_options = {'language': language} if isinstance(session.clients, EdgeClients) else {}
                    audio_stream = session.clients.synthesize_stream(texts(), **tts_options)
                async with aclosing(audio_stream) as packets:
                    async for pcm in packets:
                        part = getattr(pcm, 'part', None)
                        # 先行合成済みなら、作った時刻と送り出した時刻を二重に数えない。
                        if not (self.adopted and self.adopted.voice):
                            voice_trace.mark('tts_pcm', len(pcm) // 2, sample_rate)
                        if not audio and (self.local_line or (self.host_reply and self.host_reply.preview)):
                            await check_preview()
                        if not session.current(token) or not session.source_current(turn):
                            raise EdgeError('TURN_CANCELLED')
                        if (
                            len(pcm) % 2
                            or len(audio) + len(pcm) + 2 * metrics.get('leading_silence_frames', 0)
                            > 30 * 2 * sample_rate
                        ):
                            raise EdgeError('PCM_LIMIT_OR_ALIGNMENT')
                        combine_first = False
                        if metrics['first_pcm_ms'] is None:
                            if session.monitor:
                                # 息継ぎ後の立ち上がりを第一声に被せない。無音時の固定待ちはない。
                                await asyncio.wait_for(session.monitor.clear.wait(), timeout=0.6)
                                if not session.current(token) or not session.source_current(turn):
                                    raise EdgeError('TURN_CANCELLED')
                                if not session.duplex:
                                    await session.stop_monitor()
                            if (
                                session.session_memory
                                and getattr(session.luna, 'early_dispatch', False)
                                and language == 'ja-JP'
                                and getattr(self.local_voice, 'route', None) == 'irodori'
                                and not metrics.get('tts_fallback')
                                and not (self.adopted and self.adopted.tts_route.get('tts_fallback'))
                            ):
                                # 保存と実送出は同じサンプル列。2片目以降や文間の休止は残す。
                                trim = _leading_quiet_frames(pcm, sample_rate)
                                metrics['leading_silence_frames'] = trim
                                pcm = pcm[2 * trim :]
                                # Irodoriが既に返した先頭片だけを最大200 msまとめて渡す。
                                # 次の片を待たず、以後は100 msずつ割り込みを確認する。
                                combine_first = sample_rate == 48000 and getattr(session.luna, 'owner_trial', None) == 'B3'
                                if 'local_voice_acting' not in metrics and self.host_reply:
                                    from ravora.host_pipeline import owner_style

                                    opening = owner_style(self, self.host_reply.acting, contour=True)
                                    if opening:
                                        metrics['local_voice_opening'] = opening
                            metrics['first_pcm_ms'] = self.elapsed()
                            if self.host_reply and self.delivery_job:
                                # 最初の送出時点で判定を固定。遅着時に演技や履歴を上書きしない。
                                choice = self.delivery_job.ready(text)
                                metrics['host_delivery_fallback'] = self.host_reply.decision
                                metrics['host_delivery_parallel'] = choice
                                if choice:
                                    self.host_reply.decision = choice
                                    metrics['host_delivery_selected'] = choice
                        if opening:
                            from ravora.host_acoustics import shape_opening

                            pcm = shape_opening(pcm, len(audio) // 2, sample_rate, opening)
                        if part is not None and language == 'ja-JP' and sample_rate == 48000:
                            # 採用と冒頭カットの確定後に、実際に送る音声の位置で区切る。
                            from ravora.desk_yomi import part_morae

                            await self.emit({'kind': 'desk_morae', 'offset': len(audio) // 2,
                                             'morae': part_morae(part) if part else []})
                        audio.extend(pcm)
                        for packet in _pcm_packets(pcm, self.packet_bytes, combine_first=combine_first):
                            if not session.current(token):
                                raise EdgeError('TURN_CANCELLED')
                            await session.send_pcm(token, packet)
                            if session.playout:
                                session.playout.sent += len(packet) // 2
                            metrics['pcm_packets'] += 1
                            origin = self.adopted.trace_number if self.adopted and self.adopted.voice else 0
                            voice_trace.mark(
                                'transmit',
                                len(packet) // 2,
                                sample_rate,
                                metrics['pcm_packets'],
                                branch=origin,
                            )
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
        """音声と本文の生成完了を記録する。再生済みへの更新は再生確認側で行う。"""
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
        warmed = getattr(self.adopted, 'head', None) or self.head
        if warmed:
            metrics['first_sentence_used'] = warmed.used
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
        voice_trace.mark('generation_end', session.expected_frames, sample_rate)
        session.evaluate('update', reply=spoken_reply, backend=metrics, outcome='generated')
        await self.emit({'kind': 'complete', 'metrics': metrics})

    async def run(self, handsfree):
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
            if not session.cancelled.is_set() and not isinstance(exc, asyncio.CancelledError):
                voice_trace.mark('failed', 2)
            if session.key == key and not session.cut_confirmation:
                session.evaluate('update', outcome='failed', error=code)
            if self.token and not session.cut_confirmation:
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
            if self.head:
                await self.head.close(session.store)
            if session.early is not None and not session.input_current(key):
                await session.early.close()
        if failure and session.key == key and not session.cancelled.is_set():
            if session.character:
                session.character.cancel(event=key)
            if handsfree and self.token and failure['code'] == 'LUNA_VOICE_INPUT_HELD':
                return failure, None
            if (
                handsfree
                and self.link_failure
                and self.link_failure.recoverable
                and self.token
                and failure['code'] == str(self.link_failure)
            ):
                return failure, self.link_failure
            await session.send(failure)
