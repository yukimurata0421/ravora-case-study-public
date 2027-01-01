"""上限の裏確認。使い捨ての台帳だけを使い、外部には接続しない。"""
from dataclasses import replace
from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Thread
import time
import unittest
from unittest.mock import Mock, patch

from ravora import luna_budget as budget
from ravora.conversation import MemoryStore
from ravora.llm.ledger import LunaDispatch
from ravora.llm.openai import spend_guard, voice
from ravora.llm.openai.spend_guard import OwnerVoice, SpendGuard
from ravora.luna_transport import PROFILE
from ravora.providers import ProviderError

SIZE = 1800
AMOUNT = PROFILE.reserve(SIZE)


class Account(LunaDispatch, MemoryStore):
    console_owner = 'owner'


class SpendGuardTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory()))/'book.sqlite3'
        self.count = 0

    def open(self, total=AMOUNT*3, monthly=20, **options):
        self.store = Account(self.path)
        self.cap = self.store.console_allowance = budget.ConsoleLimits(total)
        self.luna = OwnerVoice('', self.cap, early_dispatch=True)
        # 定期確認は止め、試験側から check() を呼んで順序を固定する。
        self.guard = SpendGuard(self.store, self.cap, monthly, **{'interval': 500, 'stale': 1000, **options})
        self.enterContext(patch.object(self.guard, '_wake', Mock(wait=self.guard._stop.wait)))
        return self.enterContext(self.guard)

    def prepare(self):
        self.count += 1
        turn = f'turn-{self.count}'
        self.store.start(turn, 'local', '')
        return self.luna.prepare(self.store, turn, 'voice_reply')

    def send(self, key=None, current=lambda: True):
        key = key or self.prepare()
        self.luna.dispatch(self.store, key, SIZE, PROFILE.output_limit, 1, 20, current)
        return key

    def state(self, key):
        with self.store.connect() as db:
            return db.execute("""SELECT state,attempted,json_extract(summary,'$.openai_reserved_microusd'),
                json_extract(summary,'$.luna_account') FROM provider_calls WHERE id=?""", (key,)).fetchone()

    def refused(self, code, key=None):
        key = key or self.prepare()
        with self.assertRaisesRegex(ProviderError, code):
            self.send(key)
        self.assertEqual(self.state(key)[:2], ('prepared', 0))

    def test_same_version_skips_both_rollups_and_commits_before_send(self):
        guard = self.open()
        guard._snapshot = replace(guard._snapshot, version=b'matching')
        self.enterContext(patch.object(spend_guard, '_version', return_value=b'matching'))
        with patch.object(budget, 'usage', side_effect=AssertionError), \
                patch.object(voice, 'monthly_usage', side_effect=AssertionError):
            key = self.send()
        self.assertEqual(guard.status()["hits"], 1)
        self.assertEqual(self.state(key), ('dispatched', 1, AMOUNT, 'owner_voice_v1'))

    def test_same_record_and_refusals_as_the_original_reservation(self):
        self.open()
        columns = 'p.provider,p.operation,p.state,p.attempted,p.summary,a.status,a.attempted,a.mode,a.model'
        def record(key):
            with self.store.connect() as db:
                row = db.execute(f'SELECT {columns} FROM provider_calls p JOIN api_usage a USING(id) WHERE p.id=?',
                                 (key,)).fetchone()
            summary = json.loads(row[4])
            self.assertAlmostEqual(summary.pop('luna_sent_at'), time.time(), delta=5)
            return (*row[:4], summary, *row[5:])
        def original(key, **changes):
            options = dict(size=SIZE, output=PROFILE.output_limit, attempts=1) | changes
            budget.reserve(self.store, key, options['size'], options['output'], options['attempts'], self.cap,
                           check=lambda *_: None)
        def guarded(key, **changes):
            options = dict(size=SIZE, output=PROFILE.output_limit, attempts=1) | changes
            self.guard.reserve(key, options['size'], options['output'], options['attempts'],
                               profile=PROFILE, check=lambda *_: None)
        keys = self.prepare(), self.prepare()
        original(keys[0])
        guarded(keys[1])
        self.assertEqual(record(keys[0]), record(keys[1]))
        def broken(statement):
            key = self.prepare()
            with self.store.connect() as db:
                db.execute(statement, (key,))
            return key
        for name, make, changes in (
                ('sent', lambda: keys[0], {}), ('unknown', lambda: 'none', {}),
                ('output', self.prepare, {'output': 1}), ('attempts', self.prepare, {'attempts': 2}),
                ('size', self.prepare, {'size': 1.5}),
                ('ended', lambda: broken("UPDATE conversation_turns SET status='completed' WHERE turn_id="
                                         '(SELECT turn_id FROM provider_calls WHERE id=?)'), {}),
                ('purpose', lambda: broken("UPDATE provider_calls SET summary=json_set(summary,'$.purpose',"
                                           "'viewer_reply') WHERE id=?"), {}),
                ('tagged', lambda: broken("UPDATE provider_calls SET summary=json_set(summary,'$.luna_account',"
                                          "'owner_voice_v1') WHERE id=?"), {})):
            for reserve in (original, guarded):
                with self.subTest(name=name, by=reserve.__name__), self.assertRaises(ProviderError):
                    reserve(make(), **changes)

    def test_own_burst_stops_at_the_limit_before_any_recheck(self):
        guard = self.open()
        for _ in range(3):
            self.send()
        self.assertEqual(guard.checks, 1)
        self.refused('LOCAL_LUNA_TOTAL_LIMIT')
        guard.check()
        self.assertEqual(guard.status()['unchecked'], 0)
        self.refused('LOCAL_LUNA_TOTAL_LIMIT')

    def test_other_process_is_seen_even_before_the_next_check(self):
        guard = self.open()
        other = Account(self.path)
        other.console_allowance = self.cap
        for i in range(3):
            other.start(f'other-{i}', 'local', '')
            key = self.luna.prepare(other, f'other-{i}', 'voice_reply')
            budget.reserve(other, key, SIZE, PROFILE.output_limit, 1, self.cap, check=lambda *_: None)
        self.refused('LOCAL_LUNA_TOTAL_LIMIT')
        guard.check()
        self.refused('LOCAL_LUNA_TOTAL_LIMIT')

    def test_hour_limit_opens_again_when_the_window_moves(self):
        guard = self.open()
        with patch.object(guard, 'limits', budget.ConsoleLimits(AMOUNT*3, hour=AMOUNT)), \
                patch.object(self.store, 'console_allowance', guard.limits), \
                patch.object(self.luna, 'limits', guard.limits):
            key = self.send()
            self.refused('LOCAL_LUNA_HOUR_LIMIT')
            with self.store.connect() as db:
                db.execute("UPDATE provider_calls SET summary=json_set(summary,'$.luna_sent_at',?) WHERE id=?",
                           (time.time()-3700, key))
            guard.check()
            self.send()

    def test_month_uses_the_owner_ceiling(self):
        self.open(monthly=(AMOUNT*1.5)/1e6)
        self.send()
        self.refused('LOCAL_MONTHLY_REPLY_LLM_LIMIT')

    def test_missing_month_budget_never_opens(self):
        self.open(monthly=0)
        self.refused('LOCAL_MONTHLY_REPLY_LLM_LIMIT')

    def test_two_sessions_compete_for_last_booking(self):
        self.open(total=AMOUNT)
        other = Account(self.path)
        other.console_allowance = self.cap
        self.enterContext(SpendGuard(other, self.cap, 20))
        other.start('other', 'local', '')
        pairs = [(self.store, self.prepare()), (other, self.luna.prepare(other, 'other', 'voice_reply'))]
        barrier = Barrier(2)
        results = []
        def reserve(store, call):
            barrier.wait(timeout=5)
            try:
                self.luna.dispatch(store, call, SIZE, PROFILE.output_limit, 1, 20, lambda: True)
                results.append('sent')
            except ProviderError as error:
                results.append(str(error))
        jobs = [Thread(target=reserve, args=pair) for pair in pairs]
        for job in jobs:
            job.start()
        for job in jobs:
            job.join(10)
        self.assertCountEqual(results, ['sent', 'LOCAL_LUNA_TOTAL_LIMIT'])
        self.assertEqual(sum(self.state(key)[1] for _, key in pairs), 1)

    def test_changed_version_rechecks_before_commit(self):
        guard = self.open(total=AMOUNT)
        guard._snapshot = replace(guard._snapshot, version=b'old')
        self.enterContext(patch.object(spend_guard, '_version', return_value=b'new'))
        self.send()
        self.refused('LOCAL_LUNA_TOTAL_LIMIT')
        self.assertEqual(guard.status()['misses'], 2)

    def test_luna_change_uses_only_current_legacy_charge_and_new_rollup(self):
        guard = self.open(total=AMOUNT)
        guard._snapshot = replace(guard._snapshot, version=spend_guard._Version(b'gemini', b'old'),
                                  legacy_charge=451)
        for legacy, expected in ((b'gemini', 451), (b'other', None)):
            with self.subTest(legacy=legacy), \
                    patch.object(spend_guard, '_version', return_value=spend_guard._Version(legacy, b'new')), \
                    patch.object(spend_guard, '_usage', return_value=dict(hour=0, day=0, total=1, month=0)) as calc:
                self.refused('LOCAL_LUNA_TOTAL_LIMIT')
                self.assertEqual(calc.call_args.kwargs, dict(legacy_charge=expected))
        self.assertEqual(guard.status()['misses'], 2)

    def test_month_charge_adds_other_accounts_even_on_legacy_hit(self):
        db = Mock()
        when = datetime.now(spend_guard.gemini_budget.JST)
        with patch.object(type(db), 'luna_bookings', 'all-luna', create=True), \
                patch.object(budget, 'usage', return_value=dict(hour=0, day=0, total=0)), \
                patch.object(voice, '_luna_between', return_value=120) as month, \
                patch.object(voice, 'monthly_usage', side_effect=AssertionError):
            totals = spend_guard._usage(db, when.timestamp(), when, None, legacy_charge=310)
            first, following = voice._month(when)
            month.assert_called_once_with(db, 'all-luna', first.timestamp(), following.timestamp())
            self.assertEqual(totals['month'], 430)

    def test_no_phantom_debit_on_rollback_after_check(self):
        guard = self.open(total=AMOUNT)
        current = Mock(side_effect=[True, False])
        with self.assertRaisesRegex(ProviderError, 'LUNA_SOURCE_UNAVAILABLE'):
            self.send(current=current)
        self.assertEqual(current.call_count, 2)
        self.assertEqual(guard.status()['unchecked'], 0)
        self.send()

    def test_smaller_dispatch_limit_or_new_override_stops_on_a_hit(self):
        guard = self.open()
        guard._snapshot = replace(guard._snapshot, version=b'known')
        self.enterContext(patch.object(spend_guard, '_version', return_value=b'known'))
        small = (AMOUNT-1)/1e6
        key = self.prepare()
        with self.assertRaisesRegex(ProviderError, 'LOCAL_MONTHLY_REPLY_LLM_LIMIT'):
            self.luna.dispatch(self.store, key, SIZE, PROFILE.output_limit, 1, small, lambda: True)
        with patch.object(self.store, 'console_month_limit', return_value=small, create=True):
            self.refused('LOCAL_MONTHLY_REPLY_LLM_LIMIT', key)
        self.assertEqual(self.state(key)[:2], ('prepared', 0))

    def test_wait_for_database_expires_snapshot(self):
        guard = self.open()
        key = self.prepare()
        with patch.object(spend_guard, 'time') as clock:
            clock.time.return_value = time.time()
            clock.monotonic.side_effect = [guard._snapshot.started, guard._snapshot.started + guard.stale]
            self.refused('LUNA_SOURCE_UNAVAILABLE', key)

    def test_month_change_and_clock_reversal_recompute(self):
        guard = self.open(monthly=AMOUNT/1e6)
        jst = spend_guard.gemini_budget.JST
        boundary = datetime(2027, 2, 1, tzinfo=jst).timestamp()
        with patch.object(spend_guard, 'time', wraps=time) as clock:
            clock.time.return_value = boundary-1
            self.send()
            guard.check()
            guard._snapshot = replace(guard._snapshot, version=b'old')
            with patch.object(spend_guard, '_version', side_effect=AssertionError):
                clock.time.return_value = boundary-2
                self.refused('LOCAL_MONTHLY_REPLY_LLM_LIMIT')
                clock.time.return_value = boundary
                self.send()

    def test_settlement_wakes_background_reader(self):
        guard = self.open()
        with patch.object(voice.Voice, 'accept') as accept:
            self.luna.accept(self.store, 'test', {})
        accept.assert_called_once_with(self.store, 'test', {})
        guard._wake.set.assert_called_once()

    def test_duplicate_turn_is_still_refused(self):
        self.open()
        self.send(key := self.prepare())
        with self.assertRaises(ProviderError):
            self.send(key)
        again = self.luna.prepare(self.store, f'turn-{self.count}', 'voice_reply')
        with self.assertRaisesRegex(ProviderError, 'DUPLICATE_LUNA_DISPATCH'):
            self.send(again)

    def test_temporary_failure_is_tolerated_until_stale(self):
        guard = self.open()
        with patch.object(guard, '_read', side_effect=OSError):
            with self.assertRaises(OSError):
                guard.check()
        self.send()
        with patch.object(guard, 'stale', 0):
            self.refused('LUNA_SOURCE_UNAVAILABLE')
        guard.check()
        self.send()

    def test_invalid_ledger_stops_at_once(self):
        guard = self.open()
        key = self.send()
        with self.store.connect() as db:
            db.execute("UPDATE provider_calls SET summary=json_set(summary,'$.openai_reserved_microusd',-1) WHERE id=?", (key,))
        with self.assertRaises(ProviderError):
            guard.check()
        self.refused('INVALID_LUNA_LEDGER')

    def test_stopped_worker_refuses(self):
        guard = self.open()
        guard._stop.set()
        guard._thread.join(5)
        self.refused('LUNA_SOURCE_UNAVAILABLE')

    def test_broadcast_and_foreign_guard_are_rejected(self):
        guard = self.open()
        for field, value in (('scheduled_budget', True), ('luna_only', False), ('console_owner', None),
                             ('readonly', True), ('console_allowance', budget.Limits(5000))):
            with self.subTest(field=field), patch.object(self.store, field, value, create=True):
                with self.assertRaises(ProviderError):
                    SpendGuard(self.store, self.cap, 20)
        other = Account(self.path)
        other.console_allowance = self.cap
        other.spend_guard = guard
        with self.assertRaisesRegex(ProviderError, 'INVALID_LUNA_VOICE_BINDING'):
            spend_guard.bound(other, self.cap)
        with self.assertRaisesRegex(ProviderError, 'INVALID_LUNA_VOICE_BINDING'):
            SpendGuard(self.store, self.cap, 20).__enter__()

    def test_hybrid_accounting_must_belong_to_same_store(self):
        self.open()
        self.store.owner_history = voice.VoiceHistory()
        self.store.owner_settlement = Mock(store=Account(self.path))
        self.refused('INVALID_LUNA_VOICE_BINDING')

    def test_first_check_must_succeed(self):
        self.open()
        guard = self.guard
        del self.store.spend_guard
        fresh = SpendGuard(self.store, self.cap, 20)
        with patch.object(fresh, '_read', side_effect=OSError), self.assertRaises(OSError):
            fresh.__enter__()
        self.assertFalse(hasattr(self.store, 'spend_guard'))
        self.store.spend_guard = guard

    def test_close_restores_the_previous_path(self):
        store = Account(self.path)
        store.console_allowance = cap = budget.ConsoleLimits(AMOUNT*3)
        with SpendGuard(store, cap, 20) as guard:
            pass
        self.assertFalse(guard._thread.is_alive())
        self.assertIsNone(spend_guard.bound(store, cap))
        with patch.object(voice.Voice, 'dispatch') as original:
            OwnerVoice('', cap).dispatch(store, 'key', SIZE, 1, 1, 20, None)
        original.assert_called_once_with(store, 'key', SIZE, 1, 1, 20, None)


