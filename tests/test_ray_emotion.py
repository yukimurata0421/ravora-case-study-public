"""Rayの発話判定、準備済み原稿と再生時の対応を外部送信せず検証する。"""
from importlib.util import find_spec
from unittest import SkipTest
if any(find_spec(dep) is None for dep in ('av', 'numpy', 'PIL', 'websocket')):
    raise SkipTest('Install the youtube-live extras for media tests.')

from concurrent.futures import Future
from contextlib import ExitStack
from dataclasses import replace
import json
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from ravora.conversation import MemoryStore
from ravora.japanese_news_bank import Bank
from ravora.japanese_news_desk import paragraphs
from ravora.live_media import Stage
from ravora.providers import JevReaction, ProviderError
from ravora.ray_emotion import (
    AXES, ChunkEmotions, TurnExpression, attach, expression, judge, news_chunks,
    news_id, prepare_news, prepared_scores, validate,
)
from ravora.ray_v2 import controls
from ravora.settings import ProviderSettings


def scores(**kwargs):
    return {**dict.fromkeys(AXES, .1), **kwargs}


def response(**kwargs):
    return dict(model='jev-1.14.0', usage=dict(input_tokens=700, output_tokens=9, total_tokens=709),
                answers={k: dict(type='noul', noul=v) for k, v in scores(**kwargs).items()})


class PlayoutTests(TestCase):
    def test_no_unwarranted_teasing_or_smile(self):
        self.assertEqual(expression(scores(surprise=.45, concern=.43)).preset, 'neutral')
        self.assertEqual(expression(scores(playful=.9)).preset, 'tease')
        self.assertEqual(expression(scores(playful=.9), section='report').feeling, 'reading')
        self.assertEqual(expression(scores(joy=.96, seriousness=.9), 'joy').feeling, 'serious')
        self.assertEqual(expression(scores(joy=.96, empathy=.9)).preset, 'troubled')
        self.assertEqual(expression(scores(playful=.92), listening=scores(concern=.9)).feeling, 'serious')
        self.assertEqual(expression(None, section='view').values, ())

    def test_voice_and_desk_share_the_decision(self):
        for axis, preset in [('thinking', 'neutral'), ('playful', 'tease'), ('embarrassment', 'shy'),
                             ('empathy', 'troubled'), ('curiosity', 'allure'), ('surprise', 'surprise')]:
            e = expression(scores(**{axis: .83}))
            stage = Stage(expression='joy', emotion=e)
            self.assertEqual(e.preset, preset)
            self.assertEqual(controls(stage, None)[0]['preset'], e.preset)

    def test_first_result_can_arrive_during_attack_then_smile_relaxes(self):
        turn, engine, job = TurnExpression(), Mock(), Future()
        engine.take.return_value = ('live', job)
        turn.begin(engine, 'a', 0, 90, '')
        self.assertEqual(turn.advance(90, 30, None, '').preset, 'neutral')
        job.set_result(scores(joy=.85))
        self.assertEqual(turn.advance(103, 30, None, '').preset, 'smile')
        self.assertEqual(turn.trace[-1]['delay_frames'], 13)
        self.assertEqual(turn.advance(151, 30, None, '').preset, 'soft_smile')

    def test_no_late_overwrite_of_same_or_next_chunk(self):
        turn, engine = TurnExpression(), Mock()
        first, late, last = Future(), Future(), Future()
        first.set_result(scores(embarrassment=.9))
        last.set_result(scores(seriousness=.9))
        engine.take.side_effect = [('live', first), ('live', late), ('prepared', last)]
        turn.begin(engine, 'a', 0, 0, '')
        initial = turn.advance(0, 30, None, '')
        turn.begin(engine, 'a', 1, 45, '')
        self.assertEqual(turn.advance(45, 30, None, ''), initial)
        self.assertEqual(turn.trace[-1]['reason'], 'late')
        late.set_result(scores(joy=.97))
        self.assertEqual(turn.advance(46, 30, None, ''), initial)
        turn.begin(engine, 'a', 2, 90, '')
        self.assertEqual(turn.advance(90, 30, None, '').feeling, 'serious')
        self.assertEqual([r['result'] for r in turn.trace], ['applied', 'fallback', 'applied'])

    def test_late_first_and_very_short_first(self):
        for end in (4, 16):
            turn, engine, job = TurnExpression(), Mock(), Future()
            engine.take.return_value = ('live', job)
            turn.begin(engine, 'a', 0, 0, 'report')
            turn.advance(0, 30, None, '')
            if end > 15:
                turn.advance(end, 30, None, '')
            turn.finish_clip()
            job.set_result(scores(joy=.96))
            self.assertEqual(turn.trace[0]['result'], 'fallback')
            self.assertEqual(turn.value.feeling, 'reading')


