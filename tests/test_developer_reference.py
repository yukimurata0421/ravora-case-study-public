"""Private, speaker-bound conversation lookup with synthetic inputs only."""

import tempfile
import time
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from ravora.comments import Comment, CommentInbox
from ravora.context_prompt import context_text
from ravora.developer_identity import viewer_key
from ravora.developer_profile import console_store
from ravora.developer_reference import JST, date_span, keywords, safe
from ravora.ray_memory import CharacterMemory
from ravora.settings import ProviderSettings


def bind(store, text, speaker='developer', author='example-owner'):
    inbox = CommentInbox(store, scope='cloud')
    comment = Comment(speaker, inbox.session, uuid4().hex, author, 'Test', text, time.time())
    turn = uuid4().hex
    if inbox.put(comment) != 'queued' or not inbox.bind(inbox.take()['receipt'], turn):
        raise AssertionError('synthetic conversation not bound')
    store.start(turn, 'cloud:' + comment.viewer, text, developer_id='example-owner')
    return inbox, comment, turn


def lookup(store, text, **limits):
    inbox, comment, turn = bind(store, text)
    with closing(inbox):
        return store.recall_context(
            comment.viewer, text, scope='cloud', developer_id='example-owner', turn_id=turn, **limits
        )


class OwnerReferenceTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.s = ProviderSettings(
            developer_id='example-owner', mode='cloud', memory_enabled=True, context_enabled=True
        )
        self.store = console_store(Path(temp) / 'conversation.sqlite3', self.s, 'cloud')
        self.viewer = viewer_key('developer', self.s.developer_id)

    def completed(self, text, reply, platform='developer', author='example-owner', **options):
        inbox, comment, turn = bind(self.store, text, platform, author)
        with closing(inbox):
            self.store.finish(turn, reply, 'completed', {})
            self.assertTrue(
                self.store.played(
                    turn,
                    scope='cloud',
                    relationship_enabled=False,
                    developer_id=self.s.developer_id,
                    **options,
                )
            )
            inbox.finish(comment.receipt, 'played')
        return turn, comment.receipt

    def test_never_include_viewers_or_their_replies_even_by_topic(self):
        for source in ('twitch', 'youtube', 'live-host', 'developer-local', 'developer-mock', 'developer'):
            self.completed('植物園で合成秘密を話した。', '合成返信の花があったね。', source, 'unrelated')
        self.completed('前に植物園でハスを見たよ。', '葉は丸かったね。')
        answer = context_text(lookup(self.store, '植物園で何を見たか覚えてる？'))
        self.assertIn('ハス', answer)
        self.assertNotIn('合成秘密', answer)
        self.assertNotIn('合成返信', answer)
        self.assertNotIn('ハス', context_text(lookup(self.store, '植物園のコメント投稿者は誰？')))

    def test_only_valid_active_exact_turn(self):
        self.completed('植物園のライラックだよ。', '香りがいいね。')
        text = '前の植物園の話は？'
        inbox, comment, turn = bind(self.store, text)
        with closing(inbox):

            def read(viewer, query=text):
                return self.store.recall_context(
                    viewer, query, scope='cloud', developer_id=self.s.developer_id, turn_id=turn
                )

            self.assertTrue(read(self.viewer))
            self.assertFalse(read(self.viewer, text + 'x'))
            self.assertFalse(read(viewer_key('developer', 'someone-else')))
            self.assertFalse(read(viewer_key('twitch', self.s.developer_id)))
            with self.store.connect() as db:
                self.store.remove_source(db, comment.receipt, time.time())
            self.assertFalse(read(self.viewer))

    def test_legacy_owner_reply_based_on_viewer_material_does_not_return(self):
        origin, receipt = self.completed('合成素材。', '受け取ったよ。', 'twitch', 'other')
        mixed, _ = self.completed('植物園の話だよ。', '混在した返答。', memory_enabled=True)
        with self.store.connect() as db:
            db.execute(
                """INSERT INTO context_retrievals(turn_id,context_id,tier,source_turn_id,source_event_id,
                position,context_chars,context_prepared,selected_at) VALUES(?, 'outer', 3, ?, ?, 0, 8, 1, ?)""",
                (mixed, origin, receipt, time.time()),
            )
        self.assertEqual(self.store.history('cloud:' + self.viewer), [])
        self.assertNotIn('混在', context_text(lookup(self.store, '前に植物園のことを話したよね？')))
        self.assertIsNone(self.store.claim_memory_job('cloud'))

    def test_deleted_expired_unplayed_and_refused_turns(self):
        _, deleted = self.completed('植物園のシダ。', '第一候補だね。')
        _, expired = self.completed('植物園のサクラ。', '第二候補だね。')
        self.completed('オフレコで、植物園のスミレ。', '第三候補だね。')
        with self.store.connect() as db:
            self.store.remove_source(db, deleted, time.time())
            db.execute('UPDATE source_events SET expires_at=? WHERE id=?', (time.time() - 1, expired))
        inbox, _, pending = bind(self.store, '植物園のヒマワリ。')
        with closing(inbox):
            self.store.finish(pending, '第四候補だね。', 'completed', {})
            self.assertFalse(lookup(self.store, '以前の植物園の話を覚えてる？'))

    def test_worker_cannot_claim_a_viewer_job_or_use_their_preferences(self):
        self.completed('I like red flowers.', 'Noted.', 'twitch', 'other', memory_enabled=True)
        self.assertIsNone(self.store.claim_memory_job('cloud'))
        memories = CharacterMemory(self.store, 'cloud')
        for i in range(3):
            turn, _ = self.completed(f'Do you like music number {i}?', 'I like music.', 'twitch', 'other')
        self.assertEqual(memories.promote(turn), 1)
        self.assertFalse(memories.load())
        memories.set_preference('science', 0.69)
        self.assertEqual([m['topic'] for m in memories.load()], ['science'])
        answer = context_text(lookup(self.store, 'レイの好みを教えて'))
        self.assertIn('科学', answer)
        self.assertNotIn('音楽', answer)

    def test_bound_size_and_day(self):
        for index in range(10):
            self.completed(f'植物園を散歩したよ。{index}', '風が爽やか。' * 40)
        rows = lookup(self.store, '前に植物園で話したこと', limit=3, max_chars=1200)
        self.assertTrue(rows)
        self.assertLessEqual(len(rows), 3)
        self.assertLessEqual(len(context_text(rows)), 1200)
        self.assertIn('植物園', keywords('昨日の植物園のニュース'))
        now = datetime(2026, 1, 1, 0, 3, tzinfo=JST).timestamp()
        self.assertEqual(date_span('昨日', now), date_span('12月31日', now))
        self.assertEqual(date_span('2月30日', now), (0, 0))
        self.assertFalse(safe('保存しないで'))
        self.assertFalse(safe('メールは test@example.invalid'))


