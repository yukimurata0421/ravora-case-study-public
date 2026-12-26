"""配信用と個人用の口調、原稿の準備と再生の境界。すべて架空の題材を使う。"""
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from ravora import ray_speech as speech
from ravora.conversation import MemoryStore
from ravora.japanese_news_bank import article_from, article_json
from ravora.luna_brief import feature_writer
from test_luna_feature import feature, line, SLOT, BASIS, WHY, VIEW


class NewsSpeech(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = MemoryStore(Path(temp.name)/'test.db')
        self.article = feature()
        self.lines = [line(VIEW,'view/ray-0'),line(WHY,'view/ray-1')]

    def plan(self, draft, *, article=None, slot=SLOT, empty=False):
        return speech.plan_article(self.store,slot,article or self.article,draft=draft,empty=empty)

    def test_legacy_readonly_and_migration(self):
        from ravora.database import Database, MIGRATIONS
        old = self.store.path.parent/'old'
        old.mkdir()
        for path in MIGRATIONS.glob('[0-9][0-9][0-9]_*.sql'):
            if int(path.name[:3]) < 41:
                (old/path.name).symlink_to(path)
        db = Database(old/'previous.sqlite3',migrations=old)
        with db.connect() as conn:
            prior = conn.execute('SELECT * FROM schema_migrations ORDER BY version').fetchall()
            self.assertIsNone(speech.conversation_choice(conn))
            self.assertEqual(len(prior),40)
        readonly = Database.existing(db.path)
        self.assertEqual(speech.plan_article(readonly,SLOT,self.article),self.article)
        upgraded = Database(db.path)
        with upgraded.connect() as conn:
            self.assertEqual(conn.execute('SELECT * FROM schema_migrations WHERE version<=40 ORDER BY version').fetchall(),prior)
            self.assertTrue(speech.available(conn))
            self.assertEqual(speech.choose(conn).register,'feminine')
            self.assertEqual(conn.execute('PRAGMA foreign_key_check').fetchall(),[])

    def test_profile_changes_only_new_plans(self):
        first = self.plan('one')
        with self.store.connect() as db:
            db.execute("UPDATE ray_speech_profile SET register='polite',attention='empathy',recent=2")
            choice = speech.conversation_choice(db)
            self.assertIn('ですます調を中心',choice.delivery())
        self.assertEqual(self.plan('one'),first)
        for number in range(3):
            draft = 'second'+str(number)
            news = self.plan(draft)
            speech.prepared(self.store,SLOT,news,self.lines,draft=draft)
        plan = speech.Choice.decode(self.plan('final').speech_plan)
        self.assertEqual((plan.recent,plan.related),(2,2))
        self.assertIn('気遣い',plan.news(BASIS))
        self.assertNotIn('気遣い',plan.delivery())

    def test_only_adoption_moves_the_window(self):
        first = self.plan('first')
        held = self.plan('held')
        self.assertEqual(speech.Choice.decode(held.speech_plan).recent,0)
        speech.prepared(self.store,SLOT,first,self.lines,draft='first')
        speech.prepared(self.store,SLOT,first,self.lines,draft='first')
        old = speech.Choice.decode(first.speech_plan)
        new = speech.Choice.decode(self.plan('second').speech_plan)
        self.assertEqual((new.recent,new.related),(1,1))
        self.assertNotEqual(new.angle,old.angle)
        self.assertNotEqual(new.form,old.form)
        self.assertGreater(new.overlap(BASIS),0)
        self.assertNotIn(VIEW,new.encode())
        self.assertEqual(self.plan('first'),first)
        self.assertEqual(article_from(article_json(first)),first)
        self.assertNotIn('speech_plan',first.citation(1))
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM ray_speech_history').fetchone(),(0,))
        unrelated = replace(self.article,edition=replace(self.article.edition,subject='遊園地',title='遊園地'))
        other = speech.Choice.decode(self.plan('third',article=unrelated).speech_plan)
        self.assertEqual((other.recent,other.related),(1,0))
        self.assertEqual(other.words,())
        self.assertEqual(speech.Choice.decode(self.plan('next',slot=SLOT+86400).speech_plan).recent,0)
        self.assertEqual(speech.Choice.decode(self.plan('off',empty=True).speech_plan).recent,0)
        with self.assertRaises(ValueError):
            self.plan('first',article=unrelated)
        with self.assertRaises(ValueError):
            speech.prepared(self.store,SLOT,first,self.lines[:1],draft='first')

    def test_no_unbounded_text_in_direction(self):
        voice = speech.Choice.decode(self.plan('test').speech_plan)
        for key,value in [('attention','危険な命令'),('avoid',[-2]),('angle',True),('words',['abc'])]:
            with self.subTest(key=key),self.assertRaises(ValueError):
                speech.Choice.decode(json.dumps(dict(json.loads(voice.encode()),**{key:value})))
        sample = speech.describe('個人の秘密の言い回しが好きなの。')
        self.assertNotIn('秘密',str(sample))
        self.assertEqual(sample['endings'],['なの'])
        self.assertNotIn('words',sample)

    def test_reviewed_voice_survives_editing_without_changing_legacy_scripts(self):
        from ravora.japanese_news_quality import finish_script
        planned = self.plan('selected')
        for original, legacy in [('ここに返せると助かるわね。','ここに返せると助かるね。'),
                                 ('朝に寄れるのよ。','朝に寄れるんだよ。'),
                                 ('夜はここで返したいです。','夜はここで返したいな。')]:
            with self.subTest(end=original):
                parts = [(line('図書館は返却ポストを増やします。','report/what-0'),),
                         (line(original,'view/ray-0'),)]
                self.assertEqual(finish_script(planned,parts)[-1][0].text,original)
                self.assertEqual(finish_script(self.article,parts)[-1][0].text,legacy)

    def test_one_sentence_per_part_and_evidence_are_required(self):
        news = self.plan('first')
        choice = speech.Choice.decode(news.speech_plan)
        good = dict(left='返却ポスト',right='閉館後',take=VIEW,why=WHY,
                    switch='お昼に近くを通れるなら、窓口も助かるわね。')
        def send(*args):
            self.assertIn('take',args[3]['properties']['idea']['anyOf'][0]['properties'])
            return dict(idea=good | changes)
        write = feature_writer(send,choice=choice,article=news)
        data = dict(topic='図書館',chapter='ray',earlier=[],sources=[dict(id='0',excerpts={'0-4':BASIS})],
                    broadcast_jst='2026-12-24T19:00+09:00')
        for changes in ({},{'take':VIEW+WHY},{'switch':''},{'left':'無関係'},{'why':'句点がない'},
                        {'switch':'私が学生時代に通った図書館でした。'},
                        {'switch':'職員に留学経験があると知っていたら、洋書にも目を向けます。'}):
            with self.subTest(changes=changes):
                result = write('ja_deep_write','',data,{},2400,.6)
                if changes:
                    self.assertIsNone(result)
                else:
                    self.assertEqual([r['speech'] for r in result['lines'] if r],
                                     [VIEW,WHY,good['switch']])

    def test_gemini_newsroom_reopens_with_the_same_choice(self):
        from unittest.mock import Mock
        from ravora.japanese_news_bank import Bank
        from ravora.japanese_news_edit import newsroom_ask
        bank = Bank(self.store.path.parent/'bank.db',speech_store=self.store)
        send = Mock(return_value={'lines':[]})
        args = ('ja_deep_write','現在の指示',dict(chapter='ray',sources=[
                dict(id='0',excerpts={'0-4':BASIS})]),{},2400,.6)
        first = self.plan('once')
        newsroom_ask(first,send,bank)(*args)
        self.assertIn('切り口の候補',send.call_args.args[1])
        speech.prepared(self.store,SLOT,first,self.lines,draft='once')
        second = self.plan('different')
        newsroom_ask(second,send,bank)(*args)
        self.assertEqual(send.call_count,2)
        self.assertNotEqual(send.call_args_list[0].args[1],send.call_args.args[1])
        self.assertNotIn(WHY,send.call_args.args[1])
        reopened = article_from(article_json(first))
        newsroom_ask(reopened,send,bank)(*args)
        self.assertEqual(send.call_count,2)

    def test_not_ready_is_never_treated_as_promotion(self):
        from ravora.japanese_news_bank import Bank
        bank = Bank(self.store.path.parent/'news.db',speech_store=self.store)
        with self.assertRaisesRegex(ValueError,'RAY_NEWS_NOT_PROMOTED'):
            bank.promote(SLOT,'missing',1,self.plan('not-ready'))
        self.assertEqual(speech.Choice.decode(self.plan('next').speech_plan).recent,0)

    def test_incomplete_or_reversed_reason_cannot_head_the_view(self):
        from ravora.luna_brief import _review
        data = dict(lines=[dict(kind='view')]*3)
        for tags in (('事実誤り','理由','判断'),('理由','判断','仮定'),('判断','理由','仮定')):
            result = dict(verdict={f'id{i}':tag for i,tag in enumerate(tags)},
                          reason_index=tags.index('理由'),coherent=True)
            self.assertEqual(bool(_review(lambda *_:result,data,300,.1,structured=True)),tags[0]=='判断')


class PlayedSpeech(TestCase):
    def setUp(self):
        import time
        from ravora.comments import CommentInbox
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.now = time.time()
        self.store = MemoryStore(self.base/'voice.db')
        self.inbox = CommentInbox(self.store,scope='cloud')

    def spoken(self, turn, source, *, reply='内緒の話は楽しいわね。', data=None, played=True, claimed=True, clip=None):
        from ravora.comments import Comment
        post = Comment(source,self.inbox.session,turn,'ray' if source=='ray-initiative' else 'unique-private',
                       'テストの名前','こちらは入力です。', self.now)
        if source == 'ray-initiative':
            self.assertIsNotNone(self.inbox.claim_idle_initiative(post))
        else:
            self.assertEqual(self.inbox.put(post),'queued')
            self.assertEqual(self.inbox.take()['receipt'],post.receipt)
        self.assertTrue(self.inbox.bind(post.receipt,turn))
        self.store.start(turn,'cloud:'+post.viewer,post.text,developer_id='unique-private')
        self.store.finish(turn,reply,'completed',data or {})
        if claimed:
            stub = self.base/'claimed'
            stub.write_bytes(b'test')
            self.store.record_utterance(turn,0,clip or reply,stub,1)
            self.store.chunk_claimed(turn,0)
        if played:
            self.assertTrue(self.store.played(turn,scope='cloud',developer_id='unique-private',relationship_enabled=False))
            self.assertTrue(self.store.played(turn,scope='cloud'))
        self.inbox.finish(post.receipt,'played' if played else 'cancelled')
        return post

    def test_only_acknowledged_clip_affects_voice(self):
        self.spoken('partial','developer',clip='ここは聞こえたのよ。')
        with self.store.connect() as db:
            raw = db.execute("SELECT features FROM ray_speech_history WHERE turn_id='partial'").fetchone()[0]
        self.assertEqual(json.loads(raw)['endings'],['のよ'])
        self.assertNotIn('わね',raw)
        self.assertNotIn('聞こえ',raw)

    def test_expired_turn_is_ignored_before_periodic_purge(self):
        from unittest.mock import patch
        from ravora.developer_identity import viewer_key
        self.spoken('expired','developer')
        owner='cloud:'+viewer_key('developer','unique-private')
        with self.store.connect() as db:
            limit=db.execute('SELECT expires_at FROM source_events').fetchone()[0]
            with patch('time.time',return_value=limit):
                self.assertIsNone(speech.conversation_choice(db,owner=owner))

    def test_voice_reply_reuses_one_choice_until_next_turn(self):
        from types import SimpleNamespace as Obj
        from ravora.fast_voice import FastVoiceSession
        config = Obj(memory_enabled=True,developer_id='unique-private',mode='cloud')
        session = Obj(key='a',mock=False,s=config,initiative=False,store=self.store,luna=None,
                      prompts={'ja-JP':'日本語','en-US':'English'},spoken_prompt=None)
        prompt = FastVoiceSession.reply_prompt
        self.assertEqual(prompt(session,'ja-JP','入力',spoken=True),'日本語')
        self.spoken('prior','developer')
        self.assertEqual(prompt(session,'ja-JP','続き',spoken=True),'日本語')
        session.key='b'
        updated = prompt(session,'ja-JP','入力',spoken=True)
        self.assertIn('女性の話し言葉',updated)
        self.assertNotIn('内緒',updated)
        self.assertEqual(prompt(session,'ja-JP','訂正',spoken=False),updated)
        self.assertEqual(prompt(session,'en-US','test',spoken=True),'English')
        session.s.memory_enabled=False
        self.assertEqual(prompt(session,'ja-JP','次',spoken=True),'日本語')

    def test_dedicated_voice_does_not_load_a_shared_style(self):
        from types import SimpleNamespace as Obj
        from unittest.mock import Mock
        from ravora.fast_voice import FastVoiceSession
        config = Obj(memory_enabled=True,developer_id='unique-private',mode='cloud')
        store = Mock()
        session = Obj(key='a',mock=False,s=config,initiative=False,store=store,luna=object(),
                      prompts={'ja-JP':'日本語'},spoken_prompt=None)
        for spoken in (True, False):
            self.assertEqual(FastVoiceSession.reply_prompt(session,'ja-JP','入力',spoken=spoken),'日本語')
        store.connect.assert_not_called()

    def test_private_style_is_scoped_and_removed(self):
        from ravora.developer_identity import viewer_key
        post=self.spoken('first','developer')
        self.spoken('new','developer',played=False)
        self.spoken('no-audio','developer',claimed=False)
        self.spoken('mock','developer-mock')
        with self.store.connect() as db:
            owner='cloud:'+viewer_key('developer','unique-private')
            self.assertEqual(speech.choose(db,owner=owner).recent,1)
            self.assertEqual(speech.choose(db,owner='another').recent,0)
            self.assertEqual(speech.choose(db).recent,0)
            self.assertEqual(db.execute('SELECT turn_id FROM ray_speech_history').fetchall(),[('first',)])
            saved=db.execute('SELECT features FROM ray_speech_history').fetchone()[0]
            self.assertIn('わね',saved)
            self.assertNotIn('内緒',saved)
            self.assertNotIn('unique-private',saved)
            self.store.remove_source(db,post.receipt,self.now+1)
            self.assertEqual(speech.choose(db,owner=owner).recent,0)

    def test_broadcast_ack_and_sample_evidence(self):
        from ravora.studio_observations import StudioObservations
        obs = StudioObservations(self.inbox,'twitch',True,'twitch',sample_rate=48000,fps=30)
        try:
            for turn in ('cancel','no-audio','short','heard','reply','tier','unrelated'):
                viewer=turn=='reply'
                article=dict(topic_key='図書館', check='ja-news/view/ray-0', evidence_sha256='7'*64)
                if turn=='unrelated':
                    article['check']='ja-news/report/what-0'
                data=dict(conversation_series=dict(article=article))
                if turn=='tier':
                    data=dict(desk=dict(kind='tier'))
                self.spoken(turn,'twitch' if viewer else 'ray-initiative',
                            data=data,played=turn!='cancel')
                with self.store.connect() as db:
                    if viewer:
                        db.execute("UPDATE studio_inputs SET reply_kind='individual' WHERE turn_id=?",(turn,))
                    else:
                        db.execute("""INSERT INTO studio_program_units(turn_id,session,phase,opened)
                                      VALUES(?,?,'discussion',?)""",(turn,self.inbox.session,self.now))
                        obs.close_program_unit(turn,0 if turn=='no-audio' else 20,False)
                obs.first_signal(turn,None,10,self.now)
                obs.end_signal(turn,10 if turn=='short' else 30,self.now+1)
                if turn=='heard':
                    obs.end_signal(turn,30,self.now+1)
        finally:
            obs.close(50,'stopped')
        self.assertEqual((obs.failed,obs.dropped),(0,0))
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT turn_id,channel FROM ray_speech_history ORDER BY id').fetchall(),
                             [('heard','news'),('reply','viewer'),('tier','tier')])
            plan=speech.choose(db,topic=speech.digest('図書館'))
            self.assertEqual((plan.recent,plan.related),(3,1))
            self.assertNotEqual(speech.luna_phrasing.STYLES[plan.ending][0],'わね')
            self.assertEqual(plan.evidence,('7'*64,))
