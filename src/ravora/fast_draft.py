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
    def __init__(self, session, key, lead):
        self.session = session
        self.key = key
        self.lead = lead
        self.store = session.store
        self.settings = session.s
        self.turn = uuid.uuid4().hex
        self.voice = None
        self.packets = asyncio.Queue()
        self.options = None
        self.requests = 0
        self.started = None
        self.valid = False
        self.discarded = False
        self.audio_allowed = asyncio.Event()

    def current(self):
        return not self.discarded and self.session.input_current(self.key) and not self.lead.closed

    def may_dispatch(self):
        token = self.session.token
        return self.current() and (token is None or self.session.source_current(token['turn_id']))

    def discard(self):
        # 送信済みの要求は受信結果と費用を記録する。破棄後に新規の合成を始めない。
        self.discarded = True
        self.audio_allowed.set()
        self.packets = asyncio.Queue()

    def history(self):
        viewer = viewer_key('developer', self.settings.developer_id)
        limit = max(4, self.settings.memory_turns)
        return self.store.history(self.settings.mode+':'+viewer, limit,
                                  developer_session=self.session.inbox.session)

    def plan(self, text, estimate, history):
        s = self.session
        viewer = viewer_key('developer', s.s.developer_id)
        character = s.character.draft_copy()
        epoch = character.begin(self.key, text, viewer=viewer)
        if s.early.value:
            character.react(epoch, s.early.value['reaction'])
        route = character.route(epoch, text, history[-8:])
        if route.dialogue_policy == 'SHIFT_TO_HOOK':
            return
        # 先読みで得た記憶本文やプロフィールは送らない。回想・個別の根拠は本経路のみ。
        if route.allow_retrieval({}, text) and (self.lead.candidates(text) or route.explicit_recall(text)):
            return
        scoped = history[-2*s.s.memory_turns:] if s.s.memory_turns else []
        history, _ = load_speech_background(s.s, text, False, None, lambda: scoped, lambda: [])
        if dialogue_evidence(text, history):
            return
        ground = current_evidence(text, history)
        if not ground or ground.mode != 'current_turn':
            return
        plan = character.plan(text, epoch=epoch, host_speaking=True)
        self.speech = PrivateSpeech(estimate, s.s.max_reply_chars, source=text)
        prompt = (s.prompts['ja-JP'] + storage_direction(text, s.s.memory_ttl_days) + DEVELOPER_SPEAKER
                  + plan.instruction() + '\n' + PUBLIC_PROTOCOL + self.speech.reply.instruction()
                  + japanese_question_direction(s.recent_questions, text))
        self.options = dict(prompt=prompt, history=history, grounding=ground)
        return ground

    async def prepare(self, text, estimate):
        s = self.session
        try:
            history = await asyncio.to_thread(self.history)
        except Exception:
            self.lead.metrics['draft_skipped'] = 'history_unavailable'
            return
        if not self.current():
            return
        ground = self.plan(text, estimate, history)
        if not ground:
            return
        # 台帳の外部キー用。途中の発言、実際の所有者、応答、記憶は一切書き込まない。
        self.store.start(self.turn, 'voice-draft', '', usage_session=s.inbox.session)
        self.started = time.monotonic()
        usage = {}
        call = None
        try:
            call = self.store.prepare_call(self.turn, 'gemini', 'stream_generate',
                {'profile':'voice_draft'}, model=s.s.gemini_model, mode=s.s.mode)
            def before_send(size, output, attempts):
                if not self.may_dispatch():
                    raise asyncio.CancelledError
                self.store.dispatch_budgeted_reply(call, size, output, attempts, s.s.monthly_reply_llm_usd)
                self.requests += 1
            async with aclosing(s.clients.generate(text, **self.options, developer_speaker=True,
                    host_reply=True, focus_host_tail=True, language='ja-JP', model=s.s.gemini_model, usage=usage,
                    before_send=before_send)) as stream:
                async for delta in stream:
                    line = self.speech.feed(delta)
                    if line and not self.voice and self.current() and ground.check(line, 'ja', text) == line:
                        self.voice = asyncio.create_task(self._synthesize(line))
                        self.voice.add_done_callback(lambda _: self.packets.put_nowait(None))
            self.speech.finish()
            self.store.call_state(call, 'accepted')
            self.valid = True
            self.lead.metrics['draft_ready_ms'] = round(1000*(time.monotonic()-self.started), 2)
            return self if self.voice else None
        except CharacterError:
            self.discard()
            self.lead.metrics['draft_skipped'] = 'invalid_output'
            self.store.call_state(call, 'failed', code='INVALID_DRAFT_OUTPUT')
            return None
        except BaseException:
            if call:
                self.store.call_state(call, 'outcome_unknown' if self.requests else 'cancelled_before_send')
            raise
        finally:
            if call and self.requests:
                self.store.call_usage(call, usage)
            self.store.finish(self.turn, '', 'held', {'profile':'voice_draft','validated':self.valid})

    async def _synthesize(self, line):
        # 一致する最終入力と会話条件を受け取るまで音声サービスは使わない。
        await self.audio_allowed.wait()
        if not self.may_dispatch():
            return
        cfg = self.settings
        reservation = self.store.reserve(len(line), cfg.monthly_tts_chars)
        call = self.store.prepare_call(self.turn, 'tts', 'streaming_synthesize',
            {'profile':'voice_draft','characters':len(line)},
            model=streaming_voice(cfg.voice_tts_voice,'ja-JP'), mode=cfg.mode)
        async def texts():
            yield line
        size = 0
        try:
            self.store.call_state(call, 'dispatched', attempted=True)
            self.requests += 1
            async with aclosing(self.session.clients.synthesize_stream(texts(), language='ja-JP')) as packets:
                async for pcm in packets:
                    size += len(pcm)
                    if not pcm or len(pcm)%2 or size > 30*48000:
                        raise ValueError('INVALID_DRAFT_PCM')
                    if self.current():
                        self.packets.put_nowait(pcm)
            self.store.call_state(call, 'accepted')
            self.store.usage_complete(reservation)
        except BaseException:
            self.store.call_state(call, 'outcome_unknown')
            raise

    async def replay(self):
        yield self.speech.decoder.raw

    async def audio(self, validated):
        if not self.valid or not self.current() or validated != self.speech.final:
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
        if self.voice:
            self.voice.cancel()
            await asyncio.gather(self.voice, return_exceptions=True)
        self.options = None
        self.packets = asyncio.Queue()
