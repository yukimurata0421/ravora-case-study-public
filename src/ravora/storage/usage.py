"""TTSとモデルの予約・確定・費用上限。未知の結果は消費済みのまま保つ。"""

import datetime as dt
import json
import re
import time
import uuid

from ravora import gemini_budget
from ravora.adapters.errors import ProviderError

JA_PREWRITE_MICROUSD = 200_000
JA_FOLLOWUP_MICROUSD = 68_400
# Pre-slot Japanese news bank, per slot. A finished call is settled to its measured cost
# (settle_reply), so these are actual spend plus the reservation of any call in flight.
JA_NEWS_PREP_MICROUSD = gemini_budget.NEWS_SLOT
# Short stories stop here so the deep dives, written after them, always keep the rest.
JA_NEWS_PREP_SHORT_MICROUSD = 150_000
JA_NEWS_PREP_SHORT_PURPOSES = ('ja_news_write', 'ja_news_review')
JA_FOLLOWUP_PURPOSES = ('ja_followup_question', 'ja_followup_write', 'ja_followup_review')


def check_news_reservation(db, slot, purpose, reservation):
    """同じ枠の短報・深掘り費は生成元の切り替えでも引き継ぐ。"""
    if not db.in_transaction or type(reservation) is not int or reservation <= 0:
        raise ProviderError('INVALID_REPLY_BUDGET_RESERVATION')
    total, short, invalid = db.execute(
        """WITH prep AS (
        SELECT json_extract(summary,'$.reply_reserved_microusd') AS amount,
               json_extract(summary,'$.purpose') AS kind
        FROM provider_calls WHERE attempted=1 AND json_extract(summary,'$.ja_news_prep_slot')=?)
        SELECT COALESCE(SUM(amount),0), COALESCE(SUM(amount) FILTER (WHERE kind IN (?,?)),0),
               COUNT(*) FILTER (WHERE typeof(amount)!='integer' OR amount<=0) FROM prep""",
        (slot, *JA_NEWS_PREP_SHORT_PURPOSES),
    ).fetchone()
    if invalid or total + reservation > JA_NEWS_PREP_MICROUSD:
        raise ProviderError('JA_NEWS_PREP_SLOT_LIMIT')
    if purpose in JA_NEWS_PREP_SHORT_PURPOSES and short + reservation > JA_NEWS_PREP_SHORT_MICROUSD:
        raise ProviderError('JA_NEWS_PREP_SHORT_LIMIT')


