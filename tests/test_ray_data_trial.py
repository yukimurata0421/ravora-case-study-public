"""scripts/ray_data_trial.py --verify が所有する空の一時DBでのみ実行する統合試験。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import queue
import sqlite3
import threading
import time
import unittest
from unittest.mock import patch


class _OwnerVoiceChecks:
    def test_private_program_and_owner_lookup(self):
        from ravora.context_prompt import context_text
        from ravora.developer_identity import viewer_key
        from ravora.developer_profile import PrivateConsoleMemory
        from ravora.developer_views import create_views, VIEWS
        from ravora.postgres.store import _PostgresBackend
        from test_developer_reference import bind, lookup

        class Console(_PostgresBackend, PrivateConsoleMemory):
            pass

        console = self.enterContext(closing(Console(self.db, self.path)))
        console.profile = None
        console.console_owner = viewer_key('developer', 'example-owner')
        stamp = int(time.time())
        with console.connect() as db:
            create_views(db.connection)
            for name in VIEWS:
                db.execute('SELECT * FROM ' + name + ' LIMIT 1').fetchall()
            db.execute(
                """INSERT INTO twitch_schedule_runs(scheduled_start,arm,claimed_at,result)
                       VALUES(?,?,?,?)""",
                (stamp, 'ja-19', stamp, 'finished'),
            )
            article = json.dumps(
                dict(
                    edition=dict(title='有馬記念', publisher='試験報道'),
                    sentences=['中山競馬場で開かれるレースです。'],
                )
            )
            db.execute(
                """INSERT INTO news_stories(slot,pickup,status,listed,prepared,article,bank)
                       VALUES(?,?,'ready',1,?,?,?)""",
                (stamp, 'topic', stamp, article, stamp),
            )
        inbox, comment, turn = bind(console, '植物園で花を見たよ。')
        with closing(inbox):
            console.finish(turn, 'ハスが大きいね。', 'completed', {})
            console.played(turn, scope='cloud', relationship_enabled=False, developer_id='example-owner')
            inbox.finish(comment.receipt, 'played')
        self.assertIn('ハス', context_text(lookup(console, '植物園の話を覚えてる？')))
        self.assertIn('ja-19', context_text(lookup(console, '今日の配信は？')))
        self.assertIn('中山競馬場', context_text(lookup(console, '有馬記念の原稿は？')))
        self.assertNotIn('中山競馬場', context_text(lookup(console, '有馬記念のコメントは？')))
        self.assertIn('直近60分', context_text(lookup(console, '費用は？')))

    def test_private_played_articles_use_only_verified_public_audio(self):
        from ravora.context_prompt import context_text
        from ravora.developer_identity import viewer_key
        from ravora.developer_profile import PrivateConsoleMemory
        from ravora.developer_views import create_views
        from ravora.postgres.store import _PostgresBackend
        from test_developer_reference import lookup

        class Console(_PostgresBackend, PrivateConsoleMemory):
            pass

        console = self.enterContext(closing(Console(self.db, self.path)))
        console.profile = None
        console.console_owner = viewer_key('developer', 'example-owner')
        now = int(time.time())
        with console.connect() as db:
            create_views(db.connection)
            db.execute(
                """INSERT INTO studio_sessions(session,platform,mode,sample_rate,fps,prefetch,chat_source,started)
                          VALUES('lab','twitch','cloud',48000,30,2,'disabled',?)""",
                (now - 90,),
            )
            db.execute(
                """INSERT INTO twitch_schedule_runs(scheduled_start,arm,claimed_at,result,session)
                          VALUES(?,'ja-19',?,'finished','lab')""",
                (now - 90, now - 90),
            )

            def insert(n, title, body, source='ray-initiative', status='played', expiry=3600):
                stamp, key = now - 70 + n, 'story' + str(n)
                db.execute(
                    """INSERT INTO source_events(id,platform,external_event_id,stream_id,viewer_key,text,
                           received_at,expires_at) VALUES(?,?,?,'lab','sample','非公開の入力',?,?)""",
                    (key, source, key, stamp, now + expiry),
                )
                details = json.dumps(
                    {'conversation_series': {'article': {'title': title}}, 'other': '非公開の値'}
                )
                db.execute(
                    """INSERT INTO conversation_turns(id,viewer,comment,reply,status,played,started,metrics,
                           turn_id,source_event_id,usage_session) VALUES(?,'cloud:sample','非公開の入力',
                           '未再生の原稿','completed',1,'now',?,?,?,'lab')""",
                    (key, details, key, key),
                )
                db.execute(
                    """INSERT INTO studio_inputs(receipt,session,source,viewer,published,received,status,turn_id,
                           played_at,first_sample,end_sample,first_written,last_written)
                           VALUES(?,'lab',?,'sample',?,?,?,?,?,1,100,?,?)""",
                    (key, source, stamp, stamp, status, key, stamp, stamp, stamp + 1),
                )
                db.execute(
                    """INSERT INTO studio_program_units(turn_id,session,phase,opened,clip_samples)
                            VALUES(?,'lab','discussion',?,99)""",
                    (key, stamp),
                )
                db.execute(
                    """INSERT INTO utterances(utterance_id,turn_id,chunk_index,text,duration_seconds,status,
                            created_at,playback_ack_at) VALUES(?,?,0,?,1,'playback_acknowledged',?,?)""",
                    (key, key, body, stamp, stamp + 1),
                )

            insert(1, '江戸の歴史', '期限切れ本文', expiry=-1)
            insert(2, '鉄道の話', '新幹線の試運転')
            insert(3, '植物園', '睡蓮の花')
            insert(4, '植物園', '熱帯の花')
            insert(5, '異物', '本人以外の入力への返答', source='twitch')
            insert(6, '異物', '未送出本文', status='failed')
            insert(7, '異物', '反応由来の内容')
            db.execute(
                """INSERT INTO context_retrievals(turn_id,context_id,tier,source_event_id,position,
                          context_chars,context_prepared,selected_at) VALUES('story7','old',2,'story5',0,5,1,?)""",
                (now,),
            )
            rows = db.execute('SELECT title,passage FROM ray_console_articles ORDER BY spoken').fetchall()
            self.assertEqual(
                rows,
                [
                    ('江戸の歴史', ''),
                    ('鉄道の話', '新幹線の試運転'),
                    ('植物園', '睡蓮の花'),
                    ('植物園', '熱帯の花'),
                ],
            )
        result = context_text(lookup(console, '一つ前の記事で何を話した？'))
        self.assertIn('新幹線', result)
        for forbidden in [
            '植物園',
            '睡蓮',
            '異物',
            '未再生',
            '期限切れ',
            '非公開',
            '本人以外',
            '未送出',
            '反応由来',
        ]:
            self.assertNotIn(forbidden, result)
        self.assertIn('睡蓮', context_text(lookup(console, '睡蓮の話題は覚えてる？')))


class _IndexAndBudgetChecks:
    def test_luna_indexes_use_native_catalog_and_never_repair(self):
        from ravora.llm import ledger
        from ravora.luna_program import PILOT_INDEXES
        from ravora.settings import SettingsError

        with self.store.connect() as db:
            self.assertEqual(ledger.index_state(db, PILOT_INDEXES), [])
            db.execute('ALTER INDEX luna_news_sent RENAME TO prior_luna_news_sent')
            self.assertEqual(ledger.index_state(db, PILOT_INDEXES), ['luna_news_sent'])
        with self.assertRaisesRegex(SettingsError, 'SQLITE_TRIAL_ONLY'):
            ledger.prepare_indexes(self.store, PILOT_INDEXES)
        with self.store.connect() as db:
            self.assertEqual(ledger.index_state(db, PILOT_INDEXES), ['luna_news_sent'])
            db.execute('CREATE INDEX luna_news_sent ON provider_calls(id)')
            with self.assertRaisesRegex(SettingsError, 'INDEX_MISMATCH'):
                ledger.index_state(db, PILOT_INDEXES)
            with self.assertRaisesRegex(SettingsError, 'INDEX_MISMATCH'):
                ledger.index_state(db, ['CREATE INDEX luna_turn_sent ON provider_calls(id)'])

    def test_concurrent_hour_and_day_guards(self):
        from ravora import luna_budget as budget
        from ravora.luna_transport import PROFILE
        from ravora.providers import ProviderError

        keys = [self._prepare('race-' + str(i)) for i in range(4)]
        gate = threading.Barrier(len(keys), timeout=5)
        held = PROFILE.reserve(80)

        def reserve(key):
            gate.wait()
            try:
                return budget.reserve(
                    self.store, key, 80, PROFILE.output_limit, 1, budget.Limits(held * 8, hour=held)
                )
            except ProviderError as exc:
                return str(exc)

        with ThreadPoolExecutor(max_workers=4) as workers:
            results = list(workers.map(reserve, keys))
        self.assertCountEqual(results, [held] + ['LOCAL_LUNA_HOUR_LIMIT'] * 3)
        winner = keys[results.index(held)]
        self.store.call_state(winner, 'outcome_unknown')
        next_key = keys[(results.index(held) + 1) % len(keys)]
        for limits, why in [(budget.Limits(held * 8, day=held), 'DAY'), (budget.Limits(held), 'TOTAL')]:
            with self.assertRaisesRegex(ProviderError, 'LOCAL_LUNA_' + why + '_LIMIT'):
                budget.reserve(self.store, next_key, 80, PROFILE.output_limit, 1, limits)
        with self.store.connect() as db:
            self.assertEqual(
                budget.usage(db, time.time()), dict(hour=held, day=held, total=held, reserved=held)
            )
            self.assertEqual(db.execute('SELECT sum(attempted) FROM api_usage').fetchone(), (1,))

    def test_bad_reservation_rejected_and_rolled_back(self):
        from ravora import luna_budget as budget
        from ravora.providers import ProviderError

        key = self._prepare('wrong')
        with self.assertRaises(sqlite3.OperationalError), self.store.connect() as db:
            db.execute(
                'UPDATE provider_calls SET summary=?,attempted=1 WHERE id=?',
                (json.dumps({'openai_reserved_microusd': '12'}), key),
            )
        for value in (0, -20, None):
            with self.assertRaisesRegex(ProviderError, 'INVALID_LUNA_LEDGER'), self.store.connect() as db:
                db.execute(
                    'UPDATE provider_calls SET summary=?,attempted=1 WHERE id=?',
                    (json.dumps({'openai_reserved_microusd': value}), key),
                )
                budget.usage(db, time.time())
        with self.store.connect() as db:
            self.assertEqual(budget.usage(db, time.time())['total'], 0)


class _AudienceAndSlotChecks:
    def _observations(self):
        from types import SimpleNamespace

        from ravora import studio_observations

        clock = self.enterContext(patch.object(studio_observations, 'time', wraps=time))
        clock.time.return_value = self.slot.start
        inbox = SimpleNamespace(store=self.store, session='live-audience', scope='cloud', speaker_rotation=False)
        obs = studio_observations.StudioObservations(inbox, 'twitch', True, 'twitch', sample_rate=48000, fps=30)
        self.addCleanup(obs.close, 0, 'ended')
        clock.time.return_value = self.slot.start + 30
        return obs

    def test_live_audience_binding(self):
        obs = self._observations()
        now = self.slot.start + 1
        self.assertFalse(obs.audience(now, 'offline'))
        self.assertTrue(obs.audience(now + 1, 'live', '101', 0, now))
        self.assertEqual(obs.audience_size(), 0)
        self.assertTrue(obs.audience(now + 2, 'live', '101', 3, now))
        self.assertEqual(obs.audience_size(), 3)

        def binding():
            with self.store.connect() as db:
                return db.execute(
                    'SELECT stream_id,binding_source,identity_conflict FROM studio_sessions WHERE session=?',
                    (obs.session,),
                ).fetchone()

        self.assertEqual(binding(), ('101', 'twitch_helix', 0))
        self.assertFalse(obs.audience(now + 3, 'live', '202', 5, now))
        self.assertIsNone(obs.audience_size())
        self.assertEqual(binding(), ('101', 'twitch_helix', 1))
        self.assertFalse(obs.audience(now + 4, 'live', '101', 3, now))
        self.assertEqual(binding(), ('101', 'twitch_helix', 1))
        with self.store.connect() as db:
            self.assertEqual(
                db.execute('SELECT COUNT(*),MAX(viewers) FROM studio_audience WHERE session=?', (obs.session,)).fetchone(),
                (5, 5),
            )

    def test_live_audience_rollover_requires_fresh_transport(self):
        obs = self._observations()
        start = self.slot.start
        with self.store.connect() as db:
            db.execute(
                "INSERT INTO twitch_schedule_runs VALUES(?,?,?,NULL,'claimed',NULL,?)",
                (start, self.slot.arm, start, obs.session),
            )
        first = dict(state='writing', connections_with_media=1, last_mux_age_seconds=0.1, last_tcp_ack_age_seconds=0)
        self.assertTrue(obs.audience(start + 5, 'live', '101', 2, start, transport=first))
        next_link = dict(first, connections_with_media=2, connection_media_started_at=start + 6)
        stale = dict(next_link, last_tcp_ack_age_seconds=30)
        self.assertFalse(obs.audience(start + 10, 'live', '202', 4, start + 7, transport=stale))
        self.assertIsNone(obs.audience_size())
        self.assertTrue(obs.audience(start + 15, 'live', '202', 3, start + 7, transport=next_link))
        with self.store.connect() as db:
            self.assertEqual(
                db.execute('SELECT stream_id,identity_conflict FROM studio_sessions WHERE session=?', (obs.session,)).fetchone(),
                ('202', 0),
            )
            self.assertEqual(
                db.execute('SELECT previous_id,stream_id FROM twitch_stream_rollovers WHERE session=?', (obs.session,)).fetchall(),
                [('101', '202')],
            )

    def test_preparation_slots_remain_integers(self):
        slot = self.slot.start
        with self.store.connect() as db:
            for field in ('luna_slot', 'ja_news_prep_slot', 'ja_prewrite_slot', 'feature_slot'):
                with self.subTest(field=field):
                    self.assertEqual(
                        db.execute(
                            f"SELECT json_extract(summary,'$.{field}') FROM (SELECT ? AS summary) AS item "
                            f"WHERE json_extract(summary,'$.{field}')=?",
                            (json.dumps({field: slot}), slot),
                        ).fetchone()[0],
                        slot,
                    )

    def test_feature_review_slot_and_approval(self):
        from types import SimpleNamespace

        from ravora import scheduled_budget
        from ravora.article_reading import EditionHeld
        from ravora.llm.jev import features

        slot = self.slot.start
        payload = {'questions': {'fact': {'criteria': {'clear': 'same', 'error': 'changed'}}}}
        answer = {
            'model': features.LTS,
            'answers': {
                'fact': {
                    'type': 'choice',
                    'choice': 'clear',
                    'confidence': 0.99,
                    'probabilities': {'clear': 0.99, 'error': 0.01},
                }
            },
        }
        ledger = features.Ledger(self.store, slot, lambda: True)
        request = features.digest(payload)
        with patch.object(self.store, 'scheduled_budget', True), patch.object(features, 'time', wraps=time) as clock:
            clock.time.return_value = slot - 900
            key = ledger.reserve('perspective_check', features.LTS, request, scheduled_budget.JEV_RESERVATION)
            ledger.finish(
                key, {'response_model': features.LTS, 'input_tokens': 12, 'output_tokens': 4},
                time.monotonic(), answer, 'test-receipt',
            )
        self.assertTrue(features.confirmed(self.store, slot, payload, answer))
        self.assertFalse(features.confirmed(self.store, slot + 1, payload, answer))

        bank = SimpleNamespace(store=self.store, slot=slot, perspective_judge=lambda *_: answer)
        with patch.object(features, 'audit', return_value=payload):
            with self.assertRaises(EditionHeld):
                features.check_seal(bank, None, ())
            features.seal(bank, None, ())
            features.check_seal(bank, None, ())
            with self.store.connect() as db:
                db.execute(
                    "UPDATE provider_calls SET summary=json_set(summary,'$.feature_slot',?) WHERE id=?",
                    (slot + 1, key),
                )
                self.assertIsNone(features._review(db, slot, request))
            with self.assertRaises(EditionHeld):
                features.check_seal(bank, None, ())

    def test_auxiliary_reserve_and_rollback(self):
        from ravora import scheduled_budget as budget
        from ravora.postgres.migration import check_auxiliary

        month = datetime.now(timezone(timedelta(hours=9))).strftime('%Y-%m')
        self.store.start('test', 'offline:test', 'ニュース')
        key = self.store.prepare_call('test', 'jev', 'reaction', {}, model=budget.BASELINE, mode='cloud')
        self.store.dispatch_scheduled_reaction(key)
        with self.assertRaisesRegex(ValueError, 'rollback'), self.store.connect() as db:
            db.execute('UPDATE api_usage SET input_tokens=100 WHERE id=?', (key,))
            check_auxiliary(db)
            self.assertLess(budget.auxiliary_used(db, month), budget.JEV_RESERVATION)
            raise ValueError('rollback')
        with self.store.connect() as db:
            check_auxiliary(db)
            self.assertEqual(budget.auxiliary_used(db, month), budget.JEV_RESERVATION)
        with self.assertRaisesRegex(ValueError, 'AUXILIARY_CHARGE_MISMATCH'), self.store.connect() as db:
            db.execute('DELETE FROM ray_aux_items')
            check_auxiliary(db)


class _PersistenceChecks:
    def test_migration_requires_fresh_target_and_rolls_back(self):
        import psycopg
        from ravora.postgres.migration import snapshot, import_snapshot

        with (
            psycopg.connect(**self.db.params(), autocommit=True) as admin,
            snapshot(self.base / 'seed.sqlite3') as data,
        ):
            with self.assertRaises(psycopg.errors.DuplicateSchema):
                import_snapshot(data, admin, self.db.schema)
            with (
                patch('ravora.postgres.archives.copy_archives', side_effect=ValueError('INCOMPLETE')),
                self.assertRaisesRegex(ValueError, 'INCOMPLETE'),
            ):
                import_snapshot(data, admin, 'ray_broken')
            self.assertEqual(admin.execute("SELECT to_regnamespace('ray_broken')").fetchone(), (None,))
        self.assertEqual(self.store.status()['database'], 'postgresql')

    def test_japanese_open_and_readonly(self):
        from ravora.luna_live import Settings
        from ravora.luna_budget import Limits
        from ravora.postgres.store import JapaneseProgram

        policy = Settings(self.base / 'unused', Limits(250000), True, True, True)
        program = JapaneseProgram.open(
            self.db, self.base, self.slot, policy, readonly=True, transient=self.redis
        )
        self.addCleanup(program.store.close)
        self.assertIs(program.store.window, self.redis.window)
        with self.assertRaisesRegex(sqlite3.OperationalError, 'readonly'):
            program.store.start('denied', 'offline:t', '書込禁止')
        with program.store.voice_input_connection(), program.store.connect() as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone(), (42,))
        self.assertFalse((self.base / 'conversation.sqlite3').exists())

    def test_combined_session_and_unverified_answer(self):
        from ravora.luna_live import Settings
        from ravora.luna_budget import Limits
        from ravora.postgres.store import JapaneseProgram
        from ravora.providers import ProviderError
        from test_japanese_news_bank import article
        from test_luna_slot import shape, S

        policy = Settings(self.base / 'unused', Limits(250000), True, True, True)
        with JapaneseProgram.session(self.db, self.cache, self.base, self.slot, policy) as program:
            runtime = program.store.transient
            self.assertTrue(runtime.client.ping())
            self.assertNotEqual(runtime.prefix, self.redis.prefix)
            news = program.store.news_bank(self.slot)
            request = news.ask(article(), lambda *_: dict(text='照合できない原稿。'))
            with self.assertRaisesRegex(ProviderError, 'LUNA_NEWS_CACHE_MISMATCH'):
                request('ja_news_review', '試験', dict(a='短報'), shape(text=S), 128, 0.1)
            with news.connect() as db:
                self.assertEqual(db.execute('SELECT count(*) FROM responses').fetchone(), (0,))
        self.assertTrue(runtime.closed)
        self.assertTrue(program.store.pool.closed)
        self.assertFalse((self.base / 'conversation.sqlite3').exists())

    def test_news_isolated_and_history_persistent(self):
        from ravora import ray_speech
        from ravora.llm.news import DECISIONS
        from ravora.postgres.store import Store
        from ravora.twitch_schedule import slots_on

        slot = self.slot.start
        bank = self.store.news_bank(self.slot)
        bank.record_trend_miss(slot, 'trend:A', 20, 'second')
        bank.record_trend_miss(slot, 'trend:A', 10, 'first')
        self.assertEqual(bank.trend_misses(slot), {'trend:A': 'second'})
        bank.record(slot, 'trend:A', 31, 'held', reason='sample')
        bank.record_trend_miss(slot, 'trend:A', 35, 'third')
        self.assertEqual(bank.summary(slot), {'held': 1})
        with bank.connect() as db, db:
            db.execute(DECISIONS)
            for changed in (1, 0):
                self.assertEqual(
                    db.execute(
                        """INSERT OR IGNORE INTO feature_decisions(source,slot,status)
                    VALUES(?,?,'preparing')""",
                        ('key', slot),
                    ).rowcount,
                    changed,
                )
            db.execute('INSERT OR IGNORE INTO responses VALUES(?,?,?,?)', ('rev', 'query', '{}', time.time()))
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            captured = ray_speech.freeze(db, slot, 'draft', 'topic')
        second = next(s for s in slots_on(date(2026, 12, 26)) if s.arm == 'ja-19')
        with self.store.news_bank(second).connect() as db:
            for table in ('stories', 'responses', 'feature_decisions'):
                self.assertEqual(db.execute(f'SELECT count(*) FROM {table}').fetchone(), (0,))
        with closing(Store(self.db, self.path, readonly=True)) as other:
            with other.news_bank(self.slot).connect() as db:
                self.assertEqual(db.execute('SELECT request FROM responses').fetchone(), ('query',))
                self.assertEqual(db.execute('SELECT status FROM feature_decisions').fetchone(), ('preparing',))
                self.assertEqual(ray_speech.freeze(db, slot, 'draft', 'topic'), captured)
        self.assertFalse(self.path.exists())
        self.assertFalse(list(self.base.glob(self.path.name + '.luna-news*')))

    def test_redis_order_privacy_and_cancellation(self):
        alive = threading.Event()
        active = self.redis.queue('turn-secret-one', lambda: not alive.is_set())
        self.addCleanup(active.close)
        active.put('投稿者非公開')
        active.put('発話本文非公開')
        self.assertEqual(self.redis.client.llen(active.channel), 2)
        self.assertGreater(self.redis.client.ttl(active.channel), 0)
        self.assertNotIn(b'turn-secret', self.redis.client.dump(self.redis.prefix + 'state'))
        self.assertNotIn('非公開'.encode(), self.redis.client.dump(active.channel))
        with self.assertRaises(queue.Full):
            active.put_nowait('overflow')
        self.assertEqual(active.get_nowait(), '投稿者非公開')
        self.redis.state('turn-secret-one', emotion='concerned')
        self.assertEqual(self.redis.current(), ('synthesizing', 'concerned'))
        alive.set()
        self.assertIsNone(active.get_nowait())
        self.redis.state('turn-secret-one', 'cancelled', 'neutral')
        self.assertEqual(self.redis.state('turn-secret-one', 'generated', 'joy'), 0)
        fresh = self.redis.queue('turn-next', lambda: True)
        self.addCleanup(fresh.close)
        self.assertEqual(self.redis.state('turn-secret-one', 'played', 'joy'), 0)
        self.assertEqual(self.redis.current(), ('generating', 'neutral'))
        fresh.put('続き')
        self.assertEqual(fresh.get_nowait(), '続き')
        active.close()
        self.assertEqual(self.redis.client.exists(active.channel), 0)

    def test_redis_unknown_pop_never_retries(self):
        from redis.exceptions import ConnectionError

        q = self.redis.queue('lost', lambda: True)
        self.addCleanup(q.close)
        q.put('one')
        q.put('two')
        take = self.redis.client.lpop

        def lost(key):
            take(key)
            raise ConnectionError('reply lost')

        with patch.object(self.redis.client, 'lpop', side_effect=lost) as operation:
            self.assertEqual([q.get_nowait(), q.get_nowait()], ['one', 'two'])
            self.assertEqual(operation.call_count, 1)
            self.assertTrue(q.detached)
            self.assertTrue(q.empty())
        self.assertEqual(self.redis.stats['unavailable'], 1)


class _PrivacyChecks:
    def _live_fixture(self):
        from ravora.luna_program import LunaOnlyStore
        from test_luna_full import Complete

        # 既存の日本語配信テストは開始後のネットワーク接続を全て禁止する。
        pool = self.redis.client.connection_pool
        local = [pool.get_connection() for _ in range(4)]
        for conn in local:
            pool.release(conn)
        fixture = Complete()
        self.addCleanup(fixture.doCleanups)
        with patch.object(LunaOnlyStore, 'create_trial', return_value=self.store):
            fixture.setUp()
        self.addCleanup(fixture.tearDown)
        return fixture

    def test_optout_between_prompt_and_reservation_prevents_dispatch(self):
        from ravora.reply_generation import ReplyGeneration

        fixture = self._live_fixture()
        turn = fixture.post('空の色はどんな色が好き？')

        def refuse():
            self.store.privacy_command(turn.viewer, '12345678', '!ray-off', time.time(), time.time())

        fixture.chat.before = refuse
        ReplyGeneration(turn).generate()
        self.assertFalse(fixture.lines or fixture.chat.requests)
        self.assertEqual(fixture.calls(), [('viewer_reply', 'cancelled_before_send', 0)])

    def test_real_controller_uses_queue_and_stops_cancelled_audio(self):
        from ravora.comments import Comment
        from ravora.twitch_voice import profile_live_turn
        from support import Speech, Reaction
        from test_luna_full import answer

        fixture = self._live_fixture()

        class Voice(Speech):
            local = True
            voice = '試験用'

        tests = [
            ('first', '海と山ならどっちにする？', '海がいいわ。', True),
            ('continuation', '秋の山に紅葉を見に行くなら？', '紅葉の時期がいいわね。', False),
        ]
        for key, text, response, interrupted in tests:
            fixture.clock.return_value += 15
            post = Comment('twitch', '12345678', key, '112233', 'Guest', text, time.time())
            self.assertEqual(fixture.inbox.put(post), 'queued')
            row = fixture.inbox.take()
            self.assertTrue(fixture.inbox.bind(row['receipt'], key, prefetched=True))
            profile_live_turn(fixture.app, fixture.pipe.bridge, row, 'ja')
            cancel = threading.Event()
            events = []
            voice = Voice(cancel if interrupted else None)
            controller = fixture.control
            controller.speech = voice
            controller.language_voices = dict(ja=voice, en=voice)
            controller.reaction = Reaction()
            controller.output = self.base
            controller.desk_turn = None
            controller.extension_turn = None
            fixture.chat.outputs = [answer(response)]
            metrics = controller.run(row['comment'], row['viewer'], key, events.append, cancel)
            audio = [e for e in events if e['kind'] == 'audio']
            self.assertTrue(voice.calls, [(e['kind'], e.get('code')) for e in events])
            fixture.inbox.finish(row['receipt'], 'cancelled' if interrupted else 'completed')
            if interrupted:
                self.assertTrue(cancel.is_set())
                self.assertFalse(audio)
            else:
                self.assertEqual(metrics['chunks'], 1)
                self.assertEqual(len(audio), 1)
                self.assertEqual(events[-1]['kind'], 'complete')
        self.assertGreaterEqual(self.redis.stats['dequeued'], 3)
        self.assertGreaterEqual(self.redis.stats['queued'], 3)
        self.assertEqual(self.redis.stats['unavailable'], 0)
        self.assertEqual(self.redis.current()[0], 'generated')
        self.assertFalse(list(self.redis.client.scan_iter(self.redis.prefix + 'queue:*')))
        with self.store.connect() as db:
            self.assertEqual(
                db.execute('SELECT status,played FROM conversation_turns WHERE id=?', ('first',)).fetchone(),
                ('cancelled', 0),
            )

    def test_character_expiry_only_advances_on_new_played_evidence(self):
        from ravora import ray_memory
        from ravora.comments import Comment, CommentInbox

        now = time.time()
        stamp = now
        inbox = self.enterContext(closing(CommentInbox(self.store, scope='cloud', clock=lambda: stamp)))
        memories = ray_memory.CharacterMemory(self.store, 'cloud')

        def exchange(turn, day=0, *, played=True):
            nonlocal stamp
            stamp = now + day * 86400
            text = 'Let us talk about science next time.'
            comment = Comment('twitch', 'slot', turn, 'sample', 'test', text, stamp)
            self.assertEqual(inbox.put(comment), 'queued')
            self.assertTrue(inbox.bind(inbox.take()['receipt'], turn))
            self.store.start(turn, 'cloud:' + comment.viewer, text)
            self.store.finish(turn, 'We can continue with science next time.', 'completed', {})
            if played:
                self.assertTrue(
                    self.store.played(turn, scope='cloud', memory_enabled=False, relationship_enabled=False)
                )
            inbox.finish(comment.receipt, 'played' if played else 'cancelled')

        def current():
            with self.store.connect() as db:
                return db.execute(
                    'SELECT memory_id, expires_at, status FROM character_memories WHERE kind=? AND topic=?',
                    ('goal', 'science'),
                ).fetchone()

        def promote(turn):
            # Only one contribution per topic, owner and JST day.
            with patch.object(ray_memory, 'time', wraps=time) as clock:
                clock.time.return_value = stamp
                return memories.promote(turn)

        exchange('unplayed', played=False)
        self.assertEqual(memories.promote('unplayed'), 0)
        self.assertIsNone(current())
        exchange('first')
        self.assertEqual(promote('first'), 1)
        key, expiry, status = current()
        self.assertEqual(status, 'active')
        self.assertEqual(expiry, now + 30 * 86400)

        # A replay cannot extend a deadline. A later existing deadline must survive a new turn.
        with self.store.connect() as db:
            db.execute('UPDATE character_memories SET expires_at=? WHERE memory_id=?', (now + 3600, key))
        self.assertEqual(promote('first'), 0)
        self.assertEqual(current()[1], now + 3600)
        exchange('second', 1)
        self.assertEqual(promote('second'), 1)
        self.assertEqual(current()[1], now + 31 * 86400)
        later = now + 90 * 86400
        with self.store.connect() as db:
            db.execute('UPDATE character_memories SET expires_at=? WHERE memory_id=?', (later, key))
        exchange('third', 2)
        self.assertEqual(promote('third'), 1)
        self.assertEqual(current(), (key, later, 'active'))
        with self.store.connect() as db:
            self.assertEqual(
                db.execute('SELECT MAX(expires_at) FROM character_memories WHERE memory_id=?', (key,)).fetchone(),
                (later,),
            )
        memories.delete(key)
        exchange('fourth', 3)
        self.assertEqual(promote('fourth'), 0)
        self.assertEqual(current(), (key, later, 'deleted'))

    def test_recent_is_scoped_and_checks_revocation_in_postgres(self):
        from ravora.comments import Comment, CommentInbox
        from ravora.session_window import validated

        inbox = self.enterContext(closing(CommentInbox(self.store, scope='cloud')))
        for n in range(6):
            name = str(n)
            c = Comment(
                'twitch', 'slot', name, 'sample', 'test', 'A project about pottery ' + name, time.time()
            )
            binding = {}
            self.assertEqual(inbox.put(c), 'queued')
            self.assertTrue(inbox.bind(inbox.take()['receipt'], name))
            self.store.start(name, 'cloud:' + c.viewer, c.text, window_binding=binding)
            self.store.finish(name, 'A painted cup ' + name, 'completed', {})
            if n < 5:
                self.store.played(name, scope='cloud', memory_enabled=False, relationship_enabled=False)
            inbox.finish(c.receipt, 'played' if n < 5 else 'cancelled')
            if n == 4:
                source = c
        key = binding['key']
        rows = self.store.window.previous(key, time.time())
        self.assertEqual([r.turn for r in rows], ['1', '2', '3', '4'])
        self.assertEqual(validated(self.store, key, rows), rows)
        self.assertEqual(self.store.window.previous((key[0], 'other'), time.time()), ())
        token = self.store.window._key(key)
        self.assertEqual(len(self.redis.client.get(token)), 128)
        self.assertNotIn(b'pottery', self.redis.client.dump(token))
        self.assertTrue(0 < self.redis.client.ttl(token) <= 600)
        with self.store.connect() as db:
            db.execute('UPDATE source_events SET is_deleted=1 WHERE id=?', (source.receipt,))
        self.assertEqual(validated(self.store, key, rows), ())
        with self.store.connect() as db:
            self.store.remove_source(db, source.receipt, time.time())
        self.assertEqual(self.redis.client.exists(token), 0)
        self.assertFalse(self.store.window.entries)

    def test_private_commands_are_not_archived_or_undone_by_redelivery(self):
        from ravora.comments import Comment, CommentInbox
        from ravora.llm.public import opted_in
        from ravora.twitch_privacy import preferences_path

        now = time.time()
        inbox = self.enterContext(closing(CommentInbox(self.store, scope='cloud', clock=lambda: now)))

        def post(identifier, body, age):
            return Comment('twitch', '123456', identifier, '4321', 'Guest', body, now - age)

        first = post('first', '!ray-off', 8)
        for item in (
            first,
            post('stale', '!ray-on', 9),
            post('equal', '!ray-on', 8),
            post('private', '非公開を希望します', 7),
            post('delete1', '!ray-delete', 6),
            post('delete2', '!ray-delete', 5),
        ):
            self.assertEqual(inbox.put(item), 'private')
        self.assertFalse(opted_in(self.store, first.viewer, now))
        self.assertEqual(inbox.put(post('enable', '!ray-on', 3)), 'private')
        self.assertFalse(opted_in(self.store, first.viewer, now - 3))
        self.assertTrue(opted_in(self.store, first.viewer, now - 2))
        self.assertEqual(inbox.put(post('after', '今のニュースが気になる', 1)), 'queued')
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM source_events').fetchone(), (1,))
            self.assertEqual(
                db.execute('SELECT count(*) FROM privacy_requests WHERE completed IS NULL').fetchone(), (1,)
            )
        self.assertFalse(preferences_path(self.store).exists())

    def test_conflicting_privacy_store_blocks_even_after_legacy_file_disappears(self):
        from ravora.llm.public import opted_in
        from ravora.postgres.store import Store
        from ravora.twitch_privacy import preferences_path

        now = time.time()
        legacy = preferences_path(self.store)
        self.store.privacy_command('earlier', 'channel', '!ray-on', now - 1, now)
        self.assertTrue(opted_in(self.store, 'guest', now))
        legacy.symlink_to('absent')
        with self.assertLogs('ravora.postgres.store', level='ERROR'):
            self.assertFalse(opted_in(self.store, 'guest', now))
            with self.assertRaisesRegex(ValueError, 'SEPARATE_POSTGRES_PRIVACY_REQUIRED'):
                Store(self.db, self.path)
        legacy.unlink()
        self.assertFalse(opted_in(self.store, 'another', now))
        self.assertEqual(self.store.privacy_command('guest', 'channel', '!ray-on', now, now)[0], 1)
        self.assertEqual(self.store.privacy_command('earlier', 'channel', '!ray-off', now - 2, now)[0], 1)
        self.store.privacy_command('guest', 'channel', '!ray-delete', now, now)
        with closing(Store(self.db, self.path, readonly=True)) as other:
            self.assertFalse(opted_in(other, 'guest', now + 1))
            with other.connect() as db:
                self.assertEqual(db.execute('SELECT count(*) FROM privacy_requests').fetchone(), (1,))

    def test_migration_carries_legacy_optouts_and_pending_deletions(self):
        import psycopg
        from ravora import twitch_privacy
        from ravora.llm.public import opted_in
        from ravora.postgres.archives import Archive
        from ravora.postgres.migration import snapshot, import_snapshot
        from ravora.postgres.store import Store

        now = time.time()
        original = self.base / 'legacy.twitch-privacy.sqlite3'
        twitch_privacy._update(original, 'guest', 'channel', '!ray-delete', now, now)
        twitch_privacy._update(original, 'second', 'channel', '!ray-off', now, now)
        restored = replace(self.db, schema='ray_imported_preferences')
        with (
            closing(sqlite3.connect(original.as_uri() + '?mode=ro', uri=True)) as old,
            psycopg.connect(**restored.params(), autocommit=True) as admin,
            snapshot(self.base / 'seed.sqlite3') as seed,
        ):
            old.execute('PRAGMA query_only=ON')
            counts = import_snapshot(seed, admin, restored.schema, related=(Archive('privacy', None, old),))
            self.assertEqual((counts['privacy_requests'], counts['privacy_preferences']), (1, 2))
        with closing(Store(restored, self.base / 'imported')) as store:
            for viewer in ('guest', 'second'):
                self.assertFalse(opted_in(store, viewer, now + 1))
            self.assertTrue(opted_in(store, 'other', now + 1))
            store.privacy_command('guest', 'channel', '!ray-delete', now + 1, now + 1)
            with store.connect() as db:
                self.assertEqual(
                    db.execute('SELECT requested,completed FROM privacy_requests').fetchall(), [(now, None)]
                )

    def test_nonblocking_ending_rechecks_when_inbox_is_busy(self):
        from ravora.topic_ending import _writer

        with self.store.connect() as holder:
            holder.execute('BEGIN IMMEDIATE')
            with self.assertRaises(sqlite3.OperationalError) as busy, _writer(self.store):
                self.fail('ending should not overtake admission')
            self.assertEqual(busy.exception.sqlite_errorcode, sqlite3.SQLITE_BUSY)
        with _writer(self.store) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM comment_inbox').fetchone(), (0,))
        self.assertFalse(self.path.exists())


class _SearchAndAnalyticsChecks:
    def test_long_term_memory_search_and_deletion(self):
        from ravora.comments import Comment, CommentInbox

        inbox = self.enterContext(closing(CommentInbox(self.store, scope='cloud')))
        c = Comment('twitch', 'stream', 'message', 'alice', 'sample', '陶芸の話が好きです', time.time())
        self.assertEqual(inbox.put(c), 'queued')
        key = self.store.candidate_memory(c.viewer, '陶芸が好き', [c.receipt], scope='cloud', tags=['陶芸'])
        self.store.approve_memory(key, reviewed_non_sensitive=True)

        def search(viewer):
            return [m['memory_id'] for m in self.store.search_memory(viewer, '陶芸', scope='cloud')]

        self.assertEqual(search(c.viewer), [key])
        self.assertEqual(search('other'), [])
        request = self._prepare('memory-lookup')
        for ready in (True, False):
            self.store.record_retrievals(
                'memory-lookup',
                [dict(memory_id=key)],
                context_prepared=ready,
                strategy='topic_fts',
                call_id=request if ready else None,
            )
        with self.store.connect() as db:
            self.assertEqual(
                db.execute('SELECT context_prepared,call_id FROM memory_retrievals').fetchone(), (1, request)
            )
        self.store.delete_memory(key)
        self.assertEqual(search(c.viewer), [])

    def test_semantic_answer_cannot_be_replaced_by_late_miss(self):
        key = self._prepare('semantic')
        self.store.record_semantic_retrieval(
            'semantic', '話題', [], {'reference': 'used'}, call_id=key, used=True
        )
        self.store.record_semantic_retrieval('semantic', '話題', [], None)
        with self.store.connect() as db:
            stored = db.execute(
                'SELECT call_id,decision,used_for_generation FROM semantic_retrievals'
            ).fetchone()
        self.assertEqual(stored[0], key)
        self.assertEqual(json.loads(stored[1]), {'reference': 'used'})
        self.assertEqual(stored[2], 1)

    def test_vector_reuse_and_tampering(self):
        import numpy as np
        from hashlib import sha256
        from ravora.postgres.vectors import Vectors

        first = Vectors(self.db, cache=self.redis)
        self.addCleanup(first.db.close)
        ids = [sha256(x.encode()).digest() for x in ('番組文1', '番組文2')]
        matrix = np.eye(2, 384, dtype='<f4')
        for key, v in zip(ids, matrix):
            self.assertFalse(first.contains(key))
            first.add(key, v)
        scores = first.scores(ids, first.lookup(ids), matrix[0])
        self.assertEqual(scores, [1.0, 0.0])
        second = Vectors(self.db, cache=self.redis)
        self.addCleanup(second.db.close)
        self.assertTrue(second.contains(ids[1]))
        self.assertEqual(self.redis.stats['vector_hit'], 1)
        self.redis.client.set(self.redis.prefix + 'e5:' + ids[0].hex(), bytes(384 * 4 + 32), ex=10)
        self.assertFalse(second.contains(ids[0]))
        self.assertFalse(second.lookup([ids[0]]))
        with self.assertRaisesRegex(ValueError, 'INCOMPLETE'):
            second.scores(ids, second.lookup(ids), matrix[1])

    def test_analytics_cutoff_and_absence_of_private_content(self):
        from ravora.postgres.analytics import report

        with self.store.connect() as db:
            db.execute("""INSERT INTO studio_sessions(session,platform,mode,sample_rate,fps,prefetch,
                chat_source,started,stopped) VALUES('session','twitch','cloud',48000,30,0,'twitch',1,999)""")
            db.execute(
                """INSERT INTO twitch_schedule_runs VALUES(?,'ja-19',1,999,'done',NULL,'session')""",
                (self.slot.start,),
            )
            for n in range(1, 25):
                db.execute(
                    """INSERT INTO studio_inputs(receipt,session,source,viewer,published,received,status,
                    selected,first_sample,end_sample,first_written,last_written,reason,test)
                    VALUES(?,'session','twitch','secret-user',1,1,'played',1,0,?,?,100,?,?)""",
                    (str(n), 100 if n != 21 else 0, 1 + n * 0.25, 'twitch_flood' if n == 22 else None, n > 22),
                )
        output = report(self.db)
        self.assertNotIn('secret-user', json.dumps(output))
        rows = output['twitch_ja19']
        self.assertEqual(rows['viewer_replies']['eligible'], 21)
        self.assertEqual(rows['viewer_replies']['written'], 20)
        self.assertEqual(
            rows['latencies']['receipt_to_first_written_ms'], dict(n=20, p50=2500.0, p95=4750.0, p99=5000.0)
        )
        self.assertIsNone(rows['latencies']['turn_to_text_ms']['p50'])

    def test_quality_counts_abstentions_separately(self):
        from ravora.postgres.analytics import article_quality

        labels = [(0, 0), (1, None), (None, None), (None, 1), (0, 1)]
        self.assertEqual(
            article_quality([dict(expected=a, received=b) for a, b in labels]),
            dict(
                cases=5,
                positives=3,
                correct_article=1,
                correct_abstention=1,
                missed=1,
                false_positive=1,
                wrong_article=1,
                correct=2,
            ),
        )
        with self.assertRaisesRegex(ValueError, 'INVALID_ARTICLE_LABEL'):
            article_quality([dict(expected='untrusted', received=0)])

    def test_voice_input_no_secondary_database(self):
        with self.store.voice_input_connection():
            self.store.start('one', 'offline:test', 'こんにちは')
            with self.store.connect() as db:
                self.assertEqual(db.execute('SELECT count(*) FROM conversation_turns').fetchone(), (1,))
        self.assertFalse(self.path.exists())

    def test_public_archive_routing_and_return_to_sqlite(self):
        """Carry a completed feature through both directions, including a new write."""
        import os
        import psycopg
        from ravora import database, desk_bank, japanese_news_bank
        from ravora.postgres.archives import archives
        from ravora.postgres.migration import import_snapshot, snapshot
        from ravora.postgres.rollback import export_sqlite
        from ravora.postgres.runtime import binding, close_sites

        source = self.base / 'archive-source'
        source.mkdir(mode=0o700)
        account = source / 'conversation.sqlite3'
        database.Database(account)
        world = database.MIGRATIONS / 'world_topics'
        topics = database.Database(source / 'world_topics.sqlite3', migrations=world)
        topic = (self.slot.start, 'ja', 'demo-topic')
        with topics.connect() as db:
            db.execute("INSERT INTO feature_completions VALUES (?,?,?)", topic)
        with closing(sqlite3.connect(source / 'desk_topics.sqlite3')) as db:
            db.executescript(desk_bank.SCHEMA)
        with japanese_news_bank.Bank(source / 'ja-news-bank.sqlite3').connect():
            pass
        target = replace(self.db, schema='ray_round_trip')
        with (
            psycopg.connect(**target.params(), autocommit=True) as pg,
            snapshot(account) as data,
            archives(source) as related,
        ):
            import_snapshot(data, pg, target.schema, related=related)

        active = self.base / 'new-state'
        active.mkdir(mode=0o700)
        spec = self.base / 'trial-binding.json'
        spec.write_text(json.dumps(binding(active, target, self.cache, profile=False)))
        spec.chmod(0o600)
        try:
            with patch.dict(os.environ, RAVORA_DATA_BINDING=str(spec)):
                db = database.Database(active / 'world_topics.sqlite3', migrations=world)
                with db.connect() as conn:
                    self.assertEqual(conn.execute('SELECT * FROM feature_completions').fetchone(), topic)
                    conn.execute('INSERT INTO feature_completions VALUES (?,?,?)',
                                 (self.slot.start, 'ja', 'second-topic'))
                store = database.route(active / 'conversation.sqlite3').store()
                store.start('demo-return', 'offline:fixture', 'A synthetic turn')
                with self.assertRaisesRegex(ValueError, 'PATH_MISMATCH'):
                    database.Database(account)
                self.assertFalse((active / 'conversation.sqlite3').exists())
                self.assertFalse((active / 'world_topics.sqlite3').exists())
        finally:
            close_sites()

        dest = self.base / 'return-test'
        result = export_sqlite(target, dest)
        self.assertEqual(result['unified'], 42)
        self.assertTrue((dest / 'verified.json').is_file())
        with database.Database.existing(dest / 'unified.sqlite3').connect() as conn:
            self.assertEqual(conn.execute("SELECT turn_id FROM conversation_turns").fetchall(),
                             [('demo-return',)])
        with database.Database.existing(dest / 'state/world_topics.sqlite3').connect() as conn:
            self.assertEqual(conn.execute('PRAGMA user_version').fetchone(), (3,))
            self.assertEqual(conn.execute('SELECT topic_key FROM feature_completions ORDER BY 1').fetchall(),
                             [('demo-topic',), ('second-topic',)])
        with topics.connect() as conn:
            self.assertEqual(conn.execute('SELECT * FROM feature_completions').fetchall(), [topic])
        with self.assertRaises(FileExistsError):
            export_sqlite(target, dest)


class DataTrial(
    _OwnerVoiceChecks,
    _IndexAndBudgetChecks,
    _AudienceAndSlotChecks,
    _PersistenceChecks,
    _PrivacyChecks,
    _SearchAndAnalyticsChecks,
    unittest.TestCase,
):
    target = cache = None

    @classmethod
    def setUpClass(cls):
        if cls.target is None:
            raise unittest.SkipTest('run scripts/ray_data_trial.py --verify')
        from ravora.twitch_schedule import slots_on

        cls.slot = next(s for s in slots_on(date(2026, 12, 25)) if s.arm == 'ja-19')
        cls.base = cls.target.directory.parent
        if (
            cls.base != Path.home()
            or cls.base.parent != Path('/dev/shm')
            or not cls.base.name.startswith('ray-data-')
        ):
            raise ValueError('NOT_A_TRIAL')
        cls.seq = 0

    def setUp(self):
        import psycopg
        from ravora.postgres.migration import snapshot, import_snapshot
        from ravora.postgres.store import Store
        from ravora.postgres.transient import Runtime

        cls = type(self)
        cls.seq += 1
        self.db = replace(self.target, schema=f'ray_checks_{cls.seq}')
        self.path = self.base / f'app_{cls.seq}.sqlite3'
        with (
            psycopg.connect(**self.db.params(), autocommit=True) as admin,
            snapshot(self.base / 'seed.sqlite3') as data,
        ):
            import_snapshot(data, admin, self.db.schema)
        self.redis = self.enterContext(closing(Runtime(self.cache)))
        self.store = self.enterContext(closing(Store(self.db, self.path, transient=self.redis)))

    def _prepare(self, turn):
        from ravora.luna_transport import PROFILE

        self.store.start(turn, 'offline:test', '合成した入力')
        return self.store.prepare_call(
            turn,
            'openai',
            'stream_generate',
            dict(service_tier=PROFILE.tier, effort=PROFILE.effort, route='ws', purpose='viewer_reply'),
            model=PROFILE.model,
            mode='cloud',
        )
