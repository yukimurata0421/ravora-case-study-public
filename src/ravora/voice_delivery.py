"""日本語音声の表出を、返答の生成と独立に判定する。入力ごとに破棄する。"""
import asyncio
import json
import uuid

from ravora.host_delivery import CHOICES
from ravora.host_reply import schema
from ravora.ray_character import _pairs


class ParallelDelivery:
    def __init__(self, session, key):
        self.session = session
        self.key = key
        self.jobs = {}
        self.requests = 0
        self.closed = False

    def current(self):
        s = self.session
        return (not self.closed and s.input_current(self.key)
                and (s.token is None or s.source_current(s.token['turn_id'])))

    def offer(self, text, *, final=False):
        # 同じ入力・同じ全文なら生成案が作り直されても判定だけは共有できる。
        # 語尾や数字を含む一文字でも変われば、前の判定を使わない。
        if (len(text) < 100 or text in self.jobs or not self.current()
                or len(self.jobs) >= (3 if final else 2)):
            return
        self.jobs[text] = asyncio.create_task(self._classify(text))

    async def _classify(self, text):
        s = self.session
        turn = uuid.uuid4().hex
        usage = {}
        registered = sent = answered = False
        call = None
        try:
            if not self.current():
                return
            s.store.start(turn, 'voice-classification', '', usage_session=s.inbox.session)
            registered = True
            call = s.store.prepare_call(turn, 'gemini', 'generate', {'profile':'voice_delivery'},
                                        model=s.s.gemini_model, mode=s.s.mode)

            def authorize(size, limit):
                nonlocal sent
                if not self.current():
                    raise asyncio.CancelledError
                s.store.dispatch_budgeted_reply(call, size, limit, 1, s.s.monthly_reply_llm_usd)
                self.requests += 1
                sent = True

            raw = await s.clients.classify_delivery(text, schema(focus_text=text)['properties']['delivery'],
                                                    model=s.s.gemini_model, usage=usage, before_send=authorize)
            answered = True
            result = json.loads(raw, object_pairs_hook=_pairs)
            if not isinstance(result, dict) or set(result) != {'delivery'} or result['delivery'] not in CHOICES:
                raise ValueError('UNDECIDED_DELIVERY')
            s.store.call_state(call, 'accepted')
            return result['delivery']
        except BaseException as exc:
            if call:
                state = 'failed' if answered else 'outcome_unknown' if sent else 'cancelled_before_send'
                s.store.call_state(call, state)
            if not isinstance(exc, Exception):
                raise
        finally:
            if sent:
                s.store.call_usage(call, usage)
            if registered:
                s.store.finish(turn, '', 'held', {'profile':'voice_delivery'})

    def ready(self, text):
        job = self.jobs.get(text)
        if not self.current() or not job or not job.done() or job.cancelled() or job.exception():
            return None
        return job.result()

    async def close(self):
        self.closed = True
        for job in self.jobs.values():
            if not job.done():
                job.cancel()
        await asyncio.gather(*self.jobs.values(), return_exceptions=True)
        self.jobs.clear()
