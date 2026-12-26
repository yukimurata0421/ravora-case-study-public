"""日本語枠の代替接続で、記事判定の待ち合わせと送信境界を通す。"""
import importlib.util
import unittest
if not importlib.util.find_spec('av') or not importlib.util.find_spec('numpy') or not importlib.util.find_spec('requests'):
    raise unittest.SkipTest('Install the youtube-live extra for this integration test.')

import json
import threading
import time
import unittest
from unittest.mock import patch

import test_luna_full as fixture
from ravora import air_reference as air
from ravora.llm.openai import chat
from ravora.providers import JevReaction, ProviderError
from ravora.luna_live import Settings


class Similarity:
    """単独テストでは実ファイル不要。2つの記事をあえて競合させる。"""
    def similarities(self, lines, text):
        return {line:.84 for line in lines}

    def close(self):
        pass


class Reaction:
    def __init__(self, label='n1'):
        self.label = label
        self.requests = []
        self.wait = None
        self.called = threading.Event()

    def json(self, url, headers, payload):
        self.requests.append(payload)
        self.called.set()
        if self.wait:
            self.wait.wait(2)
        if self.label=='error':
            raise ProviderError('PROVIDER_CONNECTION_FAILED')
        result = {}
        for k,q in payload['questions'].items():
            if q['type']=='noul':
                result[k]=dict(type='noul',noul=.9 if k=='joy' else .1)
            elif k=='news_reference' and self.label!='omit':
                options=q['criteria']
                label='n1' if self.label=='weak' else self.label
                score=.65 if self.label=='weak' else .95
                result[k]=dict(type='choice',choice=label,confidence=score,
                               probabilities={v:score if v==label else (1-score)/(len(options)-1) for v in options})
            elif k=='viewer_memory':
                result[k]=dict(type='choice',choice='none',confidence=1,
                               probabilities={v:int(v=='none') for v in q['criteria']})
        return dict(model=payload['model'],answers=result,usage=dict(input_tokens=2700,output_tokens=0,total_tokens=2700))


