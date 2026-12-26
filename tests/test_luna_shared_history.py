"""共有台帳40・特集履歴42の組み合わせで日本語の専用枠を開く。"""
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ravora.database import Database, MIGRATIONS
from ravora.llm import ledger
from ravora.luna_budget import Limits
from ravora.luna_live import Settings
from ravora.luna_program import JapaneseProgram
from ravora.settings import SettingsError
from ravora.twitch_schedule import JST, slots_on


class SharedHistory(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict('os.environ', RAVORA_TWITCH_CHANNEL='example_channel'))
        self.root = Path(self.enterContext(TemporaryDirectory()))
        base = self.root/'migrations'
        full = self.root/'feature_migrations'
        base.mkdir()
        full.mkdir()
        source = MIGRATIONS if (MIGRATIONS/'042_ray_news_failures.sql').is_file() else MIGRATIONS.with_name('feature_migrations')
        for p in source.glob('[0-9][0-9][0-9]_*.sql'):
            if int(p.name[:3]) <= 40:
                (base/p.name).write_bytes(p.read_bytes())
            if int(p.name[:3]) <= 42:
                (full/p.name).write_bytes(p.read_bytes())
        self.enterContext(patch.multiple(ledger,MIGRATIONS=base,SCHEMA_VERSION=40))
        self.account = Database(self.root/'conversation.sqlite3',migrations=base)
        self.path = self.root/'ja-features/speech.sqlite3'
        self.slot = next(s for s in slots_on(datetime.now(JST).date()) if s.arm=='ja-19')
        self.settings = Settings(self.root/'unused',Limits(1000,500,800),True,True,
                                 public_board=True,public_interactions=True,judge_public_features=True)

    def open(self, readonly=False):
        return JapaneseProgram.open(self.root,self.slot,self.settings,readonly=readonly)

    def test_history_is_separate_from_billing_and_follows_readonly(self):
        Database(self.path,migrations=self.root/'feature_migrations')
        program = self.open()
        bank = program.store.news_bank(self.slot,judge=lambda *args: None)
        self.assertIs(bank.store,program.store)
        self.assertEqual(bank.speech_store.path,self.path)
        self.assertFalse(bank.speech_store.readonly)
        with patch('ravora.ray_speech.rejected') as rejected:
            bank.rejection_handler('article')('line','review')
            rejected.assert_called_once_with(bank.speech_store,self.slot.start,'article','line','review')
        self.assertTrue(self.open(True).store.news_history.readonly)
        with self.account.connect() as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone(),(40,))
            self.assertEqual(db.execute('SELECT count(*) FROM provider_calls').fetchone(),(0,))

    def test_missing_wrong_and_redirected_history_stop_before_requests(self):
        with self.assertRaises(FileNotFoundError):
            self.open()
        self.assertFalse(self.path.exists())
        other = Database(self.path,migrations=self.root/'migrations')
        with self.assertRaisesRegex(SettingsError,'LUNA_HISTORY_MISMATCH'):
            self.open()
        with other.connect() as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone(),(40,))
        self.path.rename(self.path.with_suffix('.old'))
        self.path.symlink_to(self.account.path)
        with self.assertRaisesRegex(SettingsError,'LUNA_HISTORY_PATH'):
            self.open()

    def test_changed_migration_is_rejected_on_both_sides(self):
        history = Database(self.path,migrations=self.root/'feature_migrations')
        with history.connect() as db:
            db.execute("UPDATE schema_migrations SET sha256='changed' WHERE version=42")
        with self.assertRaisesRegex(SettingsError,'LUNA_HISTORY_MISMATCH'):
            self.open(True)
        with self.account.connect() as db:
            db.execute("UPDATE schema_migrations SET sha256='changed' WHERE version=40")
        with self.assertRaisesRegex(SettingsError,'LUNA_LEDGER_MIGRATION_MISMATCH'):
            self.open(True)

    def test_first_claim_and_retry_use_the_same_existing_file(self):
        import importlib.util
        if not importlib.util.find_spec('av'):
            self.skipTest('Media integration')
        from contextlib import redirect_stdout
        from io import StringIO
        import json
        from ravora import twitch_schedule_cli as command
        from ravora import youtube_live
        Database(self.path,migrations=self.root/'feature_migrations')
        launch = self.root/'release'
        launch.mkdir()
        (launch/'state').symlink_to(self.root, target_is_directory=True)
        (launch/'config.toml').write_text('[twitch_live]\nja_program="news_tier"\n'
                                          'ja_generation="luna_only"\nallow_luna_public_articles=true\n')
        (launch/'luna.json').write_text(json.dumps(dict(tier=True,viewer=True,public_interactions=True,
            public_board=True,judge_public_features=True,key_file=str(self.root/'unused'),
            hour_microusd=500,day_microusd=800,total_microusd=1000)))
        with (patch.object(command,'ROOT',launch),patch.object(command,'DB',launch/'state/conversation.sqlite3'),
              patch('time.time',return_value=self.slot.start+2),patch.object(youtube_live,'main') as live,
              redirect_stdout(StringIO())):
            command.main(['run','--hour','19'])
            command.main(['run','--hour','19'])
            live.assert_called_once()
            self.assertEqual(live.call_args.kwargs['scheduled'],self.slot)
        with self.account.connect() as db:
            self.assertEqual(db.execute('SELECT scheduled_start FROM twitch_schedule_runs').fetchall(),
                             [(self.slot.start,)])
            self.assertEqual(db.execute('PRAGMA user_version').fetchone(),(40,))

    def test_shared_register_and_acknowledged_style_across_all_three_channels(self):
        from dataclasses import dataclass
        from ravora import ray_speech, ray_spoken_history
        profile = Database(self.path,migrations=self.root/'feature_migrations')
        with profile.connect() as db:
            db.execute("UPDATE ray_speech_profile SET register='polite'")
        store = self.open().store
        with store.connect() as db:
            db.execute("""INSERT INTO studio_sessions(session,platform,mode,sample_rate,fps,prefetch,chat_source,started)
                          VALUES('test','twitch','cloud',48000,30,1,'twitch',1)""")
        for n,kind in enumerate(('viewer','tier','news','no-audio','cancelled','test'),1):
            viewer = kind=='viewer'
            story = dict(check='ja-news/view/ray-0',topic_key='図書館',evidence_sha256='7'*64)
            metrics = dict(desk=dict(kind='tier')) if kind=='tier' else dict(conversation_series=dict(article=story))
            store.start(kind,'cloud:anonymous','非公開の投稿',usage_session='test')
            store.finish(kind,'図書館は便利だわね。','completed',metrics)
            with store.connect() as db:
                db.execute('UPDATE conversation_turns SET played=? WHERE turn_id=?',(int(kind!='cancelled'),kind))
                db.execute("""INSERT INTO studio_inputs(receipt,session,source,viewer,published,received,status,
                                turn_id,first_sample,end_sample,first_written,last_written,reply_kind,test)
                              VALUES(?,'test',?,'hidden',1,1,'played',?,0,50,1,?,?,?)""",
                           (kind,'twitch' if viewer else 'ray-initiative',kind,n+1,
                            'individual' if viewer else None,int(kind=='test')))
                if not viewer:
                    db.execute("""INSERT INTO studio_program_units(turn_id,session,phase,opened,clip_samples)
                                  VALUES(?,'test','discussion',1,?)""",(kind,0 if kind=='no-audio' else 50))
        with store.connect() as db:
            aired = ray_spoken_history.recent_broadcast(db)
            self.assertEqual([x[0] for x in aired],['news','tier','viewer'])
            self.assertNotIn('非公開',str(aired))
            choice = ray_speech.conversation_choice(db,store=store)
            self.assertEqual((choice.register,choice.recent),('polite',3))
            self.assertIsNone(ray_speech.conversation_choice(db,store=store,owner='hidden'))
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(),(40,))
        @dataclass
        class Article:
            topic_key: str = '図書館'
            source_revision: str = 'a'
            speech_plan: str = ''
        article = ray_speech.plan_article(store.news_history, self.slot.start, Article())
        plan = ray_speech.Choice.decode(article.speech_plan)
        self.assertEqual((plan.recent,plan.related,plan.register),(3,1,'polite'))
        self.assertEqual(plan.evidence,('7'*64,))
        with store.connect() as db:
            db.execute("UPDATE conversation_turns SET played=0 WHERE turn_id='viewer'")
            self.assertEqual(ray_speech.conversation_choice(db,store=store).recent,2)
        self.assertEqual(ray_speech.plan_article(store.news_history,self.slot.start,Article()),article)
        with profile.connect() as db:
            for table in ('conversation_turns','provider_calls','ray_speech_history'):
                self.assertEqual(db.execute(f'SELECT count(*) FROM {table}').fetchone(),(0,))

    def test_temporarily_unavailable_profile_preserves_local_style(self):
        import sqlite3
        from ravora import ray_speech
        Database(self.path,migrations=self.root/'feature_migrations')
        store = self.open().store
        with store.connect() as db, patch.object(store.news_history,'connect',side_effect=sqlite3.OperationalError()):
            with self.assertLogs(ray_speech.__name__,level='WARNING'):
                self.assertIsNone(ray_speech.conversation_choice(db,store=store))
            self.assertEqual(db.execute('SELECT count(*) FROM provider_calls').fetchone(),(0,))
