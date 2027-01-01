"""Per-turn provider accounting, dispatch and bounded speech recovery."""

import threading
import wave

from ravora.adapters.errors import ProviderError
from ravora.spoken_language import RecordedReply, fixed_reply, split_reply_audio


class TurnProviders:
    """Shared by generation, reaction and synthesis workers for one turn only."""

    def __init__(self, controller, turn_id, metrics, current, publish):
        self.controller = controller
        self.s, self.store = controller.s, controller.store
        self.turn_id, self.metrics = turn_id, metrics
        self.current, self.publish = current, publish
        self.lock = threading.Lock()
        if self.s.mode == 'cloud':
            self.models = dict(
                gemini=self.s.gemini_model,
                jev=self.s.jev_model,
                tts=getattr(controller.speech, 'voice', self.s.voice),
            )
        else:
            self.models = dict(gemini='english-fixture', jev='fixture-reaction', tts='flite-slt')

    def count_request(self):
        with self.lock:
            self.metrics['provider_requests'] += 1

    def prepared(self, provider, operation, summary, *, voice=None):
        local = provider == 'tts' and getattr(voice, 'local', False)
        model = getattr(voice, 'voice', self.models[provider]) if provider == 'tts' else self.models[provider]
        key = self.store.prepare_call(
            self.turn_id, provider, operation, summary, model=model, mode='local' if local else self.s.mode
        )
        self.publish('call_prepared', call_id=key, provider=provider, operation=operation)
        return key

    def dispatch(self, key, provider, *, voice=None):
        if not self.current():
            self.store.call_state(key, 'cancelled_before_send')
            return False
        local = provider == 'tts' and getattr(voice, 'local', False)
        remote = self.s.mode == 'cloud' and not local
        if provider == 'gemini' and remote and self.s.monthly_reply_llm_usd:
            return True  # Reserve against the assembled request immediately before send.
        if provider == 'jev' and remote and self.store.scheduled_budget:
            self.store.dispatch_scheduled_reaction(key)
        else:
            self.store.call_state(key, 'dispatched' if remote or local else 'simulated', attempted=remote or local)
        if remote:
            self.count_request()
        self.publish('call_dispatched' if remote or local else 'call_simulated', call_id=key, provider=provider)
        return True

    def received(self, key, provider):
        self.store.call_state(key, 'response_received')
        self.publish('call_response_received', call_id=key, provider=provider)

    def accepted(self, key, provider):
        state = 'accepted' if self.current() else 'discarded_after_cancel'
        self.store.call_state(key, state)
        self.publish('call_' + state, call_id=key, provider=provider)

    def failed(self, key, provider, exc, *, voice=None):
        code = str(exc) if isinstance(exc, ProviderError) else 'PROVIDER_STAGE_FAILED'
        uncertain = any(value in code for value in ('CONNECTION_FAILED', 'DEADLINE', 'STREAM_INTERRUPTED'))
        state = 'outcome_unknown' if uncertain else 'failed'
        adapter = {'gemini': self.controller.text, 'jev': self.controller.reaction, 'tts': voice}[provider]
        self.store.call_usage(key, getattr(adapter, 'usage', {}))
        self.store.call_state(key, state, code=code)
        self.publish('call_failed', call_id=key, provider=provider, code=code, state=state)
        return code

    def inquiry(self, offer, purpose, generate, *, valid=None):
        if valid is None:
            valid = lambda: self.controller.grounding_current(offer)
        if not self.current() or not valid():
            return False
        job = self.prepared('gemini', 'generate', {'purpose': purpose})
        sent = False

        def book(size, limit):
            nonlocal sent
            if not self.current() or not valid():
                raise ProviderError('TURN_CANCELLED')
            if self.s.mode == 'cloud' and self.s.monthly_reply_llm_usd:
                self.store.dispatch_budgeted_reply(job, size, limit, 1, self.s.monthly_reply_llm_usd)
            else:
                self.store.call_state(
                    job, 'dispatched' if self.s.mode == 'cloud' else 'simulated', attempted=self.s.mode == 'cloud'
                )
            if self.s.mode == 'cloud':
                self.count_request()
            sent = True

        try:
            value, usage = generate(book)
            self.store.call_usage(job, usage)
            self.received(job, 'gemini')
            self.accepted(job, 'gemini')
            return value if self.current() and valid() else None
        except Exception as exc:
            # No generated text may be aired on an inconclusive review.
            code = str(exc) if isinstance(exc, ProviderError) else 'TOPIC_REVIEW_UNAVAILABLE'
            if sent:
                state = 'failed' if code.startswith('PROVIDER_HTTP_') else 'outcome_unknown'
            else:
                state = 'cancelled_before_send' if code == 'TURN_CANCELLED' else 'held'
            self.store.call_state(job, state, code=code)
            return False

    def recover_reply(self, reason, speech, voice, text, index, path, *, twitch_viewer):
        # Never replay an audible prefix or re-submit a request of unknown outcome.
        backup_failed = voice is not speech and self.metrics.get('tts_failover', {}).get('outcome') == 'failed'
        if (
            not twitch_viewer
            or not getattr(speech, 'local', False)
            or index == 0
            and self.metrics.get('first_pcm_ms') is not None
            or not (
                backup_failed
                or reason.startswith('LOCAL_TTS_HTTP_')
                or reason in ('LOCAL_TTS_CONNECTION_FAILED', 'INVALID_TTS_RESULT')
            )
        ):
            raise ProviderError(reason)

        def check():
            if (
                not self.current()
                or self.controller.reply_playable is not None
                and not self.controller.reply_playable()
            ):
                raise ProviderError('TURN_CANCELLED')

        def render(part, target, adapter=voice, operation='synthesize'):
            check()
            job = self.prepared(
                'tts',
                operation,
                dict(
                    characters=len(part),
                    chunk=index,
                    purpose='reply_notice' if operation == 'read_recording' else 'reply_split',
                ),
                voice=adapter,
            )
            if not self.dispatch(job, 'tts', voice=adapter):
                raise ProviderError('TURN_CANCELLED')
            try:
                stamp = adapter.create(part, target)
            except Exception as error:
                self.failed(job, 'tts', error, voice=adapter)
                raise
            self.received(job, 'tts')
            self.accepted(job, 'tts')
            check()
            return stamp

        check()
        language = self.metrics.get('tts_route', {}).get('language', self.s.language[:2])
        recovery = dict(chunk=index, reason=reason, outcome='unavailable')
        self.metrics.setdefault('reply_voice_recovery', []).append(recovery)
        if not backup_failed and reason == 'LOCAL_TTS_HTTP_500' and language == 'ja' and len(text) >= 36:
            try:
                stamp = split_reply_audio(text, path, render)
            except (ProviderError, OSError, EOFError, wave.Error) as error:
                if str(error) == 'TURN_CANCELLED':
                    raise
                recovery['split_error'] = str(error) if isinstance(error, ProviderError) else type(error).__name__
            else:
                check()
                recovery['outcome'] = 'split'
                return text, stamp, False
        # The previous release already has a recorded clarification. It remains
        # usable if the voice was unavailable during the new clip's warm-up.
        for kind in ('voice_error', 'clarify'):
            notice, recording = fixed_reply(kind, language, speech)
            if isinstance(recording, RecordedReply):
                stamp = render(notice, path, recording, 'read_recording')
                recovery.update(outcome='recorded_notice', notice=kind)
                return notice, stamp, True
        raise ProviderError(reason)
