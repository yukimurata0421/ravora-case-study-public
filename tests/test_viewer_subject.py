from dataclasses import replace
import json
from pathlib import Path
import tempfile
import time
import unittest

from ravora.comments import Comment, CommentInbox
from ravora.conversation import MemoryStore
from ravora.gemini_memory import GEMINI_POLICY, GeminiMemoryExtractor, GeminiExtraction
from ravora.memory_worker import MemoryWorker
from ravora.providers import ProviderError
from ravora.ray_character import CharacterError, studio_public_wire, studio_wire_schema
from ravora.semantic_memory import EPISODE_POLICY
from ravora.settings import ProviderSettings
from ravora.twitch_banter import mode_for
from ravora.twitch_recall import asks_for_memory
from ravora.viewer_subject import QUESTIONS, clarification_for, confirmation_answer, supports_subject, viewer_selection
from test_gemini_memory import HTTP, item, response

REQUEST = '兄も私も準備してる。来月引っ越すから覚えておいて。'
QUOTE = '来月引っ越すから覚えておいて'
Q = QUESTIONS['which_person']['ja']


class ViewerSubjectTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = MemoryStore(Path(temp.name)/'memory.sqlite3')
        self.inbox = CommentInbox(self.store, scope='cloud')
        self.addCleanup(self.inbox.close)
        self.settings = replace(ProviderSettings(), mode='cloud', api_enabled=True, memory_api_enabled=True,
                                gemini_key='fixture', memory_extractor='gemini')
        self.count = 0

    def played(self, text, reply, viewer='v', stream='s', policy=GEMINI_POLICY, metrics=None):
        self.count += 1
        turn = str(self.count)
        c = Comment('twitch',stream,turn,viewer,'Guest',text,time.time())
        self.assertEqual(self.inbox.put(c),'queued')
        self.assertTrue(self.inbox.bind(self.inbox.take()['receipt'],turn))
        self.store.start(turn,'cloud:'+c.viewer,text)
        self.store.finish(turn,reply,'completed',metrics or {})
        self.store.played(turn,scope='cloud',memory_policy=policy,memory_model='gemini-fixture')
        self.inbox.finish(c.receipt,'played')
        return c

    def worker(self, http):
        worker = MemoryWorker(self.store,self.settings,extractor=GeminiMemoryExtractor(self.settings,http))
        self.addCleanup(worker.close)
        return worker

    def test_both_remote_extractors_require_viewer_as_subject(self):
        snack = 'i see, paranoid over snacks'
        for policy in (GEMINI_POLICY, EPISODE_POLICY):
            if policy == GEMINI_POLICY:
                note = item('paranoid over snacks', 'The viewer is paranoid over snacks.')
            else:
                note = dict(evidence_quote='paranoid over snacks',subject_quote='snacks',state_quote='',time_quote='',
                            event_state='unknown',tags=['snacks'],sensitivity='non_sensitive',relation='new',previous_memory_id='')
            for who in ('viewer','ray','other','uncertain'):
                with self.subTest(policy=policy,who=who):
                    transport = HTTP(response([{**note,'report_subject':who}]))
                    extraction = GeminiMemoryExtractor(self.settings,transport)
                    self.assertEqual(extraction.extract_job(dict(text=snack,policy=policy)).candidates,())
            missing = dict(note); missing.pop('report_subject',None)
            with self.assertRaises(ProviderError):
                GeminiMemoryExtractor(self.settings,HTTP(response([missing]))).extract_job(dict(text=snack,policy=policy))

    def test_each_claim_gets_its_own_subject(self):
        text = 'I like coffee. You like green tea.'
        notes = [item('I like coffee','The viewer likes coffee.'),item('You like green tea','The viewer likes green tea.')]
        result = GeminiMemoryExtractor(self.settings,HTTP(response(notes))).extract_job({'text':text})
        self.assertEqual([m.summary for m in result.candidates], ['The viewer likes coffee.'])
        for who in ('ray','other','uncertain'):
            self.assertEqual(GeminiMemoryExtractor(self.settings,HTTP(response([item(report_subject=who)])))
                             .extract_job({'text':item()['evidence_quote']}).candidates,())

    def test_ordinary_dialogue_and_clear_ellipsis(self):
        recent = [('user','二人とも明日は発表だね。'),('model','君と私が順番に話すよ。')]
        self.assertEqual(clarification_for('緊張しそう。',recent),'ray_or_viewer')
        self.assertEqual(clarification_for(REQUEST,[]),'which_person')
        self.assertEqual(clarification_for('当選したって。誰宛にお祝いを書けばいい？',
                         [('user','店長と新入りがそれぞれ応募した。'),('model','一人だけ当たるんだね。')]),'which_person')
        for msg,hist in [('私は緊張しそう。',recent),('緊張しそう。',[*recent,('model','二人とも発表だね。君はどう？')]),
                         ('紅茶。',[('model','君は何が飲みたい？')]),('wdym?',recent)]:
            self.assertIsNone(clarification_for(msg,hist))
        self.assertEqual(mode_for('wdym you run?'),'plain')
        self.assertFalse(asks_for_memory('wdym?'))
        self.assertFalse(asks_for_memory('Please remember that I like tea.'))
        self.assertTrue(asks_for_memory('Do you remember that interview?'))
        self.assertIsNone(confirmation_answer('私だよ',[]))
        self.assertIn('君',confirmation_answer('私だよ',[('model',Q)])['ja'])
        self.assertIn('me',confirmation_answer('You, Ray.',[('model','Who is that about?')])['en'])

    def test_ownership_uses_source_clause_for_clipped_quotes(self):
        text = 'My cousin plays the oboe and I paint murals on weekends.'
        self.assertFalse(supports_subject('viewer','plays the oboe',text))
        self.assertTrue(supports_subject('viewer','paint murals on weekends',text))
        self.assertFalse(supports_subject('viewer','洋服を縫っている','姉が洋服を縫っている。'))
        self.assertFalse(supports_subject('viewer','Extra ice','Extra ice, please.'))
        self.assertFalse(supports_subject('viewer','大きいほう','大きいほう！'))
        self.assertTrue(supports_subject('viewer','I always order cocoa','I always order cocoa.'))
        request = 'My sister and I both play. Please remember that the gallery opens in May.'
        self.assertFalse(supports_subject('viewer','both play',request,confirmed=True))
        self.assertTrue(supports_subject('viewer','the gallery opens in May',request,confirmed=True))

    def test_people_and_choices_are_distinct(self):
        recent = [('user','姉と私は別々の課題を提出した。'),('model','結果は明日だね。')]
        self.assertEqual(clarification_for('通ったって。誰宛に書こう？',recent),'which_person')
        self.assertIsNone(clarification_for('姉が選ばれたよ。どう祝おう？',recent))
        self.assertIsNone(clarification_for('ペンと鉛筆ならどちらが好き？',recent))
        offer = [('model','君は広い席と狭い席のどっちがいい？')]
        self.assertIn('君は広い',viewer_selection('広いほう！',offer)['ja'])
        self.assertIsNone(viewer_selection('赤いほう！',offer))

    def test_model_cannot_voice_a_guess_on_an_ambiguous_studio_frame(self):
        route=('en',.8,None)
        def unpack(frame, pinned=route):
            return json.loads(studio_public_wire(json.dumps(frame), subject_route=pinned))['public_output']['speech']
        frame=dict(s='They are moving together.',e='neutral',m='none',l='ja',c=.99,a='which_person')
        self.assertEqual(unpack(frame),Q)
        self.assertEqual(unpack(frame|{'a':'ray_or_viewer','l':'und','c':0}),QUESTIONS['ray_or_viewer']['en'])
        self.assertEqual(unpack(frame|{'a':'clear'}),frame['s'])
        self.assertIn('a',studio_wire_schema(subject_routing=True)['required'])
        with self.assertRaises(CharacterError):unpack(frame|{'a':'guess'})
        frame.pop('a')
        with self.assertRaises(CharacterError):unpack(frame)

    def test_request_then_confirmation_commits_only_with_both_sources(self):
        w = self.worker(HTTP(response([item(QUOTE,'視聴者は来月引っ越す予定。',tags=['引越し'])])))
        first = self.played(REQUEST,Q)
        self.assertTrue(w.wait_for(first.viewer))
        self.assertEqual(len(w.extractor.http.calls),0)
        with self.store.connect() as db:
            self.assertEqual(db.execute('select status,reason from memory_jobs').fetchone(),('skipped','SUBJECT_UNRESOLVED'))
        second = self.played('私だよ。','そっか、君のことね。')
        self.assertTrue(w.wait_for(second.viewer))
        data = json.loads(w.extractor.http.calls[0][2]['contents'][0]['parts'][0]['text'])
        self.assertEqual((data['viewer_message'],data['viewer_confirmation']),(QUOTE,second.text))
        with self.store.connect() as db:
            rows = db.execute('select event_id,quote_start,quote_end from memory_sources').fetchall()
            self.assertEqual(set(rows),{(first.receipt,REQUEST.index(QUOTE),REQUEST.index(QUOTE)+len(QUOTE)),(second.receipt,0,len(second.text))})
            self.store.remove_source(db,first.receipt,time.time())
        self.assertEqual(self.store.search_memory(second.viewer,'',scope='cloud'),[])

    def test_played_continuation_stays_in_history_but_is_excluded_from_extraction(self):
        w = self.worker(HTTP(response([item(QUOTE,'視聴者は来月引っ越す予定。',tags=['引越し'])])))
        self.played(REQUEST,Q)
        base = 'そっか、君のことね。'
        spoken = base+' 何がいちばん楽しみ？'
        event = self.played('私だよ。',spoken,metrics={'subject_confirmation':{'acknowledgment':base}})
        self.assertTrue(w.wait_for(event.viewer))
        self.assertEqual(len(w.extractor.http.calls),1)
        data = json.loads(w.extractor.http.calls[0][2]['contents'][0]['parts'][0]['text'])
        self.assertEqual((data['viewer_message'],data['viewer_confirmation'],data['assistant_reply']),
                         (QUOTE,event.text,base))
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT reply FROM conversation_turns WHERE turn_id='2'").fetchone(),(spoken,))
            self.assertEqual(db.execute('SELECT count(*) FROM memory_sources').fetchone(),(2,))

    def test_other_viewer_stream_or_intervening_message_cannot_confirm(self):
        w = self.worker(HTTP(response([])))
        first = self.played(REQUEST,Q)
        self.assertTrue(w.wait_for(first.viewer))
        for owner,stream in [('someone-else','s'),('v','other-stream')]:
            other = self.played('Me.','Understood.',owner,stream)
            self.assertTrue(w.wait_for(other.viewer))
        self.played('Me.','Understood.','someone-else','s')
        self.played('別の話にしよう','そうだね。')
        last = self.played('私だよ。','そっか。')
        self.assertTrue(w.wait_for(last.viewer))
        self.assertEqual(len(w.extractor.http.calls),1)
        self.assertNotIn('viewer_confirmation',w.extractor.http.calls[0][2]['contents'][0]['parts'][0]['text'])

    def test_revocation_after_claim_prevents_dispatch_or_commit(self):
        first = self.played(REQUEST,Q)
        job = self.store.claim_memory_job('cloud',policy=GEMINI_POLICY)
        self.store.complete_memory_job(job,GeminiExtraction())
        self.played('私だよ。','そっか。')
        job = self.store.claim_memory_job('cloud',policy=GEMINI_POLICY)
        self.assertEqual(job['confirmation_context'],(first.receipt,REQUEST))
        key = self.store.prepare_memory_call(job)
        with self.store.connect() as db:self.store.remove_source(db,first.receipt,time.time())
        self.assertFalse(self.store.dispatch_memory_call(job,key))
        self.assertFalse(self.store.complete_memory_job(job,GeminiExtraction()))
