from dataclasses import replace
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from uuid import uuid4

from ravora.comments import Comment, CommentInbox
from ravora.conversation import MemoryStore, SpeechController
from ravora.profile_review import Item, ProfileReview
from ravora.providers import GeminiText
from ravora.settings import ProviderSettings
from ravora.studio_operator import bind_turn
from support import HTTP, Reaction, Speech


class ProfileReviewTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.review = ProfileReview(self.root, 'owner')
        self.review.initialize()
        self.seed = [
            Item('01-01', '好み', '飲み物', 'FACT', 'private-fixture-01'),
            Item('01-02', '好み', '飲み物', 'INFERRED', 'private-fixture-02'),
            Item('01-03', '好み', '飲み物', 'UNCONFIRMED', 'private-fixture-03'),
            Item('02-01', '遊び', '飲み物', 'UNCONFIRMED', 'private-fixture-04', 'joke'),
            Item('03-01', '扱い', '', 'RULE', 'private-fixture-05', 'guidance'),
        ]
        self.review.add(self.seed)

    def test_pending_owner_only_and_atomic_conflict(self):
        self.assertEqual(self.review.status()['scopes'], dict(PENDING=5, PRIVATE=0, PUBLIC=0, COHOST=0))
        self.assertNotIn('private-fixture', str(self.review.status()))
        self.assertEqual(self.review.candidates('COHOST'), [])
        self.assertEqual(self.review.candidates('PUBLIC'), [])
        other = ProfileReview(self.root, 'someone-else')
        self.assertEqual(other.status()['total'], 0)
        self.assertEqual(other.section(1), [])
        with self.assertRaises(ValueError):
            other.decide('01-01', 'PUBLIC')
        self.review.decide('01-01', 'PRIVATE')
        self.review.add(self.seed)
        with self.assertRaisesRegex(ValueError, 'CONFLICTING'):
            self.review.add([replace(self.seed[0], key='01-04'), replace(self.seed[0], text='changed')])
        self.assertEqual(self.review.status()['total'], 5)
        self.assertEqual(self.review.section(1)[0], (self.seed[0], 'PRIVATE'))
        self.assertEqual(self.review.candidates('COHOST'), [])

    def test_scope_is_not_confirmation_or_permission_to_tease(self):
        for item in self.seed:
            self.review.decide(item.key, 'COHOST')
        self.assertEqual(self.review.candidates('PUBLIC'), [])
        self.assertEqual(self.review.candidates('COHOST'), [('01-01', 'FACT'), ('01-02', 'INFERRED')])
        self.review.decide('01-01', 'PUBLIC')
        self.assertEqual(self.review.candidates('PUBLIC'), [('01-01', 'FACT')])
        self.review.decide('01-01', 'PENDING')
        self.assertEqual(self.review.candidates('COHOST'), [('01-02', 'INFERRED')])
        with self.assertRaises(ValueError):
            self.review.decide('01-02', 'everyone')

    def test_impressions_retain_disagreement_and_never_replace_declarations(self):
        self.assertEqual(self.review.status()['impressions'], 0)
        self.review.record_impression('飲み物', '温かい物が好きそう', evidence='紅茶を選んだ', confidence=.6)
        self.review.record_impression('飲み物', '季節にもよるかも', evidence='紅茶を選んだ',
                                      counterevidence='夏は冷たいお茶を選んだ', confidence=.3)
        with self.assertRaises(ValueError):
            self.review.record_impression('飲み物', '違うかも', evidence='', confidence=.2)
        with self.review._connect() as db:
            rows = db.execute('''SELECT revision,confidence,scope,counterevidence,formed_at,updated_at
                                 FROM impressions ORDER BY revision''').fetchall()
        self.assertEqual([r[:4] for r in rows], [(1, .6, 'PENDING', ''), (2, .3, 'PENDING', '夏は冷たいお茶を選んだ')])
        self.assertEqual(rows[0][4], rows[1][4])
        self.assertGreaterEqual(rows[1][5], rows[0][5])
        self.assertEqual(self.review.status()['impressions'], 1)
        self.assertEqual(self.review.section(1)[0], (self.seed[0], 'PENDING'))

    def test_only_private_storage(self):
        self.assertEqual(self.review.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.review.path.parent.stat().st_mode & 0o777, 0o700)
        with self.assertRaises(FileExistsError):
            self.review.initialize()
        self.review.path.chmod(0o644)
        with self.assertRaisesRegex(ValueError, 'PRIVATE_REVIEW'):
            self.review.status()
        alias = self.root / 'alias'
        alias.mkdir()
        (alias / 'developer-profile').symlink_to(self.review.path.parent)
        with self.assertRaisesRegex(ValueError, 'PRIVATE_REVIEW'):
            ProfileReview(alias, 'owner').status()

    def test_review_never_enters_private_or_studio_requests(self):
        settings = ProviderSettings(developer_id='owner', mode='cloud', api_enabled=True, stt_api_enabled=True,
                                    memory_extractor='local_rules', language='ja-JP', character_enabled=False,
                                    gemini_key='fixture', jev_key='fixture', tts_key='fixture')
        path = self.root / 'conversation.sqlite3'
        store = MemoryStore(path)
        self.review.decide('01-02', 'PRIVATE')
        self.review.decide('01-03', 'COHOST')
        self.review.record_impression('飲み物', 'private-fixture-impression', evidence='紅茶', confidence=.2)
        for platform, author in [('developer','owner'), ('live-host','host'), ('twitch','guest')]:
            with self.subTest(platform=platform):
                inbox = CommentInbox(store, scope='cloud')
                question = '僕の飲み物の好みは？'
                msg = Comment(platform, inbox.session, uuid4().hex, author, 'Speaker', question, time.time())
                self.assertEqual(inbox.put(msg), 'queued')
                inbox.take()
                turn = uuid4().hex
                self.assertTrue(inbox.bind(msg.receipt, turn))
                response = {'candidates':[{'finishReason':'STOP','content':{'parts':[{'text':'そうですね。'}]}}]}
                http = HTTP(stream=('data: '+json.dumps(response)+'\n\n').encode())
                text = GeminiText(settings, http)
                if platform == 'live-host':
                    bind_turn(text, inbox, msg.receipt, 'host')
                controller = SpeechController(settings, store, self.root, providers=(text, Reaction(), Speech()))
                try:
                    controller.run(question, msg.viewer, turn, lambda _:None, threading.Event())
                finally:
                    controller.memory_worker.close()
                self.assertEqual(len(http.calls), 1)
                payload = json.dumps(http.calls[0][2], ensure_ascii=False)
                self.assertIn(question, payload)
                self.assertNotIn('private-fixture', payload)
                self.assertNotIn('developer-profile', payload)
                if platform == 'live-host':
                    self.assertIn('on-air co-host', payload)
