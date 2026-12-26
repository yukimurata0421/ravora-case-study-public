from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from ravora import gemini_budget as budget
from ravora.conversation import MemoryStore, reply_cost, reply_reservation
from ravora.providers import ProviderError
from ravora.scheduled_budget import reserve_auxiliary, twitch_review_reservation

MODEL = 'gemini-3.5-flash-lite'
TOKENS = dict(input_tokens=1000, output_tokens=50, total_tokens=1060, thought_tokens=10, response_model=MODEL)


class GeminiBudgetTests(TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / 'account.db'
        self.reopen()
        self.store.start('auto', 'series-preparation:ja', 'test')
        self.now = datetime(2027, 1, 1, tzinfo=budget.JST).timestamp() - 100
        self.enterContext(patch('time.time', side_effect=lambda: self.now))
        self.hold = reply_reservation(1000, 400)

    def reopen(self):
        self.store = MemoryStore(self.path)
        self.store.scheduled_budget = True

    def prepare(self, turn='auto', **meta):
        return self.store.prepare_call(turn, 'gemini', 'generate', meta, mode='cloud', model=MODEL)

    def send(self, key, attempts=1):
        self.store.dispatch_budgeted_reply(key, 1000, 400, attempts, 32)

    def usage(self):
        with self.store.connect() as db:
            return budget.usage(db, self.now)

    def row(self, key):
        with self.store.connect() as db:
            sent, summary = db.execute('SELECT attempted,summary FROM provider_calls WHERE id=?', (key,)).fetchone()
            return sent, json.loads(summary)

    def test_atomic_shared_rolling_limits_midnight_restart_and_unknown(self):
        prep = self.prepare(ja_news_prep_slot=1, purpose='ja_news_write')
        live = self.prepare(purpose='desk_tier')
        def run(key):
            try:
                self.send(key)
                return key
            except ProviderError as exc:
                self.assertEqual(str(exc), 'LOCAL_GEMINI_10M_LIMIT')
        with patch.object(budget, 'BURST', self.hold):
            with ThreadPoolExecutor(2) as pool:
                winners = [k for k in pool.map(run, [prep, live]) if k]
            self.assertEqual(len(winners), 1)
            self.store.call_state(winners[0], 'outcome_unknown')
            self.assertEqual(self.row(live if winners[0] == prep else prep)[0], 0)
            self.now += 599
            self.reopen()
            self.assertEqual(self.usage()['monthly'], 0)
            with self.assertRaisesRegex(ProviderError, '10M_LIMIT'):
                self.send(self.prepare())
            self.now += 1
            self.send(self.prepare())
        self.assertEqual(self.usage()['day'], self.hold*2)
        self.now += 86400-600
        self.assertEqual(self.usage()['day'], self.hold)
        self.assertEqual(self.usage()['burst'], 0)

    def viewer(self):
        self.store.start('viewer', 'cloud:fixture', 'test', usage_session='session')
        with self.store.connect() as db:
            db.execute("""INSERT INTO studio_sessions(session,platform,mode,sample_rate,fps,prefetch,chat_source,
                timing_write_losses,started,identity_conflict,chat_tracked)
                VALUES('session','twitch','cloud',48000,30,0,'twitch',0,?,0,1)""", (self.now,))
            db.execute("""INSERT INTO source_events(id,platform,external_event_id,stream_id,viewer_id,viewer_key,
                text,received_at,expires_at) VALUES('evt','twitch','a','s','v','k','x',?,?)""",
                (self.now, self.now+60))
            db.execute("UPDATE conversation_turns SET source_event_id='evt' WHERE turn_id='viewer'")

    def test_viewer_protection_and_total(self):
        self.viewer()
        with patch.object(budget, 'AUTOMATIC', self.hold), patch.object(budget, 'DAY', self.hold*2):
            self.send(self.prepare(ja_news_prep_slot=1))
            for k in (self.prepare(gemini_viewer=1), self.prepare('viewer', ja_news_prep_slot=2)):
                with self.assertRaisesRegex(ProviderError, 'AUTO_24H_LIMIT'):
                    self.send(k)
            self.send(self.prepare('viewer'))
            self.assertEqual(self.usage()['automatic'], self.hold)
            with self.assertRaisesRegex(ProviderError, 'GEMINI_24H_LIMIT'):
                self.send(self.prepare('viewer'))

    def test_accepted_verified_single_calls_only(self):
        expected = 0
        for meta, counts, attempts, state, settle in [
            (dict(purpose='desk_tier'), TOKENS, 1, 'accepted', True),
            (dict(purpose='desk_tier_review'), TOKENS, 1, 'accepted', True),
            (dict(purpose='ja_news_write'), TOKENS, 1, 'accepted', True),
            (dict(ja_news_prep_slot=1), TOKENS, 1, 'accepted', True),
            (dict(purpose='ja_news_review'), TOKENS, 2, 'accepted', False),
            (dict(purpose='desk_tier'), TOKENS, 1, 'outcome_unknown', False),
            (dict(purpose='desk_tier'), TOKENS, 1, 'discarded_after_cancel', False),
            (dict(ja_news_prep_slot=1), dict(TOKENS, total_tokens=2000), 1, 'accepted', False),
            (dict(ja_news_prep_slot=1), dict(TOKENS, response_model='other'), 1, 'accepted', False),
            (dict(ja_news_prep_slot=1), {}, 1, 'accepted', False),
            ({}, TOKENS, 1, 'accepted', False),
        ]:
            k = self.prepare(**meta)
            self.send(k, attempts)
            self.store.call_usage(k, counts)
            self.store.settle_reply(k, counts)
            self.assertEqual(self.usage()['monthly'], expected+self.hold*attempts)
            self.store.call_state(k, state)
            self.store.call_state(k, state)
            summary = self.row(k)[1]
            amount = reply_cost(counts) if settle else self.hold*attempts
            self.assertEqual(summary['reply_reserved_microusd'], amount)
            self.assertEqual(summary.get('reply_reservation_before_settle'), self.hold if settle else None)
            expected += amount
            for window in ('monthly','day','burst','automatic'):
                self.assertEqual(self.usage()[window], expected)

    def test_old_month_preserved_and_only_verified_usage_in_new_windows(self):
        self.store.scheduled_budget = False
        # Align the ordinary (non-scheduled) dispatch's calendar with the fixture.
        keys = [self.prepare(purpose='desk_tier') for _ in range(2)]
        for key, state in zip(keys, ['accepted', 'outcome_unknown']):
            self.send(key)
            self.store.call_usage(key, TOKENS)
            self.store.call_state(key, state)
        original = [self.row(k) for k in keys]
        self.reopen()
        with self.store.connect() as db:
            period = original[0][1]['reply_budget_month']
            self.now = datetime.fromisoformat(period+'-01T00:00:00+09:00').timestamp()+60
            db.execute('UPDATE api_usage SET created_at=?', (self.now,))
        self.assertEqual(self.usage()['monthly'], 2*self.hold)
        self.assertEqual(self.usage()['day'], self.hold+reply_cost(TOKENS))
        self.assertEqual(original, [self.row(k) for k in keys])

    def test_month_cap_and_alert_include_prior_reservations(self):
        key = self.prepare()
        self.send(key)
        with self.store.connect() as db:
            for before, check in [(15_999_999, 'warn'), (20_000_000-self.hold, 'equal'), (20_000_001-self.hold, 'deny')]:
                db.execute("UPDATE provider_calls SET summary=json_set(summary,'$.reply_reserved_microusd',?,"
                           "'$.gemini_sent_at',?) WHERE id=?", (before, self.now-86400, key))
                if check == 'warn':
                    with self.assertLogs('ravora.gemini_budget', 'WARNING'):
                        budget.check(db, self.now, self.hold)
                elif check == 'equal':
                    budget.check(db, self.now, self.hold)
                else:
                    with self.assertRaisesRegex(ProviderError, 'MONTHLY_REPLY'):
                        budget.check(db, self.now, self.hold)

    def test_memory_and_moderation_share_burst_jev_does_not(self):
        self.send(self.prepare())
        key = self.store.prepare_call('auto','gemini','extract_memory',{}, mode='cloud',model=MODEL)
        with patch.object(budget, 'BURST', self.hold):
            with self.store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                with self.assertRaisesRegex(ProviderError, '10M_LIMIT'):
                    reserve_auxiliary(db, key, self.now)
                with self.assertRaisesRegex(ProviderError, '10M_LIMIT'):
                    twitch_review_reservation(db, MODEL, self.now)
            self.store.dispatch_scheduled_reaction(self.store.prepare_call('auto','jev','reaction',{},
                                                    model='jev-1.14.0', mode='cloud'))
        self.assertEqual(self.usage()['day'], self.hold)
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            reserve_auxiliary(db, key, self.now)
            self.store._call_state(db, key, 'dispatched', attempted=True)
        self.assertEqual(self.usage()['burst'], self.hold+budget.MEMORY_HOLD)
        self.store.call_usage(key, TOKENS)
        self.store.call_state(key,'accepted')
        self.assertEqual(self.usage()['monthly'], self.hold+reply_cost(TOKENS))

    def test_news_writer_and_live_rejection_before_http(self):
        from scripts.prepare_japanese_news import news_writer
        from ravora.providers import GeminiText
        from ravora.conversation_series import budgeted_inquiry
        from ravora.settings import ProviderSettings
        settings = ProviderSettings(gemini_model=MODEL, monthly_reply_llm_usd=32, gemini_key="test")
        http = Mock()
        model = GeminiText(settings, http)
        writer = news_writer(self.store,settings,model,1)(SimpleNamespace(topic_key='test'))
        with patch.object(budget,'BURST',0):
            with self.assertRaisesRegex(ProviderError, '10M_LIMIT'):
                writer('ja_news_write','test',{}, {}, 100, 0)
            with self.assertRaisesRegex(ProviderError, '10M_LIMIT'):
                budgeted_inquiry(self.store,settings,model,'auto','ja_news_review','test',{}, {},100,0)
        http.open.assert_not_called()
        self.assertEqual(self.usage()['monthly'], 0)