class PrivateInputTests(unittest.TestCase):
    def setUp(self):
        from ravora.developer_inbox import PrivateInputs

        temp = self.enterContext(tempfile.TemporaryDirectory())
        settings = ProviderSettings(
            developer_id='example-owner', mode='cloud', memory_enabled=True, context_enabled=True
        )
        self.store = console_store(Path(temp) / 'conversation.sqlite3', settings, 'cloud')
        self.store.private_inputs = PrivateInputs(self.store.console_owner)
        self.inbox = self.enterContext(closing(self.store.private_inputs(self.store, scope='cloud')))

    def event(self, body='植物園の話を覚えてる？', speaker='developer', author='example-owner'):
        return Comment(speaker, self.inbox.session, uuid4().hex, author, 'Test', body, time.time())

    def test_source_only_queue_binds_once_and_rejects_impersonation(self):
        for platform in ('twitch', 'youtube', 'developer-mock', 'live-host', 'developer'):
            with self.assertRaisesRegex(ValueError, 'UNEXPECTED_PRIVATE_CONSOLE_SOURCE'):
                self.inbox.put(self.event(speaker=platform, author='unrelated'))
        e = self.event()
        self.assertEqual(self.inbox.put(e), 'queued')
        self.assertEqual(self.inbox.put(e), 'duplicate')
        self.assertEqual(self.inbox.take()['receipt'], e.receipt)
        self.assertTrue(self.inbox.bind(e.receipt, 'original'))
        self.assertFalse(self.inbox.bind(e.receipt, 'another'))
        self.assertTrue(self.store.start('original', 'cloud:' + e.viewer, e.text, developer_id=e.author_id))
        self.assertTrue(self.inbox.playable(e.receipt))
        with self.assertRaisesRegex(ValueError, 'UNBOUND_DEVELOPER_TURN'):
            self.store.start('another', 'cloud:' + e.viewer, e.text, developer_id=e.author_id)
        self.store.finish('original', 'ジャスミンだね。', 'completed', {})
        self.inbox.finish(e.receipt, 'generated')
        self.inbox.finish(e.receipt, 'cancelled')
        self.assertFalse(self.inbox.playable(e.receipt))
        self.assertEqual(self.inbox.summary(), {'cancelled': 1})
        with self.store.connect() as db:
            for table in ('comment_inbox', 'studio_inputs', 'chat_candidates', 'viewer_relationships'):
                self.assertEqual(db.execute('SELECT count(*) FROM ' + table).fetchone(), (0,))
            self.assertEqual(db.execute('SELECT platform FROM source_events').fetchall(), [('developer',)])

    def test_deleted_replaced_and_expired_input_cannot_be_replayed(self):
        for action in ('replace', 'delete', 'expire'):
            event = self.event()
            turn = uuid4().hex
            self.inbox.put(event)
            self.inbox.take()
            self.assertTrue(self.inbox.bind(event.receipt, turn))
            with self.store.connect() as db:
                if action == 'delete':
                    self.store.remove_source(db, event.receipt, time.time())
                elif action == 'expire':
                    db.execute('UPDATE source_events SET expires_at=0 WHERE id=?', (event.receipt,))
            text = '別の内容' if action == 'replace' else event.text
            with self.assertRaisesRegex(ValueError, 'INVALID_DEVELOPER_TURN'):
                self.store.start(turn, 'cloud:' + event.viewer, text, developer_id=event.author_id)
            self.inbox.finish(event.receipt, 'cancelled')

    def test_new_queue_cannot_resume_the_previous_turn(self):
        first = self.event()
        self.inbox.put(first)
        self.inbox.take()
        self.inbox.bind(first.receipt, 'stale')
        self.inbox.close()
        with self.assertRaisesRegex(ValueError, 'UNBOUND_DEVELOPER_TURN'):
            self.store.start('stale', 'cloud:' + first.viewer, first.text, developer_id=first.author_id)
        with closing(self.store.private_inputs(self.store, scope='cloud')) as fresh:
            self.assertIsNone(fresh.take())
            with self.assertRaisesRegex(ValueError, 'UNEXPECTED_PRIVATE_CONSOLE_SOURCE'):
                fresh.put(first)
            self.assertFalse(self.store.private_inputs.turns)
