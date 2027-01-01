"""連投の事後確認。抑止と人による最終判断は既存のまま扱う。"""
import asyncio
from datetime import datetime
import time
import uuid

from ravora import scheduled_budget, twitch_moderation as moderation
from ravora.gemini_budget import JST
from ravora.llm import public
from ravora.luna_request import request
from ravora.luna_transport import REVIEW_PROFILE, structured
from ravora.adapters.errors import ProviderError


def wire_for(evidence):
    """外部には件数、間隔と同一内容の繰返しだけを渡し、投稿本文は端末に残す。"""
    patterns = {}
    events = []
    for row in evidence['messages']:
        item = row['text'].casefold().strip()
        events.append(dict(offset=row['seconds_from_trigger'], pattern=patterns.setdefault(item, len(patterns)),
                           letters=len(item), single=moderation.is_letter(item)))
    prompt = ('Classify this burst using counts, timing and repetition only. Pattern numbers are '
              'equal for equal normalized excerpts. A rapid burst of individual letters is a flood. '
              'Do not infer harassment or intent. When counts and intervals are inconclusive choose '
              'uncertain and insufficient_context. Use conversation for ordinary chat. No actions.')
    material = dict(messages=events, observed=evidence['observed_messages'], letters=evidence['single_letters'],
                    seconds=evidence['seconds_observed'])
    # 本文を含めない審査から、本文が必要な嫌がらせの判定を除く。
    props = dict(moderation.SCHEMA['properties'])
    props['category'] = dict(type='string',enum=['flood','repetitive','conversation','insufficient_context'])
    schema = dict(moderation.SCHEMA, properties=props)
    wire = structured(REVIEW_PROFILE, prompt, material, schema)
    if len(wire) > moderation.MAX_REQUEST_BYTES:
        raise ValueError('LUNA_REVIEW_TOO_LARGE')
    return wire


def decision(result):
    if type(result) is dict and set(result) == {'verdict', 'category'}:
        verdict, category = result['verdict'], result['category']
        if ((verdict == 'spam' and category in ('flood', 'repetitive'))
                or (verdict == 'conversation' and category == 'conversation')
                or (verdict == 'uncertain' and category == 'insufficient_context')):
            return verdict, category
    raise ValueError('LUNA_REVIEW_INCONSISTENT')


class LunaReviewWorker(moderation.ReviewWorker):
    def __init__(self, service, *, clock=time.time):
        if not service.public_interactions or not service.store.luna_only:
            raise ValueError('LUNA_REVIEW_NOT_ENABLED')
        super().__init__(service.store, service.session, REVIEW_PROFILE.model, None, clock=clock)
        self.service = service

    def claim(self):
        return self._claim(reserve_on_dispatch=True)

    def available(self, db, key, evidence):
        now = self.clock()
        row = db.execute("""SELECT channel,viewer,opened,claimed_at,evidence_digest
             FROM twitch_moderation_incidents WHERE id=? AND session=? AND state='claimed' AND model=?""",
                         (key, self.session, self.model)).fetchone()
        return (row and not self.stop.is_set() and not self.service.closed.is_set()
                and row[2] <= now < row[2]+moderation.REVIEW_WINDOW
                and public.current_slot(db, self.session, self.service.slot)
                and public.opted_in(self.store, row[1], row[2])
                and moderation.bound_evidence(db, *row, now) == evidence)

    def run_one(self):
        job = self.claim()
        if not job:
            return
        key, evidence = job
        service = self.service
        turn = 'luna-review-' + uuid.uuid4().hex
        self.store.start(turn, 'moderation:review', '', usage_session=self.session)
        info = {}

        def reserve(db, actual, purpose, hold):
            if turn != actual or purpose != 'twitch_review' or not self.available(db, key, evidence):
                raise ProviderError('LUNA_SOURCE_UNAVAILABLE')
            month = datetime.fromtimestamp(self.clock(), JST).strftime('%Y-%m')
            if scheduled_budget.auxiliary_used(db, month) + hold > scheduled_budget.AUX_LIMIT:
                raise ProviderError('LOCAL_MONTHLY_AUX_LIMIT')
            updated = db.execute("""UPDATE twitch_moderation_incidents
                SET request_state='dispatched',budget_month=?,reserved_microusd=?
                WHERE id=? AND state='claimed' AND request_state='prepared'""", (month, hold, key))
            if updated.rowcount != 1:
                raise ProviderError('LUNA_SOURCE_UNAVAILABLE')

        async def classify():
            async with asyncio.timeout(5):
                return await request(self.store, service.sockets['review'], service.limits, turn, 'twitch_review',
                                     wire_for(evidence), check=reserve, info=info, settle=True)

        code = verdict = category = None
        state = 'failed'
        try:
            if self.stop.is_set() or service.closed.is_set():
                raise ProviderError('LUNA_SOURCE_UNAVAILABLE')
            future = asyncio.run_coroutine_threadsafe(classify(), service.loop)
            try:
                answer = future.result(timeout=6)
            except TimeoutError:
                future.cancel()
                raise
            verdict, category = decision(answer)
            state = 'accepted'
        except Exception as exc:
            code = type(exc).__name__
            with self.store.connect() as db:
                receipt = db.execute("SELECT state,attempted FROM provider_calls WHERE id=?",
                                     (info.get('id'),)).fetchone()
            if not receipt or not receipt[1]:
                state = 'cancelled_before_send'
            elif receipt[0] not in ('accepted','failed'):
                state = 'outcome_unknown'
        usage = info.get('usage', {})
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if state == 'accepted' and not self.available(db, key, evidence):
                state, code, verdict, category = 'failed', 'SOURCE_CHANGED', None, None
            db.execute("""UPDATE twitch_moderation_incidents SET state=?,request_state=?,verdict=?,category=?,
                code=?,input_tokens=?,output_tokens=?,total_tokens=?,finished=?
                WHERE id=? AND session=? AND state='claimed'""",
                ('reviewed' if state == 'accepted' else 'failed', state, verdict, category, code,
                 usage.get('input_tokens'), usage.get('output_tokens'), usage.get('total_tokens'),
                 self.clock(), key, self.session))
        self.store.finish(turn, '', 'prepared' if state == 'accepted' else 'held', {})
