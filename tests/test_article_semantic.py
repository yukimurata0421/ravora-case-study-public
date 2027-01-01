"""本人用、放送済みの記事の補完。外部モデル、実DB、Redisサービスを利用しない。"""

from contextlib import nullcontext
from types import SimpleNamespace
import asyncio
import importlib.util
import sqlite3
import threading
import unittest
from unittest.mock import Mock, patch

from ravora import article_semantic as sem, developer_reference as dr


class Model:
    def __init__(self):
        import numpy as np
        self.np = np
        self.queries = []

    def __call__(self, text, *, query=False):
        if query:
            self.queries.append(text)
            return self.np.array([1., 0.])
        return self.np.array([1., 0.] if '給食' in text else [0., 1.])


class Cache:
    prefix = 'test:'

    def __init__(self):
        self.data = {}

    def call(self, name, invoke):
        return invoke(self)

    def getrange(self, key, start, end):
        return self.data.get(key, b'')[start:end + 1]

    def set(self, key, raw, ex):
        assert ex == 8
        self.data[key] = raw
        return True


class Store:
    def __init__(self):
        self.article_candidates = SimpleNamespace(owner='A', cache=Cache())
        self.console_owner = 'A'
        self.connection = SimpleNamespace(transaction=nullcontext)
        self.stamp = (1, 10, 50)
        self.rows = [
            (14, '山の積雪', '年末に積雪を観測'),
            (13, '給食の無償化', '四月から学校の給食費は無料です。'),
            (13, '園児の入園式', '桜が咲きました。'),
            (11, '不適切な資料', 'コメントを紹介'),
            (10, '期限切れの資料', ''),
        ]

    def connect(self):
        return nullcontext(self)

    def execute(self, sql, params=()):
        if sql == sem._WINDOW:
            return Mock(fetchone=lambda: self.stamp)
        if sql.startswith(sem._ROWS):
            if 'ANY(' in sql:
                result = [r for r in self.rows if r[0] in params[0]]
            else:
                result = self.rows
            return Mock(fetchall=lambda: result)
        if not sql.startswith('SET'):
            raise AssertionError(sql)


class Controls(unittest.TestCase):
    def test_mismatched_owner_or_missing_model_retains_existing_path(self):
        db = Store()
        db.console_owner = 'B'
        with patch.object(sem, '_Encoder') as model:
            self.assertFalse(sem.attach(db, None))
            model.assert_not_called()
        db.console_owner = 'A'
        with patch.object(sem, '_Encoder', side_effect=ImportError()), self.assertLogs(sem.__name__):
            self.assertFalse(sem.attach(db, None))
        self.assertFalse(hasattr(db.article_candidates, 'semantic'))

    def test_topic(self):
        for forbidden in ('コメントのニュース', '記録しないでほしい記事です', '視聴者のニュース',
                          '秘密のパスワードを載せた記事', '前の記事を読んで', '彼の話の費用は？',
                          'そのニュースを読んで', '積雪じゃなくてその記事を読んで'):
            self.assertFalse(sem._topic(forbidden), forbidden)
        self.assertEqual(sem._topic('積雪じゃなくて昼食代のニュースを教えて'), '昼食代')
        self.assertEqual(sem._topic('「冬じゃなくて春」のニュースを教えて'), '「冬じゃなくて春」')


