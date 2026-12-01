import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from ravora.comments import Comment, CommentInbox
from ravora.conversation import MemoryStore
from ravora.providers import ProviderError
from ravora.twitch_moderation import GeminiReview, ReviewWorker, inspect_review, resolve, suppress


class ModerationTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.store = MemoryStore(Path(directory) / 'study.sqlite3')
        self.now = 1_800_000_000
        self.inbox = CommentInbox(self.store, session='first', clock=lambda: self.now)
        self.inbox.twitch_moderation = suppress
        self.number = 0

    def receive(self, text, *, after=1, author='100', source='twitch', channel='42'):
        self.now += after
        self.number += 1
        post = Comment(source, channel, str(self.number), author, 'Viewer', text, self.now)
        return post, self.inbox.put(post)

    def burst(self, author='100'):
        for letter in 'QWERT':
            result = self.receive(letter, author=author)
        return result

    def ready(self, author='100'):
        post, _ = self.burst(author)
        self.receive('Y', author=author)
        self.receive('U', author=author)
        return post

    def worker(self, review, model='gemini-3.5-flash-lite'):
        return ReviewWorker(self.store, self.inbox.session, model, review, clock=lambda: self.now)

    def test_flood_is_audit_only_and_cancels_pending_turn(self):
        other, _ = self.receive('hi', author='200')
        first, _ = self.receive('Q')
        self.assertEqual(self.inbox.put(first), 'duplicate')
        for letter in 'WER':
            self.receive(letter)
        _, status = self.receive('T')
        self.assertEqual(status, 'dropped')
        self.assertEqual(self.receive('Can you tell me the time?')[1], 'dropped')
        normal, status = self.receive('why?', author='200')
        self.assertEqual(status, 'queued')
        visible = {receipt for receipt, _, _ in self.inbox.display_comments(None)}
        self.assertTrue({other.receipt, normal.receipt} <= visible)
        self.assertEqual(self.inbox.take()['receipt'], normal.receipt)
        self.assertIsNone(self.inbox.take())
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM source_events').fetchone()[0], 8)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM relationship_events WHERE source_event_id IN "
                                        "(SELECT receipt FROM comment_inbox WHERE reason='twitch_flood')").fetchone()[0], 0)
        self.assertEqual(self.receive('Can we start again?', after=60)[1], 'queued')

    def test_rate_gate_and_broadcaster_scope(self):
        for number in range(8):
            self.assertEqual(self.receive(f'question {number}')[1], 'queued')
        blocked, state = self.receive('question 9')
        self.assertEqual(state, 'dropped')
        self.assertNotIn(blocked.receipt, {r[0] for r in self.inbox.display_comments(None)})
        self.assertEqual(self.receive('Question', channel='43')[1], 'queued')
        self.assertEqual(self.receive('hi', source='youtube')[1], 'queued')
        self.assertEqual(self.receive('Question', after=60)[1], 'queued')

    def test_review_once_operator_approval_and_reversible_cross_slot_block(self):
        post = self.ready()
        review = Mock(return_value=('spam', 'flood'), usage={'total_tokens': 91})
        worker = self.worker(review)
        worker.run_one()
        worker.run_one()
        review.assert_called_once()
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT state,verdict FROM twitch_moderation_incidents WHERE id=?",
                                        (post.receipt,)).fetchone(), ('reviewed', 'spam'))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM twitch_moderation_blocks').fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT request_state,total_tokens FROM twitch_moderation_incidents").fetchone(),
                             ('accepted', 91))
            self.assertTrue(resolve(db, post.receipt, action='approve', now=self.now))
        self.inbox = CommentInbox(self.store, session='second', clock=lambda: self.now)
        self.inbox.twitch_moderation = suppress
        self.assertEqual(self.receive('hello again', after=70)[1], 'dropped')
        self.assertEqual(self.receive('hello elsewhere', channel='43')[1], 'queued')
        with self.store.connect() as db:
            self.assertTrue(resolve(db, post.receipt, action='unblock', now=self.now))
        self.assertEqual(self.receive('hello after review')[1], 'queued')

    def test_uncertain_is_ineligible_with_intact_evidence(self):
        post = self.ready()
        self.worker(Mock(return_value=('uncertain','insufficient_context'), usage={})).run_one()
        with self.store.connect() as db:
            self.assertEqual(inspect_review(db, post.receipt, self.now)['observed_messages'], 7)
            self.assertFalse(resolve(db, post.receipt, action='approve', now=self.now))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM twitch_moderation_blocks').fetchone()[0], 0)
        with self.store.connect() as db:
            self.assertTrue(resolve(db, post.receipt, action='dismiss', now=self.now))

    def test_spam_approval_requires_exact_complete_unexpired_evidence(self):
        post = self.ready()
        self.worker(Mock(return_value=('spam','flood'), usage={})).run_one()
        with self.store.connect() as db:
            self.assertEqual(inspect_review(db, post.receipt, self.now)['observed_messages'], 7)
            expiry, = db.execute('SELECT MIN(expires_at) FROM source_events').fetchone()
            # At the first expiry, six valid posts still exist. They cannot replace
            # the original corpus, including messages only used in the counts.
            self.assertEqual(inspect_review(db, post.receipt, expiry), {})
            self.assertFalse(resolve(db, post.receipt, action='approve', now=expiry))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM twitch_moderation_blocks').fetchone()[0], 0)
        self.inbox.remove('twitch',post.stream_id,post.message_id)
        with self.store.connect() as db:
            self.assertEqual(inspect_review(db, post.receipt, self.now), {})
            self.assertFalse(resolve(db, post.receipt, action='approve', now=self.now))

    def test_review_without_original_evidence_fingerprint_is_ineligible(self):
        post = self.ready()
        self.worker(Mock(return_value=('spam','flood'), usage={})).run_one()
        with self.store.connect() as db:
            db.execute('UPDATE twitch_moderation_incidents SET evidence_digest=NULL WHERE id=?',(post.receipt,))
        with self.store.connect() as db:
            self.assertEqual(inspect_review(db, post.receipt, self.now), {})
            self.assertFalse(resolve(db, post.receipt, action='approve', now=self.now))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM twitch_moderation_blocks').fetchone()[0], 0)

    def test_review_claim_is_shared_and_uncertain_request_is_not_retried(self):
        post = self.ready()
        review = Mock(side_effect=ProviderError('PROVIDER_CONNECTION_FAILED'), usage={})
        worker = self.worker(review)
        worker.run_one()
        worker.run_one()
        self.now += 900
        self.ready()
        self.worker(review).run_one()
        review.assert_called_once()
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM twitch_moderation_incidents ORDER BY opened").fetchall(),
                             [('failed',), ('quota',)])
            self.assertEqual(db.execute('SELECT request_state FROM twitch_moderation_incidents WHERE id=?',
                                        (post.receipt,)).fetchone(), ('outcome_unknown',))
            self.assertFalse(resolve(db, post.receipt, action='approve', now=self.now))

    def test_second_incident_at_fifteen_minutes_is_allowed_for_either_verdict(self):
        for verdict, category in (('uncertain','insufficient_context'), ('conversation','conversation')):
            with self.subTest(verdict=verdict):
                self.now += 3600
                first = self.ready()
                review = Mock(return_value=(verdict, category), usage={})
                worker = self.worker(review)
                worker.run_one()

                # The fifth letter opens the new incident, two seconds before it is ready.
                self.now += 900 - 5
                second = self.ready()
                worker.run_one()
                self.now += 900
                third = self.ready()
                worker.run_one()

                self.assertEqual(review.call_count, 2)
                with self.store.connect() as db:
                    self.assertEqual(db.execute("""SELECT state,code FROM twitch_moderation_incidents
                        WHERE id IN (?,?,?) ORDER BY opened""", (first.receipt, second.receipt, third.receipt)).fetchall(),
                        [('reviewed', None), ('reviewed', None), ('quota', 'TWITCH_REVIEW_RATE_LIMIT')])

    def test_cooldown_uses_incident_opening_instead_of_worker_time(self):
        self.ready()
        review = Mock(return_value=('uncertain','insufficient_context'), usage={})
        worker = self.worker(review)
        worker.run_one()
        self.now += 900 - 6
        early = self.ready()
        worker.run_one()

        review.assert_called_once()
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT state FROM twitch_moderation_incidents WHERE id=?',
                                        (early.receipt,)).fetchone(), ('quota',))

    def test_spam_verdict_does_not_allow_a_second_review(self):
        self.ready()
        review = Mock(return_value=('spam','flood'), usage={})
        worker = self.worker(review)
        worker.run_one()
        self.now += 900
        self.ready()
        worker.run_one()
        review.assert_called_once()

    def test_global_quota_caps_an_eligible_followup(self):
        review = Mock(return_value=('conversation','conversation'), usage={})
        worker = self.worker(review)
        for author in ('100','200','300','400'):
            self.ready(author)
            worker.run_one()
        self.now += 900
        followup = self.ready('100')
        worker.run_one()

        self.assertEqual(review.call_count, 4)
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT state,code FROM twitch_moderation_incidents WHERE id=?',
                                        (followup.receipt,)).fetchone(), ('quota', 'TWITCH_REVIEW_RATE_LIMIT'))

    def test_budget_rejection_does_not_call_model(self):
        self.ready()
        review = Mock()
        with patch('ravora.scheduled_budget.AUX_LIMIT', 0):
            self.worker(review).run_one()
        review.assert_not_called()
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT state,claimed_at FROM twitch_moderation_incidents').fetchone(), ('quota', None))

    def test_gemini_contract_and_bounded_invalid_output(self):
        http = Mock()
        response = {'candidates': [{'finishReason': 'STOP', 'content': {'parts': [
            {'text': json.dumps({'verdict':'spam','category':'flood'})}]}}],
            'usageMetadata': {'totalTokenCount':80}}
        http.json.return_value = response
        settings = SimpleNamespace(timeout=20, api_enabled=True, gemini_model='gemini-3.5-flash-lite',
                                   gemini_key='test')
        review = GeminiReview(settings, transport=http)
        self.assertEqual(review({'messages':[{'text':'q'}]}), ('spam','flood'))
        self.assertEqual(review.usage['total_tokens'], 80)
        self.assertNotIn('tools', http.json.call_args.args[2])
        response['candidates'][0]['content']['parts'][0]['text'] = '{"verdict":"unblock","category":"flood"}'
        with self.assertRaisesRegex(ProviderError, 'TWITCH_REVIEW_INVALID_RESPONSE'):
            review({})
