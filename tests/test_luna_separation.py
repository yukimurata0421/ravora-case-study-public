import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
"""開発用の持ち越し、配信の送信直前予約、DBの再読込を一時ファイルで試す。"""
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from check_luna_budgets import Allocation
from ravora import luna_budget as budget
from ravora.conversation import MemoryStore
from ravora.luna_live import Settings
from ravora.luna_transport import PROFILE, TIER_PROFILE
from ravora.providers import ProviderError

NOW = 1_800_000_000
COST = TIER_PROFILE.reserve(2048)


def billing(store, *, name='sample', at=NOW, amount=300_000, settled=None):
    with patch('time.time',return_value=at):
        store.start(name,'billing:development','',usage_session='comparison')
        with store.connect() as db:
            db.execute("UPDATE conversation_turns SET status='accounting',state='ACCOUNTING' WHERE id=?",(name,))
        body = dict(study='comparison',purpose='ja_news_write',luna_sent_at=at,
                    openai_reserved_microusd=amount,luna_settled_microusd=settled)
        key = store.prepare_call(name,'openai','news_comparison',body,model=PROFILE.model,mode='cloud')
        store.call_state(key,'accepted' if settled else 'outcome_unknown',attempted=True)
        return key


def reserve(store, limits, turn):
    store.start(turn,'test','')
    k = store.prepare_call(turn,'openai','stream_generate',dict(
            purpose='desk_tier',route='ws',service_tier='fast',effort='none'),model=PROFILE.model,mode='cloud')
    if isinstance(limits, Allocation):
        return limits.reserve_development(store,k,2048,1200,1)
    return budget.reserve(store,k,2048,1200,1,limits)


