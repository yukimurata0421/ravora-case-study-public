"""Owner memory checks with synthetic conversations and local storage."""
import time
import unittest

from test_developer_reference import OwnerReferenceFixture
from ravora.ray_memory import CharacterMemory


class PrivateMemory(OwnerReferenceFixture, unittest.TestCase):
    def test_repetition_cannot_promote_owner_preference_to_ray(self):
        for _ in range(3):
            turn,_ = self.completed('音楽は開発者の好みだよ。','音楽が好きです。')
        self.assertEqual(CharacterMemory(self.store,'cloud').promote(turn),0)

    def test_unattributed_topic_is_not_a_ray_preference(self):
        for _ in range(3):
            turn,_ = self.completed('ゲームが好みなんだ。','ゲームが好きです。')
        memory = CharacterMemory(self.store,'cloud')
        memory.promote(turn)
        self.assertNotIn('preference',[row['kind'] for row in memory.load()])

    def test_held_topics_do_not_count_towards_a_ray_preference(self):
        for flag in ('private_input_held','private_viewer_masked'):
            self.completed('ゲームの話。','そうね。', flags={flag:True})
        memory = CharacterMemory(self.store,'cloud')
        turn,_ = self.completed('ゲームはレイの好み？','ゲームが好きです。')
        self.assertEqual(memory.promote(turn),0)
        for _ in range(2):
            turn,_ = self.completed('ゲームはレイの好み？','ゲームが好きです。')
        self.assertEqual(memory.promote(turn),1)
        self.assertEqual([row['kind'] for row in memory.load()],['preference'])

    def test_owner_topic_expires_with_its_source(self):
        store = CharacterMemory(self.store,'cloud')
        turn, event = self.completed('今度、僕の好きな音楽を話そう。','次回にしましょう。')
        self.assertEqual(store.promote(turn),1)
        self.assertEqual([item['kind'] for item in store.load()],['goal'])
        with self.store.connect() as db:
            db.execute('UPDATE source_events SET expires_at=? WHERE id=?',(time.time()-1, event))
        self.assertEqual(store.load(),())
