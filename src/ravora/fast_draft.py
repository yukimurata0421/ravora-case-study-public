"""高速会話用の非公開の一案。確定経路で同一入力・文脈・出力を確認してから利用する。"""
import asyncio
from contextlib import aclosing
import time
import uuid

from ravora.conversation_grounding import current_evidence, dialogue_evidence
from ravora.developer_identity import viewer_key
from ravora.host_pipeline import PrivateSpeech
from ravora.persona import DEVELOPER_SPEAKER, japanese_question_direction, storage_direction
from ravora.ray_character import CharacterError, PUBLIC_PROTOCOL
from ravora.semantic_memory import load_speech_background
from ravora.settings import streaming_voice


class FastDraft:
    """音声は外部送信・再生せず最大30秒までメモリに保持。費用は破棄時も計上。"""
    def __init__(self, session, key, lead, previous=None):
        self.session = session
        self.key = key
        self.lead = lead
        self.store = session.store
        self.settings = session.s
        self.turn = uuid.uuid4().hex
        self.voice = None
        self.packets = asyncio.Queue()
        self.options = None
        self.luna_identity = None
        self.requests = 0
        self.started = None
        self.valid = False
        self.discarded = False
        self.audio_allowed = asyncio.Event()
        self.confirmed = asyncio.Event()
        self.output_checked = asyncio.Event()
        self.previous = previous
        self.tts_route = {}

    @property
    def total_requests(self):
        return self.requests + (self.previous.total_requests if self.previous else 0)

    def renew(self):
        """古い案を失効させ、状態を共有しない次の案へ移る。"""
        self.discard()
        return FastDraft(self.session, self.key, self.lead, previous=self)

    def current(self):
        return not self.discarded and self.session.input_current(self.key) and not self.lead.closed

    def may_dispatch(self):
        token = self.session.token
        return self.current() and (token is None or self.session.source_current(token['turn_id']))

    def matches(self, text, reply, options):
        if self.discarded or self.options is None:
            return False
        if self.luna_identity is None:
            return self.options == options
        # 視線などで変わる従来のプロンプトはLunaに送らない。履歴と根拠は別に照合する。
        from ravora.llm.openai.voice import draft_identity
        return (self.options == {**options,'prompt':self.options['prompt']}
                and self.luna_identity == draft_identity(text,reply,self.session.luna_continuation(text)))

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
        self.lead.metrics['local_overlap'] = source
        self.audio_allowed.set()

    def authorize(self):
        self.confirmed.set()
        self.audio_allowed.set()

    def discard(self):
        # 送信済みの要求は受信結果と費用を記録する。破棄後に新規の合成を始めない。
        abort_preview = (self.settings.voice_adaptive_preview and not self.confirmed.is_set()
                         and self.voice and not self.voice.done())
        self.discarded = True
        self.confirmed.set()
        self.output_checked.set()
        self.audio_allowed.set()
        if abort_preview:
            self.voice.cancel()
        self.packets = asyncio.Queue()

    def history(self):
        viewer = viewer_key('developer', self.settings.developer_id)
        limit = max(4, self.settings.memory_turns)
        return self.store.history(self.settings.mode+':'+viewer, limit,
                                  developer_session=self.session.inbox.session)

    def plan(self, text, estimate, history, *, classify=True, observation=None):
        s = self.session
        if getattr(self.store, 'needs_reference', lambda _: False)(text):
            return
        viewer = viewer_key('developer', s.s.developer_id)
        character = s.character.draft_copy()
        epoch = character.begin(self.key, text, viewer=viewer)
        if s.early.value:
            character.react(epoch, s.early.value['reaction'])
        route = character.route(epoch, text, history[-8:])
        if route.dialogue_policy == 'SHIFT_TO_HOOK':
            return
        # 先読みで得た記憶本文やプロフィールは送らない。回想・個別の根拠は本経路のみ。
        if route.allow_retrieval({}, text) and (
                self.lead.candidates(text) or (route.explicit_recall(text)
                and (s.s.memory_enabled or route.explicit_recall(text[-100:])))):
            return
        scoped = history[-2*s.s.memory_turns:] if s.s.memory_turns else []
        history, _ = load_speech_background(s.s, text, False, None, lambda: scoped, lambda: [])
        if dialogue_evidence(text, history):
            return
        ground = current_evidence(text, history)
        if not ground or ground.mode != 'current_turn':
            return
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
        return ground

    async def prepare(self, text, estimate, *, classify=True, observation=None):
        s = self.session
        try:
            history = await asyncio.to_thread(self.history)
        except Exception:
            self.lead.metrics['draft_skipped'] = 'history_unavailable'
            return
        if not self.current():
            return
        ground = self.plan(text, estimate, history, classify=classify, observation=observation)
        if not ground:
            return
        # 台帳の外部キー用。途中の発言、実際の所有者、応答、記憶は一切書き込まない。
        self.store.start(self.turn, 'voice-draft', '', usage_session=s.inbox.session)
        self.started = time.monotonic()
        usage = {}
        call = None
        luna = getattr(s,'luna',None)
        try:
            if luna:
                call = luna.prepare(self.store,self.turn,'voice_draft')
                from ravora.llm.openai.voice import draft_identity
                self.luna_identity = draft_identity(text,self.speech.reply,s.luna_continuation(text))
            else:
                call = self.store.prepare_call(self.turn, 'gemini', 'stream_generate',
                    {'profile':'voice_draft'}, model=s.s.gemini_model, mode=s.s.mode)
            def before_send(size, output, attempts):
                if not self.may_dispatch():
                    raise asyncio.CancelledError
                if luna:
                    luna.dispatch(self.store,call,size,output,attempts,s.s.monthly_reply_llm_usd,self.may_dispatch)
                else:
                    self.store.dispatch_budgeted_reply(call, size, output, attempts, s.s.monthly_reply_llm_usd)
                self.requests += 1
                if self.lead.delivery:
                    self.lead.delivery.offer(text)
            extra = {}
            if luna:
                extra.update(continuation=s.luna_continuation(text),luna_sent=s.luna_sent)
            elif s.s.voice_hedge_ms != 1300:
                extra['voice_hedge_ms'] = s.s.voice_hedge_ms
            if not classify:
                extra['classify_host'] = False
            async with aclosing(s.clients.generate(text, **self.options, developer_speaker=True,
                    host_reply=True, focus_host_tail=True, language='ja-JP', model=luna.model if luna else s.s.gemini_model, usage=usage,
                    before_send=before_send, **extra)) as stream:
                async for delta in stream:
                    line = self.speech.feed(delta)
                    if line and not self.voice and self.current() and ground.check(line, 'ja', text) == line:
                        self.voice = asyncio.create_task(self._synthesize(line))
                        self.voice.add_done_callback(lambda _: self.packets.put_nowait(None))
            self.speech.finish()
            if luna:
                luna.accept(self.store,call,usage)
            else:
                self.store.call_state(call, 'accepted')
            self.valid = True
            self.output_checked.set()
            if not self.discarded:
                self.lead.metrics['draft_ready_ms'] = round(1000*(time.monotonic()-self.started), 2)
            return self if self.voice else None
        except CharacterError:
            if not self.discarded:
                self.lead.metrics['draft_skipped'] = 'invalid_output'
            self.discard()
            self.store.call_state(call, 'failed', code='INVALID_DRAFT_OUTPUT')
            return None
        except BaseException:
            if luna and call:
                luna.failed(self.store,call)
            elif call:
                self.store.call_state(call, 'outcome_unknown' if self.requests else 'cancelled_before_send')
            raise
        finally:
            if call and self.requests and not luna:
                self.store.call_usage(call, usage)
            self.store.finish(self.turn, '', 'held', {'profile':'voice_draft','validated':self.valid})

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
        def begin(model, *, characters=None):
            nonlocal reservation, call
            if characters is not None:
                reservation = self.store.reserve(characters, cfg.monthly_tts_chars)
            call = self.store.prepare_call(self.turn, 'tts',
                'synthesize_parts' if characters is None else 'streaming_synthesize',
                {'profile':'voice_draft','characters':len(line)},
                model=model, mode='local' if characters is None else cfg.mode)
            self.store.call_state(call, 'dispatched', attempted=True)
            if characters is not None:
                self.requests += 1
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
            nonlocal call
            if exc is not None:
                from ravora.fast_voice import error_code
                code = error_code(exc)
                self.store.call_state(call, 'failed', code=code)
                call = None
                self.tts_route = dict(tts_route='google_after_local', tts_fallback=code)
                if not self.may_dispatch():
                    raise asyncio.CancelledError
            begin(streaming_voice(cfg.voice_tts_voice,'ja-JP'), characters=len(line))
            return self.session.clients.synthesize_stream(source, language='ja-JP')
        async def texts():
            yield line
        size = 0
        try:
            if local:
                begin(local.voice)
                self.tts_route = dict(tts_route=getattr(local, 'route', 'kanon'))
                if self.speech.reply.kanon:
                    local = local.with_acting(lambda: self.speech.reply.acting)
                    self.tts_route['voice_acting'] = self.speech.reply.acting
                stream = local.stream(texts(), cloud)
            else:
                stream = cloud_stream(texts())
            async with aclosing(stream) as packets:
                async for pcm in packets:
                    size += len(pcm)
                    if not pcm or len(pcm)%2 or size > 30 * 2 * sample_rate:
                        raise ValueError('INVALID_DRAFT_PCM')
                    if self.current():
                        self.packets.put_nowait(pcm)
            self.store.call_state(call, 'accepted')
            if reservation:
                self.store.usage_complete(reservation)
        except BaseException:
            if call:
                self.store.call_state(call, 'outcome_unknown')
            raise

    async def replay(self):
        yield self.speech.decoder.raw

    async def audio(self, validated):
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
        if self.previous:
            await self.previous.close()
        if self.voice:
            self.voice.cancel()
            await asyncio.gather(self.voice, return_exceptions=True)
        self.options = None
        self.packets = asyncio.Queue()
