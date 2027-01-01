"""100 msの手掛かりと、候補だけを再利用する境界。"""

from contextlib import nullcontext
import asyncio
import hmac
import json
import sqlite3
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

from ravora.article_lookup import Candidates, Condition, WindowHints, condition_for_window


class Cache:
    key = b'test'
    prefix = 'test:'

    def __init__(self):
        self.rows = {}

    def opaque(self, data):
        return hmac.digest(self.key, data.encode(), 'sha256').hex()

    def call(self, _, fn):
        return fn(self)

    def get(self, key):
        return self.rows.get(key)

    def set(self, key, value, ex):
        self.ttl = ex
        self.rows[key] = value


class Lookup:
    def __init__(self):
        self.connection = self
        self.epoch = uuid4()
        self.ids = [uuid4()]
        self.clocks = [1700000123.]
        self.calls = []

    def transaction(self):
        return nullcontext()

    def execute(self, sql, args=None):
        if not args:
            return
        self.calls.append(args)
        reused = self.epoch == args[3] and self.ids == args[4]
        result = self.epoch, reused, self.ids, self.clocks
        return type('Result', (), {'fetchone': lambda _: result})()


class CandidateTests(unittest.TestCase):
    def setUp(self):
        self.db, self.cache = Lookup(), Cache()
        self.search = Candidates('本人用', self.cache)
        self.query = Condition.of(('特集', '半導体'), (1, 3))

    def test_unordered_or_and_opaque_cache(self):
        self.assertEqual(self.search.select(self.db, self.query), self.db.clocks)
        self.search.select(self.db, Condition.of(('半導体', '特集', '半導体'), (1, 3)))
        self.assertEqual(self.search.stats['reused'], 1)
        self.assertEqual(len(self.db.calls), 2)
        self.assertEqual(len(self.cache.rows), 1)
        self.assertLessEqual(self.cache.ttl, 10)
        for text in ('半導体', '特集', '本人用', '1700000123'):
            self.assertNotIn(text.encode(), repr(self.cache.rows).encode())
        value, = self.cache.rows.values()
        self.assertEqual(len(value), 56 + 16)

    def test_scope_date_and_generation(self):
        self.search.select(self.db, self.query)
        self.search.select(self.db, Condition.of(self.query.terms, (2, 4)))
        Candidates('別の利用者', self.cache).select(self.db, self.query)
        self.assertTrue(all(row[4] is None for row in self.db.calls))
        self.db.epoch, self.db.ids, self.db.clocks = uuid4(), [], []
        self.assertEqual(self.search.select(self.db, self.query), [])
        self.assertEqual(self.search.stats['reused'], 0)
        self.assertEqual(self.search.select(self.db, self.query), [])
        self.assertEqual(self.search.stats['reused'], 1)

    def test_expired_or_modified_redis_value(self):
        with patch('ravora.article_lookup.time.monotonic', return_value=1):
            self.search.select(self.db, self.query)
        with patch('ravora.article_lookup.time.monotonic', return_value=20):
            self.search.select(self.db, self.query)
        key, = self.cache.rows
        for raw in (b'', b'\xff'*56, self.cache.rows[key][::-1], b'0'*5000):
            self.cache.rows[key] = raw
            self.search.select(self.db, self.query)
        self.assertTrue(all(x[3:] == (None, None) for x in self.db.calls))

    def test_cannot_substitute_even_a_signed_entry_for_another_query(self):
        self.search.select(self.db, self.query)
        other = Condition.of(('記事',), None)
        self.cache.rows[self.search._key(other)] = self.cache.rows[self.search._key(self.query)]
        self.search.select(self.db, other)
        self.assertEqual(self.db.calls[-1][3:], (None, None))

    def test_stale_prefetch_or_too_many_ids_does_not_publish(self):
        self.assertIsNone(self.search.select(self.db, self.query, current=lambda: False))
        self.db.ids = [uuid4() for _ in range(1000)]
        self.assertEqual(self.search.select(self.db, self.query), self.db.clocks)
        self.assertFalse(self.cache.rows)

    def test_optional_cache_and_index(self):
        self.assertEqual(Candidates('本人用').select(self.db, self.query), self.db.clocks)
        with patch.object(self.db, 'execute', side_effect=sqlite3.OperationalError()):
            self.assertIsNone(self.search.select(self.db, self.query))
        self.assertFalse(self.cache.rows)

    def test_conditions(self):
        def parse(value):
            return condition_for_window(value, 1800000000)
        for case in ('', 'あの', 'コメントのニュース', '今日の費用', '忘れて', '2月31日の記事'):
            self.assertIsNone(parse(case))
        self.assertNotEqual(parse('東京の記事'), parse('昨日の東京の記事'))
        self.assertEqual(parse('有馬記念じゃなくて東京の記事'), parse('東京の記事'))
        self.assertEqual(parse('前の記事').terms, ())


