import unittest
from unittest.mock import Mock

from scripts.evaluate_jev_delivery import compare
from ravora.host_delivery import LABELS
from ravora.jev_models import BASELINE, LTS
from ravora.providers import JevReaction, ProviderError
from ravora.settings import ProviderSettings


def answers(score):
    probs = {k:score if k == 'plain' else (1-score)/5 for k in LABELS}
    return dict(delivery=dict(type='choice', choice='plain', probabilities=probs),
                host_contrast=dict(type='noul', noul=.02),
                **{k:dict(type='noul', noul=.1) for k in ('joy','surprise','thinking','concern')})


def row():
    return dict(case='one', phase='final', expected='plain',
                results=[dict(model=m, request_sha='0'*64, raw=answers(.57)) for m in (BASELINE, LTS)])


class JevDeliveryTests(unittest.TestCase):
    def test_comparison_counts_holds_and_raw_choices(self):
        other = row()
        other.update(case='two', expected='fear')
        data = compare([row(), other])['final']
        self.assertEqual(data[BASELINE+'/selected']['held'], 2)
        self.assertEqual(data[LTS+'/original']['held'], 2)
        self.assertEqual(data[LTS+'/selected']['by_label']['plain']['precision'], .5)
        self.assertEqual(data[BASELINE+'/top1']['wrong'], 1)
        self.assertEqual(data[LTS+'/selected']['errors'], {'fear>plain':1})

    def test_rejects_unmatched_or_duplicated_results(self):
        for change in [dict(model=LTS), dict(request_sha='a'*64), dict(raw={})]:
            item = row()
            item['results'][0].update(change)
            with self.assertRaises(ValueError):
                compare([item])
        with self.assertRaises(ValueError):
            compare([row(), row()])

    def test_provider_passes_model_and_phase_and_rejects_drift(self):
        http = Mock()
        s = ProviderSettings(jev_model=LTS, jev_key='fixture', api_enabled=True, mode='cloud')
        http.json.return_value = dict(model=LTS, answers=answers(.57))
        adapter = JevReaction(s, http)
        for phase, label in [('partial',''), ('final','plain')]:
            out = adapter.classify('そろそろ次の話に移ってもいいかな。', dialogue=True, host_delivery=phase)
            self.assertEqual(out['_host_delivery'].label, label)
        http.json.return_value['model'] = BASELINE
        with self.assertRaisesRegex(ProviderError, 'MODEL_MISMATCH'):
            adapter.classify('次の話題を選んでほしい。', dialogue=True, host_delivery='final')