class Separate(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.clock = self.enterContext(patch('time.time',return_value=NOW))
        self.live = MemoryStore(self.root/'live.sqlite3')
        self.dev = MemoryStore(self.root/'development.sqlite3')
        self.key = billing(self.live)
        billing(self.live,name='settled',at=NOW-4000,amount=400_000,settled=200_000)
        self.base = dict(previous=100_000,dev_cap=600_000+COST,live_cap=4*COST)
        with self.live.connect() as db,self.dev.connect() as dev:
            self.plan = Allocation.from_ledger(db,NOW,**self.base,development_db=dev)

    def test_legacy_and_opt_in_before_dispatch(self):
        with self.live.connect() as db:
            original = budget.usage(db,NOW)
            self.assertEqual(original,dict(hour=300_000,day=500_000,total=500_000,reserved=700_000))
            self.assertEqual(budget.usage(db,NOW,self.plan.broadcast),dict(hour=0,day=0,total=0,reserved=0))
            self.assertEqual(budget.status(db,self.plan.broadcast,NOW)['hour']['remaining_usd'],.25)
        with self.assertRaisesRegex(ProviderError,'LOCAL_LUNA_HOUR_LIMIT'):
            reserve(self.live,budget.Limits(2_000_000),'legacy')
        self.assertEqual(reserve(self.live,self.plan.broadcast,'air'),COST)
        with self.live.connect() as db:
            self.assertEqual(budget.usage(db,NOW,self.plan.broadcast)['total'],COST)
            self.assertEqual(budget.usage(db,NOW)['total'],500_000+COST)

    def test_separate_unknowns_remain_spent_after_restart_and_time_passage(self):
        live = replace(self.plan.broadcast,total=COST)
        self.assertEqual(reserve(self.dev,self.plan,'experiment'),COST)
        self.assertEqual(reserve(self.live,live,'broadcast'),COST)
        self.clock.return_value += 90_000
        a = MemoryStore.existing(self.live.path,readonly=False)
        b = MemoryStore.existing(self.dev.path,readonly=False)
        for store,caps in ((a,live),(b,self.plan)):
            with self.assertRaisesRegex(ProviderError,'LOCAL_LUNA_TOTAL_LIMIT'):
                reserve(store,caps,'later')
        with a.connect() as db,b.connect() as experiment:
            result = self.plan.report(db,self.clock.return_value,experiment)
            self.assertEqual(result['development']['remaining'],0)
            self.assertEqual(result['broadcast']['remaining'],3*COST)
            self.assertEqual(result['broadcast']['hour_left'],250_000)
            self.assertEqual(result['broadcast']['day_left'],1_500_000)
            self.assertEqual(result['broadcast']['used']+result['development']['used'],
                             self.base['previous']+budget.usage(db,NOW)['total']+budget.usage(experiment,NOW)['total'])

    def test_shared_ledger_is_not_a_development_destination(self):
        with self.live.connect() as db,self.live.connect() as same:
            for alias in (db,same):
                with self.assertRaisesRegex(ValueError,'SHARED_LUNA_LEDGER'):
                    self.plan.report(db,NOW,alias)
                with self.assertRaisesRegex(ValueError,'SHARED_LUNA_LEDGER'):
                    Allocation.from_ledger(db,NOW,**self.base,development_db=alias)

    def test_dev_reservation_requires_the_designated_non_broadcast_database(self):
        other = MemoryStore(self.root/'empty.sqlite3')
        with self.live.connect() as db,self.dev.connect() as dev,other.connect() as different:
            view = Allocation.from_ledger(db,NOW,**self.base)
            for source in (None,different):
                with self.assertRaisesRegex(ValueError,'WRONG_LUNA_DEVELOPMENT_LEDGER'):
                    self.plan.report(db,NOW,source)
            larger = Allocation.from_ledger(db,NOW,**(self.base|dict(dev_cap=2_000_000)),development_db=dev)
        for i,(store,plan) in enumerate(((other,self.plan),(self.dev,view),(self.live,larger))):
            with self.assertRaisesRegex(ValueError,'WRONG_LUNA_DEVELOPMENT_LEDGER'):
                reserve(store,plan,f'wrong-{i}')
        with patch.object(self.dev,'scheduled_budget',True):
            with self.assertRaisesRegex(ValueError,'WRONG_LUNA_DEVELOPMENT_LEDGER'):
                reserve(self.dev,self.plan,'scheduled')
        for store in (self.live,self.dev,other):
            with store.connect() as db:
                self.assertEqual(db.execute("""SELECT COUNT(*) FROM provider_calls
                    WHERE operation='stream_generate' AND attempted=1""").fetchone(),(0,))

    def test_spent_development_balance_cannot_be_reset_by_reloading_or_shrinking_the_cap(self):
        reserve(self.dev,self.plan,'first')
        with self.live.connect() as db,self.dev.connect() as dev:
            restored = Allocation.from_ledger(db,NOW,**self.base,development_db=dev)
            self.assertEqual(restored.report(db,NOW,dev)['development']['remaining'],0)
            with self.assertRaisesRegex(ValueError,'LUNA_ALLOCATION_EXHAUSTED'):
                Allocation.from_ledger(db,NOW,**(self.base|dict(dev_cap=600_000)),development_db=dev)
        with self.assertRaisesRegex(ProviderError,'LOCAL_LUNA_TOTAL_LIMIT'):
            reserve(self.dev,restored,'next')

    def test_no_automatic_topup_and_no_negative_or_boolean_cap(self):
        with self.live.connect() as db:
            for changes in (dict(previous=True),dict(live_cap=-1),dict(live_cap=10_000_000),
                            dict(dev_cap=599_999)):
                with self.assertRaisesRegex(ValueError,'ALLOCATION'):
                    Allocation.from_ledger(db,NOW,**(self.base | changes))

    def test_config_selects_the_same_ledger_as_the_dispatcher(self):
        path = self.root/'luna.json'
        params = dict(key_file=str(self.root/'never-read'),total_microusd=4*COST,
                      hour_microusd=250_000,day_microusd=1_500_000,tier=True,viewer=True)
        path.write_text(json.dumps(params))
        self.assertIsNone(Settings.read(path).limits.development_sha256)
        path.write_text(json.dumps(dict(params,development_sha256=self.plan.broadcast.development_sha256)))
        self.assertEqual(Settings.read(path).limits,self.plan.broadcast)
        for value in ('',True,42,'*'*64,'a'*63):
            path.write_text(json.dumps(dict(params,development_sha256=value)))
            with self.assertRaises(ValueError):
                Settings.read(path)

    def test_missing_changed_or_extra_development_claim_stops_before_send(self):
        for sql in (
            "UPDATE provider_calls SET summary=json_set(summary,'$.openai_reserved_microusd',300001) WHERE id=?",
            "UPDATE api_usage SET status='failed' WHERE id=?",
            "UPDATE provider_calls SET operation='stream_generate' WHERE id=?",
            "UPDATE provider_calls SET summary=json_set(summary,'$.ja_news_prep_slot',1) WHERE id=?",
            "UPDATE conversation_turns SET played=1 WHERE id=(SELECT turn_id FROM provider_calls WHERE id=?)",
        ):
            with self.subTest(sql=sql),self.live.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                db.execute(sql,(self.key,))
                with self.assertRaisesRegex(ProviderError,'INVALID_LUNA_DEVELOPMENT'):
                    budget.status(db,self.plan.broadcast,NOW)
                db.rollback()
        billing(self.live,name='late')
        with self.assertRaisesRegex(ProviderError,'INVALID_LUNA_DEVELOPMENT'):
            reserve(self.live,self.plan.broadcast,'must-not-send')
        with self.live.connect() as db:
            self.assertEqual(db.execute("SELECT attempted FROM provider_calls WHERE turn_id='must-not-send'").fetchone(),(0,))

    def test_one_microusd_short_in_each_window_in_the_live_account(self):
        for field in ('hour','day','total'):
            with self.subTest(field=field),self.assertRaisesRegex(ProviderError,'LOCAL_LUNA_'+field.upper()+'_LIMIT'):
                reserve(self.live,replace(self.plan.broadcast,**{field:COST-1}),field)
        with self.live.connect() as db:
            self.assertEqual(budget.usage(db,NOW,self.plan.broadcast)['total'],0)
        self.assertEqual(reserve(self.live,replace(self.plan.broadcast,hour=COST,day=COST,total=COST),'exact'),COST)

    def test_development_has_no_independent_time_limit_but_cannot_exceed_cumulative(self):
        with self.live.connect() as db,self.dev.connect() as dev:
            plan = Allocation.from_ledger(db,NOW,**(self.base | dict(dev_cap=2_300_000+COST)),development_db=dev)
        billing(self.dev,amount=1_700_000)
        self.assertEqual(reserve(self.dev,plan,'today'),COST)
        with self.assertRaisesRegex(ProviderError,'LOCAL_LUNA_TOTAL_LIMIT'):
            reserve(self.dev,plan,'over')
