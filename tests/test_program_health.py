from contextlib import closing
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

from ravora.program_health import collect
from ravora.program_health_contract import read_snapshot

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from ray_program_health import changes


class HealthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        folder = Path(self.tmp.name)
        self.topics, self.main, self.config = (folder / n for n in ('topics','main','config.toml'))
        self.config.write_text('[world_topics]\nx_monthly_cents=2\n')
        with closing(sqlite3.connect(self.topics)) as db, db:
            db.executescript("""CREATE TABLE polls(id INTEGER PRIMARY KEY,slot,source,region,month,started,reserved,outcome);
                CREATE TABLE sessions(session,slot,language,region);
                INSERT INTO sessions VALUES ('s',100,'ja','JP');
                INSERT INTO polls VALUES (1,10,'x','US','1970-01',12,10000,'ok');
                INSERT INTO polls VALUES (2,100,'x','JP','1970-01',99,10000,'ok');
                INSERT INTO polls VALUES (3,100,'x','JP','1970-01',101,0,'budget');
                INSERT INTO polls VALUES (4,100,'google','JP','1970-01',110,0,'ok');
                INSERT INTO polls VALUES (5,100,'x','JP','1970-01',121,10000,'ok');""")
        with closing(sqlite3.connect(self.main)) as db, db:
            db.executescript("""CREATE TABLE studio_sessions(session PRIMARY KEY,sample_rate,stopped,timing_write_losses);
                INSERT INTO studio_sessions VALUES ('s',24000,NULL,0);
                CREATE TABLE studio_inputs(turn_id,session,source,test,status,reason,played_at,received,first_sample,end_sample,receipt);
                CREATE TABLE conversation_turns(turn_id,metrics,closed_at);
                CREATE TABLE twitch_schedule_runs(scheduled_start,result,reason,finished_at,arm);""")

    def sample(self, now):
        return collect(self.main,self.topics,self.config,now)

    def test_budget_low_denial_and_recovery_are_independent(self):
        low = self.sample(100)
        self.assertFalse(low['budget']['can_fetch'])
        self.assertEqual(low['x']['denials'],0)
        stop = self.sample(112)
        self.assertEqual(stop['x']['last_outcome'],'budget')
        self.assertIsNone(stop['x']['restored_at'])
        self.config.write_text('[world_topics]\nx_monthly_cents=2\nx_monthly_cents_by_month={"1970-01"=4}\n')
        funded = self.sample(120)
        self.assertTrue(funded['budget']['can_fetch'])
        self.assertEqual(funded['x']['last_outcome'],'budget')
        ok = self.sample(122)
        self.assertEqual(ok['x']['restored_at'],121)
        self.assertEqual(ok['budget']['remaining_usd'],.01)
        self.assertEqual(ok['budget']['reserved_requests'],3)
        self.assertEqual(ok['x']['successes'],2)
        self.assertTrue(ok['budget']['can_fetch'])
        self.assertEqual([x[1] for x in changes(low,stop)],['x_fetch_budget_denied'])
        self.assertEqual([x[1] for x in changes(stop,funded)],['x_budget_available'])
        self.assertEqual([x[1] for x in changes(funded,ok)],['x_fetch_restored'])
        self.assertEqual(list(changes(ok,ok)),[])

    def test_prices_and_monthly_limits_match_the_dispatcher(self):
        from ravora.program_health import X_MICROS, monthly_limits
        from ravora.world_topics import X_MICROS as live_price, options
        from types import SimpleNamespace
        config = dict(enabled=True, hours_jst=list(range(24)), x_monthly_cents=2,
                      x_monthly_cents_by_month={'1970-01':4})
        options_ = options(config, SimpleNamespace(start=100,language='ja'),Path(self.tmp.name) / 'absent.env')
        default, months = monthly_limits(config)
        self.assertEqual((live_price, options_.budget_for('1970-01'), options_.budget_for('1970-02')),
                         (X_MICROS, months['1970-01'], default))

    def reading(self, at, sentence, status, *, source='ray-initiative', test=0, url='private', reason='TURN_DEADLINE'):
        with closing(sqlite3.connect(self.main)) as db, db:
            article = dict(kind='quote', url=url, sentence=sentence, quote='private quote')
            db.execute('INSERT INTO conversation_turns VALUES(?,?,?)',(at,json.dumps(dict(conversation_series=dict(article=article))),at))
            db.execute('INSERT INTO studio_inputs VALUES(?,?,?,?,?,?,?,?,?,?,?)',(at,'s',source,test,status,
                       reason if status=='failed' else None,at if status=='played' else None,at,None,None,str(at)))

    def test_repeat_comment_detour_other_article_and_same_sentence_recovery(self):
        self.reading(103,1,'failed')
        self.reading(104,1,'played',source='twitch')
        self.reading(105,1,'failed',test=1)
        self.reading(106,1,'failed')
        self.reading(107,1,'failed',reason='cancelled')
        self.reading(108,1,'played',url='other')
        self.reading(109,1,'played')
        a,b,c,d = (self.sample(t) for t in (105,106,108,110))
        self.assertEqual([v['reading']['state'] for v in (a,b,c,d)],['retrying','stalled','moved_on','recovered'])
        self.assertEqual(d['reading'],dict(state='recovered',timeouts=2,episodes=1,repeat_count=2,detected_at=106,recovered_at=109,last_played_at=109,last_sentence=1,failures=0))
        self.assertEqual(list(changes(a,b)),[(4,'reading_repeated_timeout',106)])
        self.assertEqual(list(changes(c,d)),[(6,'reading_sentence_completed',109)])
        self.assertNotIn('private',json.dumps(d))

    def test_missing_data_and_stale_or_unknown_public_fields(self):
        self.main.unlink()
        a=self.sample(110)
        self.assertIsNone(a['reading'])
        self.assertIsNotNone(a['x'])
        self.config.unlink()
        self.assertIsNone(self.sample(110)['budget'])
        f=self.config.with_suffix('.json')
        f.write_text(json.dumps(a))
        self.assertEqual(read_snapshot(f,120),a)
        self.assertIsNone(read_snapshot(f,171))
        a['x']['token']='forbidden'
        f.write_text(json.dumps(a))
        self.assertIsNone(read_snapshot(f,120))

    def test_partial_reading_moves_on_only_after_a_different_line_plays(self):
        with closing(sqlite3.connect(self.main)) as db, db:
            db.executescript(Path(__file__).resolve().parents[1].joinpath('src/ravora/migrations/040_reading_failures.sql').read_text())
            db.execute("INSERT INTO reading_failures VALUES('prep','s','slot','unit',NULL,'skipped',"
                       "'TURN_DEADLINE','turn',3200,1,5,110)")
        self.assertEqual(self.sample(111)['reading']['state'],'stalled')
        self.reading(112,2,'played')
        health = self.sample(114)['reading']
        self.assertEqual((health['timeouts'],health['state']),(1,'moved_on'))

    def test_audio_fault_and_unfinished_or_interrupted_reading(self):
        for at in (101,102,103):
            self.reading(at,3,'failed',reason='PROVIDER_CONNECTION_FAILED')
        failed = self.sample(104)['reading']
        self.assertEqual((failed['state'],failed['last_played_at'],failed['failures']),('failed',None,3))
        self.reading(105,3,'played')
        with closing(sqlite3.connect(self.main)) as db, db:
            db.executescript(Path(__file__).resolve().parents[1].joinpath('src/ravora/migrations/039_studio_program_units.sql').read_text())
            db.execute("INSERT INTO studio_inputs(turn_id,session,source,test,status,received) VALUES('pending','s','ray-initiative',0,'claimed',106)")
            db.execute("INSERT INTO studio_program_units VALUES('pending','s','key','text',4,106,NULL,NULL)")
        self.assertEqual(self.sample(110)['reading']['state'],'waiting')
        self.assertEqual(self.sample(300)['reading']['state'],'overdue')
        with closing(sqlite3.connect(self.main)) as db, db:
            db.execute("UPDATE studio_inputs SET status='cancelled',reason='human_input_priority' WHERE turn_id='pending'")
        self.assertEqual(self.sample(305)['reading']['state'],'interrupted')
        self.reading(310,4,'played')
        r = self.sample(310)['reading']
        self.assertEqual((r['state'],r['last_sentence'],r['last_played_at']),('clear',4,310))

    def test_slot_clip_totals_topic_identity_and_three_sources(self):
        with closing(sqlite3.connect(self.main)) as db, db:
            db.executescript(Path(__file__).resolve().parents[1].joinpath('src/ravora/migrations/039_studio_program_units.sql').read_text())
            for turn,topic,phase,n,done in [('a','same','quote',24000,0),('b','same','reaction',48000,1),('c','two','signal',12000,1)]:
                db.execute("INSERT INTO studio_inputs VALUES(?,'s','ray-initiative',0,'played',NULL,120,103,0,?,?)",(turn,n,turn))
                db.execute("INSERT INTO studio_program_units VALUES(?,'s',?,?,1,103,?,?)",(turn,topic,phase,n,done))
            db.execute("INSERT INTO twitch_schedule_runs VALUES(100,'stopped_early','RAY_TOPIC_COMPLETE',130,'ja-19')")
        with closing(sqlite3.connect(self.topics)) as db, db:
            db.executescript("CREATE TABLE slot_goals(slot,goal);INSERT INTO slot_goals VALUES(100,10);")
            db.execute("INSERT INTO polls VALUES(6,100,'google_news','JP','1970-01',107,0,'http_429')")
        h=self.sample(140); p=h['slots'][0]
        self.assertEqual((p['goal'],p['started_topics'],p['completed_topics']),(10,1,1))
        self.assertEqual((p['timing_basis'],p['reading_seconds'],p['ray_seconds']),('clip_frames',1.5,2))
        self.assertEqual(p['end_reason'],'ray_topic_complete')
        self.assertEqual(p['sources']['google_news']['last_outcome'],'rate_limit')
        self.assertEqual(p['sources']['google_trends']['last_success_at'],110)
        self.assertTrue(any(e[1]=='google_news_failed' for e in changes({},h)))

    def test_scheduled_end_reports_verified_shortfall_once(self):
        h = self.sample(140)
        current = h['slots'][0]
        current.update(end_reason='scheduled_end',goal=10,completed_topics=9)
        self.assertIn((4,'topic_goal_unmet',current['slot']),list(changes({},h)))
        self.assertFalse(any(code == 'topic_goal_unmet' for _,code,_ in changes(h,h)))
        for count in (10,None):
            current['completed_topics'] = count
            self.assertFalse(any(code == 'topic_goal_unmet' for _,code,_ in changes({},h)))

    def test_failed_launch_without_topic_session(self):
        with closing(sqlite3.connect(self.main)) as db, db:
            db.execute("INSERT INTO twitch_schedule_runs VALUES(130,'failed','STUDIO_FAILED',132,'en-11')")
        h=self.sample(140)
        self.assertEqual((h['slot'],h['x'],h['reading']),(130,None,None))
        self.assertEqual(h['slots'][0]['end_reason'],'failed')
        self.assertIsNone(h['slots'][0]['completed_topics'])
        self.assertIn('scheduled_broadcast_failed',[e[1] for e in changes({},h)])