class ScheduledEmotionTests(TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(TemporaryDirectory()))
        self.store = MemoryStore(self.root/'db.sqlite3')
        self.store.scheduled_budget = True
        self.store.start('turn1', 'example', '')
        self.settings = replace(ProviderSettings(), mode='cloud', api_enabled=True, jev_key='fixture')
        self.http = Mock()
        self.http.json.return_value = response(joy=.81, playful=.95)
        self.slot = int(time.time()) + 7200
        self.state = dict(section='reply', previous='直前の発言。', current='次の発言。')

    def send(self):
        return judge(self.store, self.settings, 'turn1', 1, self.state, lambda: False, self.http)

    def test_nine_axes_separate_listening_from_speaking_and_preserve_labels(self):
        model = JevReaction(self.settings, self.http)
        self.assertEqual(set(model.classify('例')['scores']), {'joy', 'concern', 'surprise'})
        model.expressive = True
        value = model.classify('例')
        self.assertEqual(set(value['scores']), set(AXES))
        self.assertEqual(value['reaction'], 'joy')
        self.http.json.return_value['answers']['playful'] = None
        self.assertEqual(model.classify('例')['reaction'], 'joy')
        self.http.json.return_value['answers']['joy'] = None
        with self.assertRaises(ProviderError):
            model.classify('例')

    def test_sends_only_approved_context_and_accounts_for_tokens(self):
        self.assertEqual(self.send()['playful'], .95)
        payload = self.http.json.call_args.args[-1]
        self.assertEqual(json.loads(payload['state']), self.state)
        self.assertEqual(set(payload['questions']), set(AXES))
        with self.store.connect() as db:
            row = db.execute("""SELECT operation,p.state,p.attempted,a.input_tokens,p.summary
                                FROM provider_calls p JOIN api_usage a USING(id)""").fetchone()
        self.assertEqual(tuple(row[:4]), ('chunk_expression', 'accepted', 1, 700))
        self.assertIn('aux_reserved_usd_micros', json.loads(row[4]))
        self.assertNotIn('発言', row[4])

    def test_budget_or_disabled_never_sends(self):
        with patch('ravora.scheduled_budget.AUX_LIMIT', 1):
            self.assertIsNone(self.send())
        self.settings = replace(self.settings, api_enabled=False)
        self.assertIsNone(self.send())
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT state,attempted FROM provider_calls').fetchall(), [('held', 0)])
        self.http.json.assert_not_called()

    def test_invalid_scores_never_drive_avatar(self):
        for value in (True, -1, 1.01, float('nan'), None, '0.9'):
            with self.assertRaises(ProviderError):
                validate(scores(curiosity=value))
        del self.http.json.return_value['answers']['empathy']
        self.assertIsNone(self.send())

    def engine(self):
        engine = ChunkEmotions(self.store, self.settings, self.slot, transport=self.http)
        self.stack.callback(engine.close)
        return engine

    def test_no_wait_isolation_and_playability(self):
        engine = self.engine()
        cancel, release, entered = Event(), Event(), Event()

        def slow(*_):
            entered.set()
            release.wait(4)
            return response()

        self.http.json.side_effect = slow
        self.addCleanup(release.set)
        engine.submit('turn1', 0, '最初。', '', 'reply', cancel)
        self.assertTrue(entered.wait(2))
        engine.submit('turn1', 0, '重複。', '', 'reply', cancel)
        self.assertEqual(engine.take('turn2', 0), ('unavailable', None))
        source, job = engine.take('turn1', 0)
        self.assertEqual(source, 'live')
        self.assertFalse(job.done())
        engine.submit('turn1', 1, '取り消し。', '', 'reply', cancel, playable=lambda: False)
        self.assertIsNone(engine.take('turn1', 1)[1].result(timeout=2))
        cancel.set()
        release.set()
        self.assertIsNone(job.result(timeout=2))
        self.http.json.assert_called_once()

    def test_managed_ja_19_only(self):
        ctrl = SimpleNamespace(s=self.settings, store=self.store, reaction=JevReaction(self.settings, self.http))
        pipeline = SimpleNamespace(bridge=SimpleNamespace(controller=ctrl))
        slot = SimpleNamespace(arm='en-11', start=self.slot)
        cfg = dict(program_avatar=dict(renderer='ray-v2'))
        attach(self.stack, pipeline, slot, cfg)
        self.assertFalse(hasattr(ctrl, 'ray_emotions'))
        slot.arm = 'ja-19'
        attach(self.stack, pipeline, slot, {})
        self.assertFalse(hasattr(ctrl, 'ray_emotions'))
        attach(self.stack, pipeline, slot, cfg, transport=self.http)
        self.assertIsInstance(ctrl.ray_emotions, ChunkEmotions)
        self.assertTrue(ctrl.reaction.expressive)

    def test_exact_validated_news_reused_only_in_the_same_slot(self):
        from test_japanese_news_bank import DRAFT, REVIEW, article
        bank = Bank(self.root/'bank.sqlite3')
        story = replace(article(), expires=self.slot + 7200)
        bank.record(self.slot, 'pickup', self.slot-3600, 'ready', article=story)
        self.assertFalse(list(news_chunks(bank, self.slot, 8)))
        list(paragraphs(story, Mock(side_effect=[DRAFT, REVIEW]), bank))
        parts = list(news_chunks(bank, self.slot, 8))
        self.assertEqual([s['section'] for _, s in parts], ['report', 'view', 'view'])
        self.assertEqual(parts[2][1]['previous'], parts[1][1]['current'])
        self.assertEqual(parts[1][1]['current']+parts[2][1]['current'], DRAFT['lines'][1]['speech'])
        for count in (3, 0):
            self.assertEqual(prepare_news(self.store, self.settings, bank, self.slot,
                                          time.monotonic()+8, transport=self.http), count)
        self.assertEqual(self.http.json.call_count, 3)
        engine = self.engine()
        index, state = parts[0]
        engine.submit('turn1', index, state['current'], state['previous'], state['section'], Event(), news=True)
        source, job = engine.take('turn1', index)
        self.assertEqual(source, 'prepared')
        self.assertEqual(job.result()['joy'], .81)
        self.assertEqual(self.http.json.call_count, 3)
        self.assertFalse(prepared_scores(self.store, self.slot+1))
        for key in ('section', 'previous', 'current'):
            changed = dict(state, **{key:'変更'})
            self.assertNotIn(news_id(self.slot, self.settings.jev_model, changed), engine.news)

    def test_cannot_resend_news_when_the_preparation_ledger_is_unreadable(self):
        with patch('ravora.ray_emotion.prepared_scores', side_effect=sqlite3.OperationalError):
            engine = self.engine()
        engine.submit('turn1', 0, 'ニュース。', '', 'report', Event(), news=True)
        self.assertEqual(engine.take('turn1', 0), ('unavailable', None))
        self.http.json.assert_not_called()

    def test_unknown_preparation_is_never_resent(self):
        self.http.json.side_effect = TimeoutError
        with patch('ravora.ray_emotion.news_chunks', return_value=[(1, self.state)]):
            for _ in range(2):
                self.assertEqual(prepare_news(self.store, self.settings, None, self.slot,
                                              time.monotonic()+8, transport=self.http), 0)
        engine = self.engine()
        engine.submit('turn1', 1, self.state['current'], self.state['previous'], 'reply', Event(), news=True)
        source, job = engine.take('turn1', 1)
        self.assertEqual(source, 'prepared')
        self.assertIsNone(job.result())
        self.http.json.assert_called_once()
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT state FROM provider_calls').fetchone()[0], 'outcome_unknown')
