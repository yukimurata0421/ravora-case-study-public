"""会話サーバーを開始せず、本人の帳簿・資料の起動条件と再開処理を検査する。"""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from ravora import owner_pipeline as owner
from ravora import luna_budget
from ravora.luna_transport import PROFILE
from ravora.luna_settlement import receipt


def usage():
    data = dict(response_model=PROFILE.model,service_tier=PROFILE.tier,rpc_attempts=1,
                cache_write_reported=True,input_tokens=20,cached_input_tokens=0,
                cache_write_tokens=0,output_tokens=12,total_tokens=32)
    data['cost_nanousd'] = PROFILE.price(data)
    return receipt(uuid4().hex, data)


class TestOwnerPipeline(TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.store = SimpleNamespace(console_owner='example', scheduled_budget=False, luna_only=True,
                                     console_allowance=luna_budget.ConsoleLimits(40000))

    def test_pending_survives_restart_and_is_removed_after_ack(self):
        event = usage()
        owner.journal(self.folder).put(event)
        reopened = owner.journal(self.folder)
        (key, raw), = reopened.items()
        self.assertEqual(reopened.open(key, raw), event)
        reopened.ack(key, raw)
        self.assertFalse(list(owner.journal(self.folder).items()))

    def test_unverified_restart_keeps_original_data(self):
        owner.journal(self.folder).put(usage())
        key = self.folder/'owner.key'
        data = self.folder/'receipts.jsonl'
        expected = data.read_bytes()
        key.unlink()
        with self.assertRaisesRegex(ValueError, 'MISSING_RECEIPT_KEY'):
            owner.journal(self.folder)
        self.assertFalse(key.exists())
        self.assertEqual(data.read_bytes(), expected)

    def test_private_state(self):
        self.folder.chmod(0o750)
        with self.assertRaisesRegex(ValueError, 'PRIVATE_DIRECTORY_REQUIRED'):
            owner.journal(self.folder)
        self.assertFalse((self.folder/'owner.key').exists())

    def test_no_charge_binding_on_non_owner_or_shared_store(self):
        journal = owner.journal(self.folder)
        for k,v in [('luna_only',False), ('scheduled_budget',True), ('console_owner',None),
                    ('readonly',True), ('console_allowance',None)]:
            with self.subTest(field=k), patch.object(self.store,k,v,create=True):
                with self.assertRaisesRegex(ValueError,'OWNER_LEDGER_REQUIRED'):
                    with owner.accounting(self.store,journal):
                        self.fail()

    def test_restore_after_service_exception(self):
        journal = owner.journal(self.folder)
        with patch.object(owner,'Settlement') as settlement, patch.object(owner.VoiceHistory,'prime') as prime:
            with self.assertRaisesRegex(RuntimeError,'test interrupt'):
                with owner.accounting(self.store,journal) as (worker, history):
                    self.assertIs(history, self.store.owner_history)
                    self.assertIs(worker, self.store.owner_settlement)
                    prime.assert_called_once_with(self.store)
                    with self.assertRaisesRegex(ValueError,'DUPLICATE_OWNER_LEDGER'):
                        with owner.accounting(self.store,journal):
                            self.fail()
                    raise RuntimeError('test interrupt')
            self.assertFalse(hasattr(self.store,'owner_history'))
            self.assertFalse(hasattr(self.store,'owner_settlement'))
            settlement.return_value.__exit__.assert_called_once()

    def test_missing_index_keeps_default_full_lookup(self):
        with patch('ravora.article_semantic.attach',return_value=False):
            self.assertEqual(owner.prepare_articles(self.store,None),{})
            self.assertFalse(hasattr(self.store,'article_candidates'))
            self.store.scheduled_budget = True
            with self.assertRaisesRegex(ValueError,'OWNER_LEDGER_REQUIRED'):
                owner.prepare_articles(self.store,None)