class LegacyChargeTests(unittest.TestCase):
    """旧料金を再利用できるのは、月と旧料金の明細・利用行が一致した時だけ。"""

    def setUp(self):
        self.db = object()
        self.saved = spend_guard._Snapshot(
            1, 2, '2027-01', {}, ('(13,2)',), spend_guard._Version(b'prior', b'old'), 105)
        self.charge = self.enterContext(patch.object(voice, '_previous_usage', return_value=112))
        self.positions = self.enterContext(patch.object(spend_guard, '_positions', return_value=('(14,1)',)))
        self.new = spend_guard._Version(b'prior', b'new')
        self.stamp = self.enterContext(patch.object(spend_guard, '_version', return_value=self.new))

    def test_luna_change_keeps_only_legacy_charge(self):
        for ids, amount in ((self.saved.positions, 105), (None, 0), ((), 0)):
            with self.subTest(ids=ids):
                saved = replace(self.saved, positions=ids, legacy_charge=amount)
                self.assertEqual(spend_guard._read_legacy(self.db, saved.month, saved),
                                 (ids, self.new, amount))
                self.stamp.assert_called_with(self.db, ids)
                self.assertNotEqual(self.new, saved.version)
        self.charge.assert_not_called()
        self.positions.assert_not_called()

    def test_legacy_change_refreshes_candidate_positions_and_cost(self):
        new = spend_guard._Version(b'new', b'old')
        self.stamp.side_effect = (spend_guard._Version(b'changed', b'old'), new)
        self.assertEqual(spend_guard._read_legacy(self.db, self.saved.month, self.saved),
                         (('(14,1)',), new, 112))
        self.stamp.assert_called_with(self.db, ('(14,1)',))
        self.charge.assert_called_once_with(self.db, self.saved.month)
        self.positions.assert_called_once_with(self.db, self.saved.month)

    def test_invalid_snapshot_or_different_month_never_reuses_charge(self):
        for saved in (None, replace(self.saved, version=None), replace(self.saved, legacy_charge=None),
                      replace(self.saved, month='2026-12')):
            with self.subTest(saved=saved):
                self.assertEqual(spend_guard._read_legacy(self.db, '2027-01', saved),
                                 (('(14,1)',), self.new, 112))
        self.assertEqual(self.charge.call_count, 4)

    def test_missing_stamp_fails_closed_when_recheck_fails(self):
        self.stamp.side_effect = ProviderError('INVALID_LUNA_LEDGER')
        with self.assertRaisesRegex(ProviderError, 'INVALID_LUNA_LEDGER'):
            spend_guard._read_legacy(self.db, self.saved.month, self.saved)
        self.charge.assert_not_called()


class Worker(unittest.TestCase):
    def test_send_wakes_the_checker(self):
        with TemporaryDirectory() as folder:
            store = Account(Path(folder)/'book.sqlite3')
            store.console_allowance = cap = budget.ConsoleLimits(AMOUNT*3)
            with SpendGuard(store, cap, 20) as guard:
                owner = OwnerVoice('', cap, early_dispatch=True)
                store.start('turn', 'local', '')
                key = owner.prepare(store, 'turn', 'voice_reply')
                owner.dispatch(store, key, SIZE, PROFILE.output_limit, 1, 20, lambda: True)
                limit = time.monotonic()+5
                while guard.status()['unchecked'] and time.monotonic() < limit:
                    time.sleep(.01)
                self.assertEqual(guard.status()['unchecked'], 0)
                self.assertGreaterEqual(guard.checks, 2)


if __name__ == '__main__':
    unittest.main()