class Integration(unittest.TestCase):
    post = fixture.Complete.post
    played_news = fixture.Complete.played_news
    calls = fixture.Complete.calls

    def setUp(self):
        fixture.Complete.setUp(self)
        self.clock.return_value+=80
        self.face = Reaction()
        self.control.reaction = JevReaction(self.control.s, self.face)
        self.control.reaction.expressive = True
        self.live.article_index = Similarity()
        self.clock.return_value-=45
        self.old = self.played_news()
        self.clock.return_value+=45
        stamp=time.time()-1
        self.new='映画の撮影が始まりました。'
        self.store.start('later','cloud:ray','番組',usage_session=self.session)
        self.store.finish('later',self.new,'completed',dict(conversation_series=dict(article=dict(sentence=1))))
        with self.store.connect() as db:
            db.execute("UPDATE conversation_turns SET played=1 WHERE turn_id='later'")
            db.execute("""INSERT INTO studio_inputs(receipt,session,source,viewer,published,received,
                status,turn_id,first_written,last_written,played_at) VALUES('j',?,'ray-initiative',
                'local',?,?,'played','later',?,?,?)""",(self.session,stamp-3,stamp-3,stamp-2,stamp,stamp))
            db.execute("""INSERT INTO studio_program_units(turn_id,session,phase,opened,completed,clip_samples,topic_key)
                VALUES('later',?,'discussion',?,0,4800,'film')""",(self.session,stamp-2))
            db.execute("""INSERT INTO utterances(utterance_id,turn_id,chunk_index,text,duration_seconds,
                status,created_at,playback_ack_at) VALUES('second','later',0,?,1,'playback_acknowledged',?,?)""",
                       (self.new,stamp-2,stamp))
        self.chat.outputs=[fixture.answer('公園の桜は週末に見頃を迎えそうね。')]

    tearDown = fixture.Complete.tearDown

    def start(self, text='お花見は何曜日がいいかな？'):
        t=self.post(text)
        t.start_workers()
        return t

    def join(self,t):
        for worker in t.aux:
            worker.join(timeout=3)
            self.assertFalse(worker.is_alive())
        self.assertEqual(len(self.face.requests),1)
        with self.store.connect() as db:
            self.assertEqual(db.execute("""select count(*) from provider_calls where turn_id='turn'
                and provider='jev' and operation='reaction' and attempted=1""").fetchone(),(1,))

    def data(self):
        self.assertEqual(len(self.chat.requests),1)
        return json.loads(json.loads(self.chat.requests[0])['input'][-1]['content'][0]['text'])

    def test_bundle_one_reaction_one_reply(self):
        t=self.start()
        self.join(t)
        self.assertFalse(t.producer_error,t.producer_error)
        sent=self.face.requests[0]
        self.assertIn('news_reference',sent['questions'])
        self.assertIn('joy',sent['questions'])
        self.assertIn('empathy',sent['questions'])
        state=json.loads(sent['state'])
        self.assertEqual(state['current_message'],t.comment)
        self.assertEqual(state['aired_news']['n1']['excerpt'],[self.old])
        self.assertEqual(self.data(),dict(message=t.comment,aired=[self.old]))
        self.assertEqual(t.metrics['article_reference']['route'],'jev')
        self.assertEqual(t.metrics['provider_requests'],2)
        self.assertNotIn('112233',sent['state'])
        self.assertNotIn('Guest',sent['state'])
        self.assertNotIn('news_reference',json.dumps(t.metrics))

    def test_direct_ordinal_does_not_wait(self):
        self.face.wait=threading.Event()
        try:
            t=self.start('一つ前の記事はいつ頃の話？')
            self.assertTrue(self.face.called.wait(1))
            t.aux[0].join(timeout=1)
            self.assertFalse(t.aux[0].is_alive())
            self.assertEqual(self.data()['aired'],[self.old])
            self.assertEqual(t.metrics['article_reference']['wait_ms'],0)
            self.assertNotIn('news_reference',self.face.requests[0]['questions'])
        finally:
            self.face.wait.set()
        self.join(t)

    def test_matching_term_no_extra_question(self):
        t=self.start('さっきの公園の見頃は週末なの？')
        self.join(t)
        self.assertEqual(self.data()['aired'],[self.old])
        self.assertNotIn('news_reference',self.face.requests[0]['questions'])
        self.assertEqual(t.metrics['article_reference']['route'],'local')

    def check_clarification(self,label):
        self.face.label=label
        self.chat.outputs=[fixture.answer('どのニュースのことか教えてくれる？')]
        t=self.start()
        self.join(t)
        self.assertNotIn('aired',self.data())
        self.assertIn('聞き返し',self.chat.requests[0].decode())
        self.assertFalse(t.producer_error,t.producer_error)
        self.assertEqual(t.metrics['article_reference']['route'],'unclear')
        if label!='error':
            self.assertIsNotNone(t.metrics['reaction_ms'])

    def test_no_selection_keeps_expression(self):
        self.check_clarification('omit')

    def test_low_confidence(self):
        self.check_clarification('weak')

    def test_no_retry_on_jev_failure(self):
        self.check_clarification('error')

    def test_timeout_unblocks_no_reuse_on_late_jev(self):
        self.face.wait=threading.Event()
        self.chat.outputs=[fixture.answer('どのニュースのことか教えてくれる？')]
        try:
            with patch.object(air,'WAIT_SECONDS',.2):
                t=self.start()
                self.assertTrue(self.face.called.wait(1))
                t.aux[0].join(timeout=1)
                self.assertFalse(t.aux[0].is_alive())
                self.assertNotIn('aired',self.data())
        finally:
            self.face.wait.set()
        self.join(t)
        self.assertEqual(t.metrics['article_reference']['route'],'timeout')
        with self.store.connect() as db:
            self.assertFalse(chat.context(db,self.live,t).aired)

    def test_cancelled_after_jev_before_luna(self):
        def cancel():
            with self.store.connect() as db:
                db.execute("UPDATE utterances SET status='cancelled' WHERE turn_id='item'")
        self.chat.before=cancel
        t=self.start()
        self.join(t)
        self.assertFalse(self.chat.requests or self.lines)

    def test_removed_after_luna(self):
        def remove():
            with self.store.connect() as db:
                db.execute("UPDATE source_events SET is_deleted=1 WHERE id=?",(self.receipt,))
        self.chat.after=remove
        t=self.start()
        self.join(t)
        self.assertEqual(self.data()['aired'],[self.old])
        self.assertFalse(self.lines)

    def test_inactive_config_preserves_legacy(self):
        self.live.article_index=None
        t=self.start('さっきの公園の見頃は週末なの？')
        self.join(t)
        self.assertEqual(self.data()['aired'],[self.new])
        self.assertNotIn('news_reference',self.face.requests[0]['questions'])

    def test_recheck_before_jev(self):
        t=self.post('お花見に行くならいつ頃？')
        t.viewer_tone='chat'
        plan=air.prepare(self.live,t)
        self.assertTrue(plan.offers)
        with self.store.connect() as db:
            db.execute("UPDATE utterances SET status='cancelled' WHERE turn_id='item'")
        self.assertIsNone(plan.offer(t))

    def test_no_jev_after_removal_before_dispatch(self):
        t=self.post('お花見に行くならいつ頃？')
        t.article_reference=air.prepare(self.live,t)
        self.assertTrue(t.article_reference.offers)
        with self.store.connect() as db:
            db.execute("UPDATE source_events SET is_deleted=1 WHERE id=?",(self.receipt,))
        t.react()
        self.assertTrue(t.article_reference.ready.is_set())
        self.assertFalse(self.face.requests)

    def test_uncertain_reply_cannot_assert_a_fact(self):
        self.face.label='unclear'
        t=self.start()
        self.join(t)
        self.assertNotIn('aired',self.data())
        self.assertFalse(self.lines)

    def test_model_load_is_scoped_to_approved_public_articles(self):
        from dataclasses import replace
        from contextlib import ExitStack
        from ravora.luna_program import JapaneseProgram
        settings=replace(self.config,article_reference_model=self.root)
        with patch.object(air,'Index') as loader,patch.object(self.control,'luna_live',None):
            for approved in (False,True):
                with ExitStack() as stack:
                    program=JapaneseProgram(self.store,self.program.slot,settings,allow_article_text=approved)
                    svc=program.attach(stack,self.pipe,transport=fixture.Connection)
                    self.assertEqual(svc.article_index is not None,approved)
            loader.assert_called_once_with(self.root)
            loader.return_value.close.assert_called_once_with()

    def test_memory_question_stays_local(self):
        t=self.start('さっきの話は何だった？')
        for th in t.aux:
            th.join(timeout=2)
        self.assertTrue(t.private_reply)
        self.assertFalse(self.face.requests or self.chat.requests)
        self.assertIsNone(t.article_reference)

    def test_greeting_keeps_parallel_route(self):
        self.chat.outputs=[fixture.answer('こんばんは。今日もゆっくりしていってね。')]
        t=self.start('こんばんは！')
        self.join(t)
        self.assertIsNone(t.article_reference)
        self.assertNotIn('news_reference',self.face.requests[0]['questions'])

    def test_model_config_is_opt_in_and_requires_public_route(self):
        path=self.root/'luna.json'
        raw=dict(key_file=str(self.config.key_file),tier=True,viewer=True,hour_microusd=5000,
                 day_microusd=10000,total_microusd=15000)
        path.write_text(json.dumps(raw))
        self.assertIsNone(Settings.read(path).article_reference_model)
        raw['article_reference_model']=str(self.root)
        path.write_text(json.dumps(raw))
        with self.assertRaises(ValueError):
            Settings.read(path)
        raw['public_interactions']=True
        path.write_text(json.dumps(raw))
        self.assertEqual(Settings.read(path).article_reference_model,self.root)
        raw['article_reference_model']='relative'
        path.write_text(json.dumps(raw))
        with self.assertRaises(ValueError):
            Settings.read(path)

    def test_coexist_with_memory_selection(self):
        data={'n0':dict(stories_back=0,excerpt=[self.new]),'n1':dict(stories_back=1,excerpt=[self.old])}
        v=self.control.reaction.classify('お花見のこと？',viewer_memories=[dict(summary='趣味は水泳。',memory_id='abc')],
                                       aired_news=data)
        self.assertEqual(v['reaction'],'joy')
        self.assertEqual(v['_news_reference'],'n1')
        self.assertIsNone(v['semantic'].get('memory_id'))
        self.assertIn('viewer_memory',self.face.requests[0]['questions'])