class Store:
    def __init__(self):
        self.article_candidates = Candidates('本人用', Cache())
        self.db = Lookup()
        self.active = True

    def _active_audio(self, key, session):
        return self.active and (key, session) == ('k', 'session')

    def connect(self):
        return nullcontext(self.db)


class WindowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store, self.current, self.metrics = Store(), True, {}
        self.hints = WindowHints(self.store, 'k', 'session', lambda: self.current, self.metrics)

    async def step(self, ms, text):
        self.hints.observe(text, ms, ms)
        self.hints.advance(ms)
        if self.hints.task:
            await asyncio.shield(self.hints.task)

    async def test_ticks_ignore_empty_stale_and_same(self):
        await self.step(99, '東京の記事')
        self.assertFalse(self.store.db.calls)
        await self.step(100, '東京の記事')
        await self.step(200, '東京のニュース')
        await self.step(300, '')
        await self.step(150, '大阪のニュース')
        await self.step(400, '大阪のニュース')
        self.assertEqual(self.hints.stats['ticks'], 4)
        self.assertEqual(self.hints.stats['same'], 1)
        self.assertEqual(len(self.store.db.calls), 2)
        self.assertNotIn('東京', json.dumps(self.metrics, ensure_ascii=False))

    async def test_blocked_or_cancelled(self):
        await self.step(100, '視聴者のコメントは')
        await self.step(200, '東京のニュース')
        self.assertEqual(self.hints.stats['blocked'], 1)
        self.assertFalse(self.store.db.calls)

    async def test_punctuation_update_while_completed_search_returns(self):
        entered, release = threading.Event(), threading.Event()

        def completed(*args):
            entered.set()
            release.wait(3)
            return True

        with patch.object(self.hints, '_search', side_effect=completed) as search:
            self.hints.observe('植物園の記事', 100, 100)
            self.hints.advance(100)
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                self.hints.observe('植物園の記事。', 200, 200)
                self.hints.advance(200)
            finally:
                release.set()
            await self.hints.task
            search.assert_called_once()
            self.assertEqual(self.hints.stats['same'], 1)
            await self.step(300, '東京の記事')
            self.assertEqual(search.call_count, 2)

    async def test_newest_only_one_pending(self):
        entered, release = threading.Event(), threading.Event()
        check = self.store._active_audio

        def gate(*args):
            entered.set()
            release.wait(3)
            return check(*args)

        with patch.object(self.store, '_active_audio', gate):
            try:
                self.hints.observe('東京の記事', 100, 100)
                self.hints.advance(100)
                self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                for i, word in enumerate(('札幌', '大阪', '横浜'), 2):
                    self.hints.observe(word + 'の記事', i * 100, i * 100)
                    self.hints.advance(i * 100)
            finally:
                release.set()
            await self.hints.task
        self.assertEqual(self.hints.stats['coalesced'], 2)
        self.assertEqual(self.store.db.calls[-1][0], ['横浜'])
        self.assertLessEqual(len(self.store.db.calls), 2)

    async def test_no_longer_active(self):
        self.store.active = False
        await self.step(100, '東京のニュース')
        self.current = False
        await self.step(200, '横浜のニュース')
        self.assertFalse(self.store.db.calls)
        self.assertEqual(self.hints.stats['skipped'], 1)

    async def test_auth_or_database_failure_does_not_stop_audio(self):
        with patch.object(self.store, 'connect', side_effect=sqlite3.OperationalError()):
            with self.assertLogs('ravora.article_lookup', level='WARNING'):
                await self.step(100, '東京のニュース')
        self.assertEqual(self.hints.stats['errors'], 1)