@unittest.skipUnless(importlib.util.find_spec('numpy'), 'requires numpy')
class SemanticTests(unittest.TestCase):
    question = '昼食代のニュースを教えて'

    def setUp(self):
        self.store = Store()
        self.model = Model()
        with patch.object(sem, '_Encoder', return_value=self.model):
            self.assertTrue(sem.attach(self.store, None))
        self.index = self.store.article_candidates.semantic
        self.assertEqual(self.index.stats['prepared'], 3)

    def result(self, candidates=(), *, span=None):
        items = list(candidates)
        self.index.supplement(self.store, self.question, span, items)
        items.sort(key=lambda row: row[:2], reverse=True)
        return [entry for _, _, entry in items]

    def test_scoped_reuse_and_expiry(self):
        self.assertTrue(self.index.prefetch(None, self.question, None, current=lambda:True))
        self.assertIn('給食', self.result()[0]['text'])
        self.assertEqual(len(self.model.queries), 1)
        self.assertEqual(self.index.stats['memory_hit'], 1)
        self.assertEqual(len(self.result(span=(13,14))), 2)
        self.assertEqual(len(self.model.queries), 2)
        self.assertFalse(self.result(span=(0,0)))
        self.store.stamp = (1, 50, None)
        self.assertFalse(self.result())
        self.store.stamp = (1, 9, None)
        self.assertFalse(self.result())
        self.store.stamp = (2, 20, None)
        self.assertFalse(self.result())

    def test_no_content_returned_after_turn_or_owner_change(self):
        self.assertFalse(self.index.prefetch(None, self.question, None, current=Mock(side_effect=[True,False])))
        self.assertFalse(self.index.cache.data)
        self.store.console_owner = 'B'
        self.assertFalse(self.result())
        self.store.console_owner = 'A'
        self.store.article_candidates = SimpleNamespace(owner='A')
        self.assertFalse(self.result())

    def test_row_recheck_works_without_epoch(self):
        self.index.view_only = True
        self.store.stamp = None
        before = self.result()
        self.assertEqual(len(before), 3)
        self.store.rows.append(self.store.rows[1])
        self.assertFalse(self.result())
        self.store.rows.pop()
        self.store.rows[2] = (13, '別の見出し', '桜が咲きました。')
        self.assertFalse(self.result())
        self.store.rows.pop(2)
        self.assertFalse(self.result())

    def test_scope_order_preserves_original_data(self):
        def article(title):
            return dr.entry('配信で読み上げた記事', title + '。語句が一致')
        first = article('第一の見出し')
        script = dr.entry('準備済み原稿・放送未確認', '番組の資料')
        old = [(9, 13, first), (8, 12, script), (7, 11, article('別の見出し')), (6, 10, article('山の積雪'))]
        after = self.result(old)
        self.assertEqual(after[:2], [first, script])
        self.assertIn('給食', after[2]['text'])
        self.assertEqual(len(after), 5)
        self.assertTrue(all(row[-1] in after for row in old))
        self.assertEqual(after[2]['jst'], dr.at(13))

    def test_redis_candidate_ids_only(self):
        expected = self.result()
        cache = self.index.cache
        key, value = next(iter(cache.data.items()))
        self.assertEqual(len(value), 46)
        self.assertNotIn('昼食', key)
        self.assertNotIn('給食'.encode(), value)
        self.index._recent.clear()
        self.assertEqual(self.result(), expected)
        self.assertEqual(self.index.stats['redis_hit'], 1)
        cache.data[key] = bytes(46)
        self.assertEqual(self.result(), expected)
        self.assertEqual(self.index.stats['invalid_cache'], 1)
        self.assertEqual(len(self.model.queries), 2)
        with patch.object(sem.time, 'monotonic', return_value=1e12):
            self.assertEqual(self.result(), expected)
        self.assertEqual(len(self.model.queries), 3)

    def test_no_redis_or_missing_view(self):
        self.index.cache = None
        no_cache = self.result()
        self.assertEqual(len(no_cache), 3)
        self.assertEqual(self.result(), no_cache)
        self.assertEqual(self.index.stats['memory_hit'], 1)
        kept = dr.entry('準備済み原稿・放送未確認', '確認済み資料')
        with patch.object(self.store, 'execute', side_effect=sqlite3.OperationalError()):
            self.assertEqual(self.result([(1, 2, kept)]), [kept])