def reply_reservation(input_bytes, output_tokens, attempts=1):
    return attempts * ((3 * (input_bytes + 256) + 9) // 10 + (5 * output_tokens + 1) // 2)


def reply_cost(usage):
    """Measured Flash-Lite cost in microdollars, same prices as the reservation; None if unmeasured."""
    tokens = [usage.get(name) for name in ('input_tokens', 'output_tokens')]
    thought = usage.get('thought_tokens') or 0
    if any(type(t) is not int or t < 0 for t in tokens) or type(thought) is not int or thought < 0:
        return None
    return (3 * tokens[0] + 9) // 10 + (5 * (tokens[1] + thought) + 1) // 2


class UsageLedger:
    """会話ストアの同じ接続で予約、送信、実績と不明結果を記録する。"""

    def reserve(self, characters, limit):
        month = dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).strftime('%Y-%m')
        key = uuid.uuid4().hex
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            used = db.execute(
                'SELECT COALESCE(SUM(characters),0) FROM speech_usage WHERE month=?', (month,)
            ).fetchone()[0]
            if used + characters > limit:
                raise ProviderError('LOCAL_MONTHLY_TTS_LIMIT')
            db.execute(
                'INSERT INTO speech_usage VALUES(?,?,?,?)', (key, month, characters, 'reserved_or_unknown')
            )
        return key

    def usage_complete(self, key):
        with self.connect() as db:
            db.execute("UPDATE speech_usage SET status='completed' WHERE id=?", (key,))

    @staticmethod
    def claim_input_reaction(db, input_id, stage, call_id, now):
        if stage not in ('partial', 'final'):
            raise ValueError('INVALID_REACTION_STAGE')
        row = db.execute('SELECT reaction_limit FROM developer_inputs WHERE id=?', (input_id,)).fetchone()
        if not row:
            return False
        if (
            row[0] == 1
            and db.execute('SELECT 1 FROM input_reaction_claims WHERE input_id=?', (input_id,)).fetchone()
        ):
            return False
        if not db.execute(
            'INSERT OR IGNORE INTO reaction_stage_claims VALUES(?,?,?,?)', (input_id, stage, call_id, now)
        ).rowcount:
            return False
        db.execute(
            'INSERT OR IGNORE INTO input_reaction_claims(input_id,stage,call_id,claimed_at) VALUES(?,?,?,?)',
            (input_id, stage, call_id, now),
        )
        return True

    def prepare_call(
        self, turn_id, provider, operation, summary, *, model=None, mode='unknown', reaction_input_id=None
    ):
        key = uuid.uuid4().hex
        now = time.time()
        with self.connect() as db:
            if reaction_input_id is not None:
                if provider != 'jev':
                    raise ValueError('REACTION_CLAIM_REQUIRES_JEV')
                db.execute('BEGIN IMMEDIATE')
                if not db.execute(
                    """SELECT 1 FROM developer_inputs d JOIN conversation_turns t
                    ON t.source_event_id=d.source_event_id WHERE d.id=? AND t.turn_id=?
                    AND d.input_state='accepted' AND t.status='running' """,
                    (reaction_input_id, turn_id),
                ).fetchone():
                    return None
                if not self.claim_input_reaction(db, reaction_input_id, 'final', key, now):
                    return None
            window = (
                getattr(self, 'program_window', None) if provider == 'openai' and mode == 'cloud' else None
            )
            before = window.ledger_start(db) if window is not None else None
            db.execute(
                'INSERT INTO provider_calls VALUES(?,?,?,?,?,?,?,?,?,?)',
                (key, turn_id, provider, operation, 'prepared', 0, now, now, json.dumps(summary), None),
            )
            db.execute(
                """INSERT INTO api_usage(id,turn_id,provider,model,mode,characters,status,created_at)
                VALUES(?,?,?,?,?,?,'prepared',?)""",
                (key, turn_id, provider, model, mode, summary.get('characters'), now),
            )
            if provider == 'openai' and mode == 'cloud':
                ledger = getattr(getattr(self, 'spend_guard', None), 'draft', None)
                if ledger is not None:
                    ledger.note(db, turn_id, key)
            if window is not None:
                receipt = window.ledger_write(db, before)
        if window is not None:
            window.committed(receipt)
        return key

    def call_state(self, key, state, *, attempted=False, code=None):
        with self.connect() as db:
            self._call_state(db, key, state, attempted=attempted, code=code)
            if self.scheduled_budget and state == 'accepted':
                gemini_budget.settle(db, key)

    @staticmethod
    def _call_state(db, key, state, *, attempted=False, code=None):
        now = time.time()
        db.execute(
            'UPDATE provider_calls SET state=?,attempted=MAX(attempted,?),updated=?,code=? WHERE id=?',
            (state, int(attempted), now, code, key),
        )
        db.execute(
            """UPDATE api_usage SET status=?,attempted=MAX(attempted,?),
            latency_ms=CASE WHEN ? IN ('accepted','failed','outcome_unknown','discarded_after_cancel')
                THEN MAX(0,(?-created_at)*1000) ELSE latency_ms END WHERE id=?""",
            (state, int(attempted), state, now, key),
        )

    def dispatch_scheduled_reaction(self, key):
        from ravora.scheduled_budget import reserve_auxiliary

        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            reserve_auxiliary(db, key, time.time())
            self._call_state(db, key, 'dispatched', attempted=True)

    def dispatch_budgeted_reply(self, key, input_bytes, output_tokens, attempts, monthly_usd):
        """Reserve estimated Flash-Lite cost in integer microdollars, including concurrent hedges."""
        # Text-only. Allow one input token per UTF-8 byte plus protocol overhead.
        # Standard price per million tokens: $0.30 input and $2.50 output (including thinking).
        reservation = reply_reservation(input_bytes, output_tokens, attempts)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            call = db.execute(
                """SELECT json_extract(p.summary,'$.ja_prewrite_slot'), json_extract(p.summary,'$.ja_prewrite_request'),json_extract(p.summary,'$.purpose') FROM provider_calls p JOIN api_usage a ON a.id=p.id WHERE p.id=?
                AND p.provider='gemini' AND p.operation IN ('generate','stream_generate') AND p.state='prepared'
                AND p.attempted=0 AND a.model='gemini-3.5-flash-lite' AND a.mode='cloud'""",
                (key,),
            ).fetchone()
            if not call:
                raise ProviderError('INVALID_REPLY_BUDGET_RESERVATION')
            (prep,) = db.execute(
                "SELECT json_extract(summary,'$.ja_news_prep_slot') FROM provider_calls WHERE id=?", (key,)
            ).fetchone()
            if prep is not None:
                check_news_reservation(db, prep, call[2], reservation)
            if call[0] is not None:
                if (
                    call[1]
                    and db.execute(
                        """SELECT 1 FROM provider_calls WHERE attempted=1 AND
                        json_extract(summary,'$.ja_prewrite_slot')=? AND json_extract(summary,'$.ja_prewrite_request')=? LIMIT 1""",
                        (call[0], call[1]),
                    ).fetchone()
                ):
                    raise ProviderError('JA_PREWRITE_REQUEST_ALREADY_DISPATCHED')
                # Keep the existing slate and the three-question pilot separately bounded on the same ledger.
                followup = call[2] in JA_FOLLOWUP_PURPOSES
                (spent,) = db.execute(
                    """SELECT COALESCE(SUM(json_extract(summary,'$.reply_reserved_microusd')),0)
                    FROM provider_calls WHERE attempted=1 AND json_extract(summary,'$.ja_prewrite_slot')=?
                    AND (COALESCE(json_extract(summary,'$.purpose'),'') IN (?,?,?))=?""",
                    (call[0], *JA_FOLLOWUP_PURPOSES, followup),
                ).fetchone()
                if (
                    call[2] == 'ja_followup_question'
                    and db.execute(
                        """SELECT COUNT(*) FROM provider_calls WHERE attempted=1 AND json_extract(summary,'$.ja_prewrite_slot')=?
                           AND json_extract(summary,'$.purpose')='ja_followup_question'""",
                        (call[0],),
                    ).fetchone()[0]
                    >= 3
                ):
                    raise ProviderError('JA_FOLLOWUP_QUESTION_LIMIT')
                ceiling = JA_FOLLOWUP_MICROUSD if followup else JA_PREWRITE_MICROUSD
                if call[2] in ('ja_manuscript_write', 'ja_manuscript_review'):
                    ceiling -= 12_000
                if spent + reservation > ceiling:
                    raise ProviderError('JA_PREWRITE_SLOT_LIMIT')
            if self.scheduled_budget:
                viewer = gemini_budget.is_viewer(db, key)
                now = time.time()
                month = gemini_budget.check(db, now, reservation, viewer=viewer, monthly_usd=monthly_usd)
                db.execute(
                    """UPDATE provider_calls SET summary=json_set(summary,'$.gemini_sent_at',?,
                            '$.gemini_viewer',?,'$.gemini_attempts',?) WHERE id=?""",
                    (now, int(viewer), attempts, key),
                )
            else:
                month = dt.datetime.now(gemini_budget.JST).strftime('%Y-%m')
                used = db.execute(
                    f"""SELECT COALESCE(SUM({gemini_budget.REPLY_COST}),0)
                    FROM provider_calls p JOIN api_usage a USING(id) WHERE {gemini_budget.REPLY_WHERE}
                    AND COALESCE(json_extract(p.summary,'$.reply_budget_month'),
                        strftime('%Y-%m',a.created_at,'unixepoch','+9 hours'))=?""",
                    (month,),
                ).fetchone()[0]
                if used + reservation > monthly_usd * 1_000_000:
                    raise ProviderError('LOCAL_MONTHLY_REPLY_LLM_LIMIT')
            db.execute(
                """UPDATE provider_calls SET summary=json_set(summary,'$.reply_budget_month',?,
                '$.reply_reserved_microusd',?) WHERE id=?""",
                (month, reservation, key),
            )
            self._call_state(db, key, 'dispatched', attempted=True)

    def settle_reply(self, key, usage):
        """Settle an off-air news-bank request. Scheduled runs settle with call_state."""
        if self.scheduled_budget:  # Scheduled calls settle only on acceptance.
            return
        cost = reply_cost(usage)
        if cost is None:
            return
        with self.connect() as db:
            db.execute(
                """UPDATE provider_calls SET summary=json_set(summary,'$.reply_reserved_microusd',?,
                '$.reply_reservation_before_settle',json_extract(summary,'$.reply_reserved_microusd'))
                WHERE id=? AND attempted=1 AND json_extract(summary,'$.ja_news_prep_slot') IS NOT NULL
                AND json_extract(summary,'$.reply_reservation_before_settle') IS NULL""",
                (cost, key),
            )

    def call_usage(self, key, usage):
        values = []
        for name in (
            'input_tokens',
            'output_tokens',
            'total_tokens',
            'thought_tokens',
            'cached_input_tokens',
        ):
            value = usage.get(name)
            values.append(value if type(value) is int and value >= 0 else None)
        model = usage.get('response_model')
        if not isinstance(model, str) or not re.fullmatch(r'[a-zA-Z0-9._/-]{1,160}', model):
            model = None
        with self.connect() as db:
            db.execute(
                """UPDATE api_usage SET input_tokens=COALESCE(?,input_tokens),output_tokens=COALESCE(?,output_tokens),
                total_tokens=COALESCE(?,total_tokens),thought_tokens=COALESCE(?,thought_tokens),
                cached_input_tokens=COALESCE(?,cached_input_tokens),response_model=COALESCE(?,response_model) WHERE id=?""",
                (*values, model, key),
            )

            attempts, winner, delay = (usage.get(k) for k in ('rpc_attempts', 'rpc_winner', 'hedge_ms'))
            if (
                type(attempts) is int
                and 1 <= attempts <= 3
                and type(delay) is int
                and 600 <= delay <= 1300
                and (winner is None or type(winner) is int and 0 <= winner < attempts)
            ):
                # トークン数は採用した応答分。取消した並行要求の請求は不明のまま分ける。
                db.execute(
                    """UPDATE provider_calls SET summary=json_set(summary,
                    '$.voice_rpc_attempts',?, '$.voice_rpc_winner',?, '$.voice_hedge_ms',?)
                    WHERE id=? AND provider='gemini' AND attempted=1""",
                    (attempts, winner, delay, key),
                )

    def reply_cache_savings(self, session=None):
        """Input-only estimate for measured Flash-Lite replies in one developer connection."""
        with self.connect() as db:
            if session is None:
                latest = db.execute(
                    "SELECT session FROM developer_inputs WHERE mode='cloud' ORDER BY created_at DESC LIMIT 1"
                ).fetchone()
                session = latest[0] if latest else None
            calls, measured, inputs, hits = db.execute(
                """
                WITH replies AS (
                    SELECT a.input_tokens, a.cached_input_tokens,
                           a.input_tokens>0 AND a.cached_input_tokens BETWEEN 0 AND a.input_tokens AS measured
                    FROM developer_inputs d JOIN conversation_turns t ON t.source_event_id=d.source_event_id
                    JOIN api_usage a ON a.turn_id=t.turn_id JOIN provider_calls p ON p.id=a.id
                    WHERE d.session=? AND d.mode='cloud' AND a.mode='cloud' AND a.attempted=1
                      AND a.provider='gemini' AND a.model='gemini-3.5-flash-lite'
                      AND p.operation IN ('generate','stream_generate')
                )
                SELECT COUNT(*), COUNT(*) FILTER (WHERE measured),
                       SUM(input_tokens) FILTER (WHERE measured), SUM(cached_input_tokens) FILTER (WHERE measured)
                FROM replies""",
                (session,),
            ).fetchone()
        # Gemini Developer API Standard text input, USD per million tokens, 2026-11-21.
        # Use integer nanodollars until presentation. One usage row covers the selected stream.
        return {
            'session': session,
            'model': 'gemini-3.5-flash-lite',
            'calls': calls,
            'measured_calls': measured,
            'unknown_calls': calls - measured,
            'input_tokens': inputs,
            'cached_input_tokens': hits,
            'uncached_baseline_usd': inputs * 300 / 1e9 if measured else None,
            'estimated_input_usd': ((inputs - hits) * 300 + hits * 30) / 1e9 if measured else None,
            'estimated_savings_usd': hits * 270 / 1e9 if measured else None,
        }

    def prepare_memory_call(self, job):
        key = self.prepare_call(
            job['turn_id'],
            'gemini',
            'extract_memory',
            {'comment_characters': len(job['text']), 'policy': job['policy']},
            model=job['model'],
            mode=job['scope'],
        )
        with self.connect() as db:
            row = db.execute(
                """UPDATE memory_jobs SET api_call_id=?,request_state='prepared'
                WHERE turn_id=? AND status='running' AND claim_token=? AND lease_until>? AND request_attempted=0""",
                (key, job['turn_id'], job['claim_token'], time.time()),
            )
        if not row.rowcount:
            self.call_state(key, 'cancelled_before_send')
            return None
        return key

    def dispatch_memory_call(self, job, key):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            now = time.time()
            confirmation = job.get('confirmation_context')
            if confirmation and self.confirmation_context(db, job, now) != confirmation:
                return False
            row = db.execute(
                """UPDATE memory_jobs SET request_state='dispatched',request_attempted=1
                WHERE turn_id=? AND api_call_id=? AND status='running' AND claim_token=? AND lease_until>?
                  AND request_attempted=0 AND EXISTS(SELECT 1 FROM source_events s JOIN conversation_turns t
                    ON t.source_event_id=s.id WHERE s.id=memory_jobs.source_event_id AND t.turn_id=memory_jobs.turn_id
                    AND s.text=? AND s.is_deleted=0 AND s.raw_purged_at IS NULL AND s.expires_at>?
                    AND t.played=1 AND t.status='completed' AND t.viewer=memory_jobs.scope||':'||s.viewer_key)""",
                (job['turn_id'], key, job['claim_token'], now, job['text'], now),
            )
            if not row.rowcount:
                return False
            if self.scheduled_budget:
                from ravora.scheduled_budget import reserve_auxiliary

                reserve_auxiliary(db, key, now)
            db.execute(
                "UPDATE provider_calls SET state='dispatched',attempted=1,updated=? WHERE id=?", (now, key)
            )
            db.execute("UPDATE api_usage SET status='dispatched',attempted=1 WHERE id=?", (key,))
        return True

    def memory_call_state(self, job, key, state, *, code=None):
        self.call_state(key, state, code=code)
        with self.connect() as db:
            db.execute(
                'UPDATE memory_jobs SET request_state=? WHERE turn_id=? AND api_call_id=?',
                (state, job['turn_id'], key),
            )
