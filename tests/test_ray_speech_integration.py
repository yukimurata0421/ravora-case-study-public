"""特集の採用、送出の確定、別の番組と話し方の共有まで。すべて一時DBの架空例。"""
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Barrier
from unittest import TestCase

from ravora import luna_desk, luna_viewer, ray_speech, ray_spoken_history
from ravora.database import Database
from ravora.desk_decision import Cue, Decision
from ravora.studio_observations import StudioObservations

import test_ray_speech as support
from test_luna_feature import BASIS, SLOT, VIEW, WHY, feature, line


class CrossChannel(TestCase):
    setUp = support.PlayedSpeech.setUp
    spoken = support.PlayedSpeech.spoken

    def test_next_slot_only_reads_what_was_heard(self):
        article = feature()
        planned = ray_speech.plan_article(self.store, SLOT, article)
        report = line('私なら、駅前の返却ポストを先に確かめたいです。', 'view/ray-0')
        ray_speech.prepared(self.store, SLOT, planned, [report, line(WHY, 'view/ray-1')])
        reopened = Database.existing(self.store.path, readonly=False)
        topic = ray_speech.article_key(article)
        with reopened.connect() as db:
            self.assertIsNone(ray_speech.conversation_choice(db))
            self.assertEqual(ray_speech.choose(db, topic=topic, slot=SLOT+1).related, 0)
        obs = StudioObservations(self.inbox, 'twitch', True, 'twitch', sample_rate=48000, fps=30)
        try:
            citation = dict(article.citation(report.number), check=report.check, topic_key=article.topic_key,
                            evidence_sha256=report.evidence_sha256)
            self.spoken('onair', 'ray-initiative', reply=report.text, data=dict(conversation_series=dict(article=citation)))
            with self.store.connect() as db:
                db.execute("""INSERT INTO studio_program_units(turn_id,session,phase,opened)
                              VALUES (?,?,?,?)""", ('onair', self.inbox.session, 'discussion', self.now))
                self.assertIsNone(ray_speech.conversation_choice(db))
            obs.first_signal('onair', None, 10, self.now)
            obs.close_program_unit('onair', 480, False)
            obs.end_signal('onair', 490, self.now+0.01)
        finally:
            obs.close(60, 'stopped')
        self.assertEqual((obs.failed, obs.dropped), (0, 0))
        again = ray_speech.plan_article(reopened, SLOT+1, article)
        used = ray_speech.Choice.decode(again.speech_plan)
        self.assertEqual((used.recent, used.related), (1, 1))
        self.assertEqual(used.evidence, (report.evidence_sha256,))
        self.assertGreater(used.scene_cost(BASIS, article.edition.url), 0)
        with reopened.connect() as db:
            common = ray_speech.conversation_choice(db)
            self.assertIsNone(ray_speech.conversation_choice(db, owner='cloud:private'))
        self.assertIn('私なら', common.delivery())
        self.assertNotIn('からです', common.delivery())
        cue = Cue('tier', 'マーチ', '次はマーチ。', tuple('SABCF'), Decision('A', ('リズムが大切です。',)),
                  theme='掃除の音楽', rule='手がリズムに乗るか', ask_listener=False)
        for obj in (luna_desk.draft_request(cue, speech_choice=common),
                    luna_viewer.viewer_request('海と山ならどっちにする？', speech_choice=common)):
            data = json.dumps(json.loads(obj), ensure_ascii=False)
            self.assertIn(common.delivery(), data)
            self.assertNotIn(report.text, data)
            self.assertNotIn('返却ポスト', data)
            self.assertNotIn(report.evidence_sha256, data)
        self.assertEqual(ray_speech.plan_article(reopened, SLOT, article), planned)

    def test_concurrent_reopen_has_one_choice_and_one_adoption(self):
        gate = Barrier(2, timeout=5)
        def run(_):
            gate.wait()
            draft = ray_speech.plan_article(self.store, SLOT, feature())
            ray_speech.prepared(self.store, SLOT, draft, [line(VIEW, 'view/ray-0'), line(WHY, 'view/ray-1')])
            return draft
        with ThreadPoolExecutor(max_workers=2) as workers:
            left,right = workers.map(run, range(2))
        self.assertEqual(left, right)
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*), sum(prepared) FROM ray_news_plans').fetchone(), (1, 1))
            self.assertEqual(db.execute('SELECT count(*) FROM ray_speech_history').fetchone(), (0,))

    def test_callback_failure_rolls_back_only_new_features(self):
        def fails(db):
            db.execute("UPDATE ray_speech_profile SET register='polite'")
            raise ValueError('synthetic')
        with self.store.connect() as db:
            db.execute("UPDATE ray_speech_profile SET attention='empathy'")
            with self.assertLogs(ray_spoken_history.__name__, level='WARNING'):
                ray_spoken_history.record(db, fails)
            self.assertTrue(db.in_transaction)
        with self.store.connect() as db:
            chosen = ray_speech.choose(db)
            self.assertEqual((chosen.register, chosen.attention), ('feminine', 'empathy'))

    def test_forget_on_edit_and_rollback(self):
        self.spoken('test', 'developer')
        with self.store.connect() as db:
            size = 'SELECT count(*) FROM ray_speech_history'
            self.assertEqual(db.execute(size).fetchone(), (1,))
            db.execute("UPDATE conversation_turns SET reply='' WHERE turn_id='test'")
            self.assertEqual(db.execute(size).fetchone(), (0,))
            db.rollback()
            self.assertEqual(db.execute(size).fetchone(), (1,))
            db.execute("UPDATE conversation_turns SET played=0 WHERE turn_id='test'")
        with self.store.connect() as db:
            self.assertEqual(db.execute(size).fetchone(), (0,))
            self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])