@unittest.skipUnless(importlib.util.find_spec('numpy'), 'requires numpy')
class WindowUpdates(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from ravora.article_lookup import WindowHints
        self.store = Store()
        self.store._active_audio = Mock(return_value=True)
        self.store.article_candidates.view_only = True
        self.model = Model()
        with patch.object(sem, '_Encoder', return_value=self.model):
            self.assertTrue(sem.attach(self.store, None, view_only=True))
        self.index = self.store.article_candidates.semantic
        self.hints = WindowHints(self.store, 'key', 'session', lambda:True, {})

    async def test_before_tick_then_same_position_full_draft(self):
        # 認識更新を待たせず先読み。同じ時点の全文で主題の変更を検出する。
        self.hints.observe('積雪のニュース', 50, 50)
        await self.hints.task
        self.hints.observe('積雪じゃなくて昼食代のニュース', 50, 50, full=True)
        await self.hints.task
        self.hints.observe('積雪のニュース', 50, 50)
        await self.hints.task
        self.assertEqual(self.model.queries, ['積雪', '昼食代'])
        self.assertEqual(self.hints.stats['ready'], 2)
        items = []
        self.index.supplement(self.store, '積雪じゃなくて昼食代のニュースを教えて', None, items)
        self.assertEqual(self.index.stats['memory_hit'], 1)
        self.assertIn('給食', items[0][2]['text'])

    async def test_empty_full_draft_cancels_pending_short_window(self):
        self.hints.observe('積雪のニュース', 50, 50)
        self.hints.observe('', 50, 50, full=True)
        await self.hints.task
        self.assertIsNone(self.hints.pending)
        self.assertFalse(self.model.queries)
        self.assertFalse(self.hints.stats['ready'])
        self.hints.observe('昼食代のニュース', 70, 70)
        await self.hints.task
        self.assertEqual(self.model.queries, ['昼食代'])

    async def test_empty_update_drops_inflight_result_even_if_worker_returns_ready(self):
        entered, release = threading.Event(), threading.Event()

        def search(*args):
            entered.set()
            release.wait(3)
            return True

        with patch.object(self.hints, '_search', search):
            self.hints.observe('積雪のニュース', 50, 50)
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                self.hints.observe(' ', 100, 100)
            finally:
                release.set()
            await self.hints.task
        self.assertIsNone(self.hints.condition)
        self.assertEqual(self.hints.stats['superseded'], 1)
        self.assertFalse(self.hints.stats['ready'])

    async def test_obsolete_audio_and_protected_preview(self):
        self.store._active_audio.return_value = False
        self.hints.observe('積雪のニュース', 77, 77)
        await self.hints.task
        self.store._active_audio.return_value = True
        self.hints.observe('コメントにあったニュース', 100, 100)
        self.assertTrue(self.hints.blocked)
        self.assertFalse(self.model.queries)
        self.assertFalse(self.index.cache.data)


@unittest.skipUnless(importlib.util.find_spec('numpy'), 'requires numpy')
class UnconfirmedScripts(unittest.TestCase):
    def setUp(self):
        self.store = Store()
        self.store.rows = [(22, '見出しのみ', '')]
        self.scripts = [(23, '給食の無償化', '市報', ['四月から給食費が無料です。'], True),
                        (23, '危険な資料', '市報', ['コメントを紹介'], False)]
        original = self.store.execute
        def execute(sql, params=()):
            if sql.startswith(sem._SCRIPTS):
                return Mock(fetchall=lambda: self.scripts)
            return original(sql, params)
        self.store.execute = execute
        from ravora.owner_pipeline import articles
        with patch.object(sem, '_Encoder', return_value=Model()):
            self.assertTrue(articles(self.store, None, view_only=True))
        self.index = self.store.article_candidates.semantic

    def lookup(self, query='昼食代のニュース', span=None):
        items = []
        self.index.supplement(self.store, query, span, items)
        return [row[2] for row in items]

    def with_windows(self, stamp):
        original = self.store.execute
        self.stamp = stamp

        def execute(sql, params=()):
            if sql == sem._SCRIPT_WINDOW:
                return Mock(fetchone=lambda: self.stamp)
            return original(sql, params)

        self.store.execute = execute
        with patch.object(sem, '_Encoder', return_value=Model()):
            attached = sem.attach(self.store, None)
        self.index = self.store.article_candidates.semantic
        return attached

    def test_article_or_script_generation_change_invalidates_cached_ranking(self):
        self.assertTrue(self.with_windows((1, 11, 50, 9)))
        self.stamp = (1, 12, 50, 9)
        self.assertTrue(self.lookup())
        for stamp in (None, (2, 12, 50, 9), (1, 12, 50, 10), (1, 50, None, 9)):
            with self.subTest(stamp=stamp):
                self.stamp = stamp
                self.assertFalse(self.lookup())
        self.assertEqual(self.index.stats['stale'], 4)

    def test_new_article_between_article_check_and_script_prepare_aborts_fallback(self):
        self.assertFalse(self.with_windows((2, 11, 50, 9)))

    def test_uses_script_as_separate_source_only(self):
        self.assertEqual(self.index.stats['scripts'], 1)
        self.assertEqual(self.lookup()[0]['source'], '準備済み特集原稿・放送未確認')
        self.assertIn('四月から', self.lookup()[0]['text'])
        self.assertFalse(self.lookup('放送した昼食代のニュース'))
        self.assertFalse(self.lookup(span=(1, 23)))
        self.assertFalse(self.lookup('ひとつ前の記事'))

    def test_recheck_selected_script_without_substituting_same_slot(self):
        self.assertTrue(self.lookup())
        self.scripts[0] = (*self.scripts[0][:3], ['五月から給食費が無料です。'], True)
        self.assertFalse(self.lookup())
        self.scripts.clear()
        self.assertFalse(self.lookup())

    def test_reject_ambiguous_duplicate_or_different_feature(self):
        self.scripts.append(self.scripts[0])
        self.assertFalse(self.lookup())
        self.scripts.pop()
        self.scripts[0] = (*self.scripts[0][:4], False)
        self.assertFalse(self.lookup())
