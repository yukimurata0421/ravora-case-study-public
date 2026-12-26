from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ravora.conversation import MemoryStore
from ravora.providers import ProviderError
from ravora.scheduled_budget import JEV_RESERVATION, MEMORY_RESERVATION, reserve_auxiliary
from ravora.studio_report import estimate


class ScheduledBudgetTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.store = MemoryStore(Path(folder)/'test.db')
        self.store.scheduled_budget = True
        self.store.start('turn','cloud:fixture','synthetic comment')

    def test_expression_pricing_does_not_reduce_existing_feature_reservations(self):
        from ravora.jev_models import LTS
        from ravora.budget_status import AUX_COST
        key = self.store.prepare_call('turn','jev','news_perspective',{},model=LTS,mode='cloud')
        with self.store.connect() as db:
            db.execute("""UPDATE provider_calls SET summary=json_set(summary,'$.aux_reserved_usd_micros',?)
                          WHERE id=?""",(JEV_RESERVATION,key))
            self.store._call_state(db,key,'dispatched',attempted=True)
        self.store.call_usage(key, dict(input_tokens=5396, response_model=LTS))
        self.store.call_state(key, 'accepted')
        with self.store.connect() as db:
            amount, = db.execute(f"""SELECT {AUX_COST} FROM provider_calls p JOIN api_usage a USING(id)
                                      WHERE p.id=?""",(key,)).fetchone()
            self.assertEqual(amount,JEV_RESERVATION)

    def reaction(self, model='jev-1.14.0'):
        return self.store.prepare_call('turn','jev','reaction',{},model=model,mode='cloud')

    def test_concurrent_dispatches_share_a_month_and_failed_calls_keep_reservations(self):
        keys = [self.reaction(),self.reaction()]
        def send(key):
            try:
                self.store.dispatch_scheduled_reaction(key)
                return True
            except ProviderError as exc:
                self.assertEqual(str(exc),'LOCAL_MONTHLY_AUX_LIMIT')
                return False
        with patch('ravora.scheduled_budget.AUX_LIMIT',JEV_RESERVATION):
            with ThreadPoolExecutor(2) as pool:
                self.assertEqual(sorted(pool.map(send,keys)),[False,True])
            with self.store.connect() as db:
                key=db.execute('SELECT id FROM provider_calls WHERE attempted=1').fetchone()[0]
            self.store.call_state(key,'outcome_unknown')
            self.assertFalse(send(self.reaction()))
            with self.assertRaisesRegex(ProviderError,'UNPRICED'):
                self.store.dispatch_scheduled_reaction(self.reaction('unknown-model'))

    def test_legacy_usage_counts_and_a_memory_reservation_shares_the_pool(self):
        import time
        old=self.reaction()
        self.store.call_state(old,'accepted',attempted=True)
        self.store.call_usage(old,{'input_tokens':1000})
        key=self.store.prepare_call('turn','gemini','extract_memory',{},model='gemini-3.5-flash-lite',mode='cloud')
        with patch('ravora.scheduled_budget.AUX_LIMIT',MEMORY_RESERVATION+41):
            with self.store.connect() as db, self.assertRaisesRegex(ProviderError,'AUX_LIMIT'):
                db.execute('BEGIN IMMEDIATE')
                reserve_auxiliary(db,key,time.time())
        self.assertAlmostEqual(estimate(dict(cost_estimate=None,model='jev-1.14.0',provider='jev',input_tokens=1000)),.000042)

    def test_lts_cost_is_historical_and_dispatch_matches_the_report(self):
        from ravora.jev_models import INTRO_END, LTS
        from ravora.scheduled_budget import auxiliary_used
        from ravora.budget_status import AUX_COST
        for model, when, units in ((LTS, INTRO_END-1, 21), (LTS, INTRO_END, 42),
                                   ('jev-1.14.0', INTRO_END-1, 42)):
            key = self.reaction(model)
            self.store.dispatch_scheduled_reaction(key)
            self.store.call_usage(key, dict(input_tokens=1000, response_model=model))
            self.store.call_state(key, 'accepted')
            with self.store.connect() as db:
                db.execute('UPDATE api_usage SET created_at=? WHERE id=?', (when, key))
                cost, month = db.execute(f"""SELECT {AUX_COST},json_extract(p.summary,'$.aux_budget_month')
                      FROM provider_calls p JOIN api_usage a USING(id) WHERE p.id=?""", (key,)).fetchone()
                self.assertEqual(cost, units)
            self.assertAlmostEqual(estimate(dict(provider='jev', cost_estimate=None, input_tokens=1000,
                                                 model=model, created_at=when)), units/1e6)
        unknown = self.reaction(LTS)
        self.store.dispatch_scheduled_reaction(unknown)
        self.store.call_state(unknown, 'outcome_unknown')
        with self.store.connect() as db:
            self.assertEqual(auxiliary_used(db, month), 105 + JEV_RESERVATION)
        with self.assertRaisesRegex(ProviderError, 'UNPRICED'):
            self.store.dispatch_scheduled_reaction(self.reaction('jev-preview'))
