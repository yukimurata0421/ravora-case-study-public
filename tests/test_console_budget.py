"""Admission tests use a disposable account and never contact a provider."""
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest

from ravora import luna_budget as budget
from ravora.conversation import MemoryStore
from ravora.llm.ledger import LunaDispatch
from ravora.luna_transport import PROFILE
from ravora.providers import ProviderError


class Account(LunaDispatch, MemoryStore):
    console_owner = 'owner'


class ConsoleBudget(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / 'book.sqlite3'
        self.console = Account(self.path)
        self.amount = PROFILE.reserve(1800)
        self.cap = budget.ConsoleLimits(self.amount)
        self.console.console_allowance = self.cap
        self.live = budget.Limits(self.amount)

    def prepare(self, store, name, action='voice_reply', **extra):
        store.start(name, 'local', '')
        return store.prepare_call(name, 'openai', 'stream_generate', dict(
            purpose=action, route='ws', service_tier=PROFILE.tier, effort=PROFILE.effort, **extra),
            model=PROFILE.model, mode='cloud')

    def spend(self, store, key, cap):
        return budget.reserve(store, key, 1800, PROFILE.output_limit, 1, cap, check=lambda *args: None)

    def test_separate_rollup_and_unknown_across_reopen(self):
        old = Account(self.path)
        key = self.prepare(old, 'legacy')
        self.spend(old, key, self.live)
        old.call_state(key, 'outcome_unknown')
        key = self.prepare(self.console, 'new', 'voice_draft')
        self.spend(self.console, key, self.cap)
        self.console.call_state(key, 'outcome_unknown')
        again = Account.existing(self.path, readonly=False)
        again.console_allowance = self.cap
        with again.connect() as db:
            for limits, n in ((None, 2), (self.live, 1), (self.cap, 1)):
                report = budget.usage(db, time.time(), limits)
                self.assertEqual(report, dict.fromkeys(('total', 'hour', 'day', 'reserved'), n*self.amount))
        for store, name, cap in ((old, 'old-later', self.live), (again, 'again', self.cap)):
            with self.assertRaisesRegex(ProviderError, 'LOCAL_LUNA_TOTAL_LIMIT'):
                self.spend(store, self.prepare(store, name), cap)

    def test_only_bound_voice_may_charge_and_marker_is_not_input(self):
        other = Account(self.path)
        for name, store, limits, purpose, extra in (
                ('wrong-account', self.console, self.live, 'voice_reply', {}),
                ('wrong-store', other, self.cap, 'voice_draft', {}),
                ('wrong-purpose', self.console, self.cap, 'viewer_reply', {}),
                ('forged', other, self.live, 'voice_reply', {'luna_account': 'owner_voice_v1'})):
            key = self.prepare(store, name, purpose, **extra)
            with self.assertRaises(ProviderError):
                self.spend(store, key, limits)
        with self.console.connect() as db:
            self.assertEqual(budget.usage(db, time.time())['total'], 0)

    def test_no_escalation_or_development_credit(self):
        for values in ((1_000_001,), (1, 250_001), (1, 1, 1_500_001), (1, 1, 1, '0'*64), (0,)):
            with self.assertRaises(ValueError):
                budget.ConsoleLimits(*values)
