import datetime as dt
from pathlib import Path
import sqlite3
import tempfile
import threading
import types
import unittest
from importlib.util import find_spec
from unittest.mock import patch

if find_spec('requests') is None or find_spec('websocket') is None:
    raise unittest.SkipTest('youtube-live extra required')


from ravora.comments import Comment, CommentInbox
from ravora.conversation import MemoryStore
from ravora.twitch_chat import DELETE, MESSAGE, TwitchReader
from ravora.twitch_intake import Deletion, attach_intake
from ravora.twitch_moderation import suppress
from ravora import twitch_language_hint


class CommittedIntakeTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.now = 1_800_000_000.0
        self.store = MemoryStore(folder / 'chat.db')
        self.inbox = CommentInbox(self.store, capacity=20, clock=lambda: self.now)
        self.reader = TwitchReader(self.inbox, folder/'grant', config=folder/'cfg', irc_token_path=folder/'irc')
        self.program = types.SimpleNamespace(next_check=999, pipeline=types.SimpleNamespace())

    def attach(self):
        self.assertTrue(attach_intake(self.program, self.reader))
        self.intake = self.reader.intake
        self.addCleanup(self.intake.close)

    def send(self, mid, *, delete=False, irc=False, text='How are you?', author=None):
        send = self.reader.irc.notify if irc else self.reader._notification
        published = dt.datetime.fromtimestamp(self.now, dt.timezone.utc).isoformat()
        send({'subscription_type': DELETE if delete else MESSAGE, 'message_timestamp': published},
             {'event': {'broadcaster_user_id':'42', 'chatter_user_id':author or 'v'+mid, 'chatter_user_name':'Guest',
                        'message_id':mid, 'message':{'text':text}}}, '42')

    def rows(self):
        with self.store.connect() as db:
            return db.execute('SELECT message_id,status,received,text FROM comment_inbox ORDER BY rowid').fetchall()

    def test_moderated_burst_uses_background_bulk_queries_and_does_not_wake_for_muted_chat(self):
        self.inbox.twitch_moderation = suppress
        self.inbox.scope = 'cloud'
        self.attach()
        # The worker cannot acquire the inbox lock yet. Both transports can still enqueue.
        with self.reader.event_lock:
            for mid in 'ABCDEFG':
                self.send(mid, author='100', text=mid)
            self.send('G', author='100', text='G', irc=True)
        self.intake.close()
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT state FROM twitch_moderation_incidents').fetchone(), ('ready',))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM comment_inbox WHERE reason='twitch_flood'").fetchone(), (3,))
        self.assertEqual(self.reader.counts['duplicate'], 1)
        self.assertIsNone(self.inbox.take())
        revision = self.inbox.display_revision
        self.reader = TwitchReader(self.inbox, self.reader.token_path)
        original = self.store.connect
        traces, writers = [], []
        def traced():
            writers.append(threading.current_thread().name)
            conn = original()
            conn.db.set_trace_callback(traces.append)
            return conn
        with patch.object(self.store, 'connect', traced):
            self.attach()
            with self.intake.changed:
                for n in range(8):
                    self.send('muted'+str(n), author='100')
            self.intake.close()
        self.assertFalse(self.intake.failed)
        self.assertEqual(writers, ['twitch-inbox'])
        self.assertEqual(self.reader.counts['dropped'], 8)
        self.assertFalse(self.intake.committed.is_set())
        self.assertEqual(self.inbox.display_revision, revision)
        self.assertEqual(sum('FROM source_events s' in q for q in traces), 1)
        self.assertEqual(sum('twitch_moderation_blocks' in q for q in traces), 1)
        self.assertFalse(any('CROSS JOIN comment_inbox' in q for q in traces))
        # SQLite repeats the parent SQL in traces for triggers.
        self.assertEqual(len({q for q in traces if 'INSERT INTO comment_inbox' in q}), 1)
        self.assertEqual(len({q for q in traces if 'INSERT OR IGNORE INTO source_events' in q}), 1)
        self.assertEqual(len(self.rows()), 15)

    def test_batch_rechecks_deletions_expiry_and_new_operator_blocks(self):
        self.inbox.twitch_moderation = suppress
        self.attach()
        writer = self.enterContext(self.store.connect())
        def post(mid, author='100', text='a'):
            return (self.now, Comment('twitch', '42', mid, author, 'Guest', text, self.now))
        self.intake._persist(writer, [post(str(n)) for n in range(4)] +
                             [(self.now, Deletion('42','0')), post('four'), post('five'), post('normal','200','Hi')])
        self.assertEqual([r[1] for r in self.rows()][-3:], ['cancelled','dropped','queued'])
        self.assertEqual(self.inbox.take()['comment'], 'Hi')
        self.now += 60
        self.intake._persist(writer, [post('next', text='Hi again')])
        self.assertEqual(self.rows()[-1][1], 'queued')
        with self.store.connect() as db:
            db.execute("""INSERT INTO twitch_moderation_blocks SELECT channel,viewer,id,?
                FROM twitch_moderation_incidents""", (self.now,))
        revision = self.inbox.display_revision
        self.intake._persist(writer, [post('blocked-only')])
        self.assertEqual(self.inbox.display_revision, revision)
        self.intake._persist(writer, [post('blocked'), post('elsewhere','300')])
        self.assertEqual([r[1] for r in self.rows()][-2:], ['dropped','queued'])
        with self.store.connect() as db:
            db.execute('DELETE FROM twitch_moderation_blocks')
        self.intake._persist(writer, [post('unblocked', text='A new topic')])
        self.assertEqual(self.rows()[-1][1], 'queued')

    def test_batch_retry_does_not_double_charge_the_rate_window(self):
        self.inbox.twitch_moderation = suppress
        base = self.inbox._put
        once = [True]
        def busy(db, event, **kw):
            status = base(db, event, **kw)
            if event.message_id == 'last' and once:
                once.pop()
                exc = sqlite3.OperationalError('busy')
                exc.sqlite_errorcode = sqlite3.SQLITE_BUSY
                raise exc
            return status
        self.inbox._put = busy
        self.attach()
        with self.intake.changed:
            for mid in ['1','2','3','4','5','6','7','last','9','10','11']:
                self.send(mid, author='101', text='Question '+mid)
        self.intake.close()
        self.assertFalse(self.intake.failed)
        self.assertEqual((self.reader.counts['queued'], self.reader.counts['dropped']), (8, 3))
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT state FROM twitch_moderation_incidents').fetchall(), [('ready',)])
            self.assertEqual(db.execute('SELECT COUNT(*) FROM source_events').fetchone(), (11,))

    def test_arrival_batch_order_deletion_and_durable_wake(self):
        entered, release = threading.Event(), threading.Event()
        base = self.inbox._put
        def delayed(db, event, **kw):
            if event.message_id == 'first':
                entered.set()
                if not release.wait(5):
                    raise TimeoutError()
            return base(db,event,**kw)
        self.inbox._put = delayed
        callback = []
        self.reader.on_removed = lambda: callback.append(self.rows())
        self.attach()
        self.addCleanup(release.set)
        self.send('first')
        self.assertTrue(entered.wait(3))
        self.send('v0')
        self.send('v0',irc=True)
        self.send('later',delete=True)
        self.send('later',irc=True)
        self.send('v0',delete=True,irc=True)
        for i in range(9):
            self.send('m'+str(i))
        self.assertEqual(self.rows(), [])
        self.intake.wake_idle(self.program)
        self.assertEqual(self.program.next_check,999)
        self.now += 2
        release.set()
        self.intake.close()
        rows = self.rows()
        self.assertEqual([r[0] for r in rows],['first','v0']+['m'+str(i) for i in range(9)])
        self.assertTrue(all(r[2] == self.now - 2 for r in rows))
        self.assertEqual(rows[1][1::2],('removed',''))
        self.assertEqual(callback[0][1][1], 'removed')
        self.assertEqual(self.reader.counts['intake_commits'], 3)
        self.assertEqual(self.reader.counts['intake_batched_commits'], 2)
        self.assertEqual(self.reader.counts['duplicate'],1)
        self.assertEqual(self.reader.counts['removed'],2)
        self.intake.wake_idle(self.program)
        self.assertEqual(self.program.next_check,0)
        self.program.next_check=123
        self.intake.wake_idle(self.program)
        self.assertEqual(self.program.next_check,123)

    def test_delayed_event_expires_without_a_wake(self):
        self.attach()
        with self.reader.event_lock:
            self.send('expired')
            self.now += 46
        self.intake.close()
        self.assertEqual(self.rows()[0][1],'expired')
        self.assertFalse(self.intake.committed.is_set())

    def test_failure_rolls_back_without_an_admission_or_wake(self):
        base=self.inbox._put
        def fail(db,event,**kw):
            base(db,event,**kw)
            raise sqlite3.IntegrityError('fixture')
        self.inbox._put=fail
        self.attach()
        with self.assertLogs('ravora.twitch_intake',level='ERROR'):
            self.send('bad')
            self.intake.close()
        self.assertFalse(self.intake.committed.is_set())
        self.assertEqual(self.rows(),[])
        self.assertEqual(self.reader.counts['intake_failed_or_unconfirmed'],1)
        self.assertEqual(self.reader.code,'TWITCH_CHAT_DB_ERROR')
        with self.assertRaises(sqlite3.OperationalError):
            self.send('another')

    def test_callback_failure_cannot_retry_committed_deletion(self):
        self.attach()
        def fail():
            exc=sqlite3.OperationalError('fixture_callback_busy')
            exc.sqlite_errorcode=sqlite3.SQLITE_BUSY
            raise exc
        self.reader.on_removed=fail
        with self.assertLogs('ravora.twitch_intake',level='ERROR'):
            self.send('deleted',delete=True)
            self.intake.close()
        self.assertEqual(self.reader.counts['intake_commits'],1)
        self.assertEqual(self.reader.counts['removed'],1)
        self.assertEqual(self.reader.counts['intake_failed_or_unconfirmed'],0)
        self.assertTrue(self.intake.failed)

    def test_early_language_result_is_reused_with_uncertain_fallback(self):
        self.attach()
        for mid,text,expected in [('en','How is your intake test?', 'en'),('ja','こんにちは、テストです。','ja'),
                                  ('mixed','Kanon 123?',None)]:
            self.send(mid,text=text)
            with patch.object(twitch_language_hint,'clear_reply_language',side_effect=AssertionError('recomputed')):
                self.assertEqual(twitch_language_hint.reply_language(text),expected)
        self.assertEqual(twitch_language_hint.reply_language('Where are you going today?'),'en')

    def test_locked_transaction_retries_then_publishes_once(self):
        calls=[]
        base=self.inbox._put
        def busy_once(db,event,**kw):
            result=base(db,event,**kw)
            calls.append(result)
            if len(calls)==1:
                exc=sqlite3.OperationalError('fixture_busy')
                exc.sqlite_errorcode=sqlite3.SQLITE_BUSY
                raise exc
            return result
        self.inbox._put=busy_once
        self.attach()
        self.send('retry')
        self.intake.close()
        self.assertEqual(calls,['queued','queued'])
        self.assertEqual(self.reader.counts['intake_commits'],1)
        self.assertEqual(self.reader.counts['queued'],1)
        self.assertTrue(self.intake.committed.is_set())

    def test_full_queue_applies_backpressure_and_shutdown_drains_every_event(self):
        entered, release, attempting, completed = (threading.Event() for _ in range(4))
        base=self.inbox._put
        def pause(db,event,**kw):
            if event.message_id=='head':
                entered.set()
                if not release.wait(5):
                    raise TimeoutError()
            return base(db,event,**kw)
        self.inbox._put=pause
        self.attach()
        self.addCleanup(release.set)
        self.send('head')
        self.assertTrue(entered.wait(2))
        for i in range(64):
            self.send('head',irc=True)
        def extra():
            attempting.set()
            self.send('head',irc=True)
            completed.set()
        producer=threading.Thread(target=extra,daemon=True)
        producer.start()
        self.assertTrue(attempting.wait(2))
        self.assertFalse(completed.wait(.03))
        release.set()
        self.assertTrue(completed.wait(4))
        producer.join(1)
        self.intake.close()
        self.assertEqual(self.reader.counts['queued'],1)
        self.assertEqual(self.reader.counts['duplicate'],65)
        self.assertEqual(len(self.rows()),1)
