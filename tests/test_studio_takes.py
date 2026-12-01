import json
import time
from dataclasses import replace
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, RLock
from types import SimpleNamespace
import unittest
from uuid import uuid4

from ravora import studio_take
from ravora.comments import Comment, CommentInbox
from ravora.conversation import MemoryStore, SpeechController
from ravora.developer_http import RequestError
from ravora.providers import GeminiText
from ravora.settings import ProviderSettings
from ravora.studio_operator import HOST, bind_turn
from ravora.studio_text import submit
from support import Reaction, Speech
from test_spoken_language import Replies
from test_twitch_voice_routing import envelope
import test_studio_text


@unittest.skipUnless(test_studio_text.HAS_MEDIA, "studio extra required")
class TakeHTTPTests(unittest.TestCase):
    setUp = test_studio_text.StudioTextTests.setUp

    def request(self, data=None, *, secret='fixture', key=None):
        conn = HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
        try:
            conn.request('GET' if data is None else 'POST', '/v1/host/take', json.dumps(data) if data else None,
                         {'Authorization':'Bearer '+secret, 'Content-Type':'application/json','X-Input-ID':key or uuid4().hex})
            response = conn.getresponse()
            return response.status, json.load(response)
        finally:
            conn.close()

    def test_authenticated_compare_and_start_and_idempotent_retry(self):
        _, initial = self.request()
        self.assertEqual(initial['number'], 0)
        data = dict(session=initial['session'], previous=0)
        key = uuid4().hex
        self.assertEqual(self.request(data, secret='invalid')[0], 401)
        self.assertEqual(self.request(data | {'session':'different'})[0], 409)
        self.assertEqual(self.request(data, key=key), (200, initial | {'number':1}))
        self.assertEqual(self.request(data, key=key), self.request())
        self.assertEqual(self.request(data)[0], 409)
        self.assertEqual(self.request(data | {'previous':1})[1]['number'], 2)
        self.assertEqual(self.request(data, key=key)[1]['number'], 2)


class TakeTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.store = MemoryStore(root / 'studio.sqlite3')
        self.inbox = CommentInbox(self.store, scope='cloud')
        self.program = SimpleNamespace(pipeline=SimpleNamespace(inbox=self.inbox,paused_reason=''),
                                       lock=RLock(),stopped=Event(),slot_draining=False)

    def start(self, previous):
        return studio_take.start(self.program, uuid4().hex, self.inbox.session, previous)

    def enter(self, question):
        self.assertEqual(submit(self.program,uuid4().hex,question)['status'],'queued')
        row = self.inbox.take()
        tid = uuid4().hex
        self.assertTrue(self.inbox.bind(row['receipt'],tid))
        self.store.start(tid,'cloud:'+HOST,question)
        return row,tid

    def finish(self, row, tid, answer):
        self.store.finish(tid,answer,'completed',{})
        self.store.played(tid,scope='cloud',memory_enabled=False)
        self.inbox.finish(row['receipt'],'played')

    def test_bound_at_admission_and_only_played_sources_are_visible(self):
        old,tid=self.enter('A cafe on the moon')
        with self.assertRaisesRegex(RequestError,'HOST_COMMENT_BUSY'):
            self.start(0)
        self.finish(old,tid,'The old cafe.')
        self.assertIsNone(studio_take.for_turn(self.store,tid))
        self.start(0)
        first,tid=self.enter('Call it The Red Cup.')
        self.finish(first,tid,'A red sign!')
        self.start(1)
        second,tid=self.enter('Call it Blue Kettle.')
        self.finish(second,tid,'Great name!')
        _,tid=self.enter('Where are we?')
        take=studio_take.for_turn(self.store,tid)
        history=lambda:self.store.history('cloud:'+HOST,10,turn_id=tid,take=take,verbatim=True)
        self.assertEqual(history(),[('user','Call it Blue Kettle.'),('model','Great name!')])
        with self.store.connect() as db:
            external_id, = db.execute('SELECT message_id FROM comment_inbox WHERE receipt=?',(second['receipt'],)).fetchone()
        self.inbox.remove('live-host',self.inbox.session,external_id)
        self.assertEqual(history(),[])
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM conversation_turns').fetchone()[0],4)

    def test_upgrade_preserves_existing_turns_and_starts_without_a_take(self):
        from ravora.database import Database, MIGRATIONS
        root = Path(self.enterContext(TemporaryDirectory()))
        earlier = root/'migrations'
        earlier.mkdir()
        for migration in MIGRATIONS.glob('*.sql'):
            if int(migration.name[:3]) < 37:
                (earlier/migration.name).write_bytes(migration.read_bytes())
        path = root/'old.sqlite3'
        old = Database(path, migrations=earlier)
        with old.connect() as db:
            db.execute("""INSERT INTO conversation_turns(id,viewer,comment,reply,status,played,started)
                          VALUES('before','host','hello','welcome','completed',1,'fixture')""")
        current = Database(path)
        with current.connect() as db:
            self.assertEqual(db.execute("SELECT reply FROM conversation_turns WHERE id='before'").fetchone(),('welcome',))
            self.assertEqual(db.execute('SELECT count(*) FROM studio_takes').fetchone(),(0,))

    def test_model_request_keeps_current_question_and_seven_turns_back_only_in_this_take(self):
        self.start(0)
        old,tid = self.enter('Call our place Scarlet Saucer. We only have cherries.')
        self.finish(old,tid,'Cherries for Scarlet Saucer!')
        self.start(1)
        for n in range(1,9):
            question = 'Our shop is Sleepy Kettle.' if n==2 else f'Order {n} is ready.'
            answer = 'Right, Yuki!' if n==8 else f'Table {n}, coming up!'
            row,tid = self.enter(question)
            self.finish(row,tid,answer)

        question = 'Closing time! Can you mention our cafe by name?'
        submit(self.program,uuid4().hex,question)
        row = self.inbox.take()
        tid = uuid4().hex
        self.assertTrue(self.inbox.bind(row['receipt'],tid))
        s = replace(ProviderSettings(),mode='cloud',api_enabled=True,character_enabled=True,
                    memory_enabled=True,memory_extractor='local_rules',monthly_reply_llm_usd=5,
                    gemini_model='gemini-3.5-flash-lite')
        http = Replies([envelope('en',1,'Thanks for visiting Sleepy Kettle, Yuki!')])
        model = GeminiText(s,http)
        bind_turn(model,self.inbox,row['receipt'],'yuki')
        voices = {k:Speech() for k in ('ja','en')}
        for k,voice in voices.items():
            voice.local,voice.voice,voice.streams_program_pcm = True,k+'-fixture',True
        controller = SpeechController(s,self.store,self.store.path.parent,
                                      providers=(model,Reaction(),voices['en']))
        controller.language_voices = voices
        self.addCleanup(controller.memory_worker.close)
        events=[]
        metrics=controller.run(question,HOST,tid,events.append,Event())
        self.assertEqual(events[-1]['kind'],'complete')
        self.assertEqual(metrics['studio_take'],{'number':2,'history_replies':8})
        payload=http.calls[0][2]
        self.assertIn(studio_take.ANSWER_FIRST,payload['systemInstruction']['parts'][0]['text'])
        messages=payload['contents']
        self.assertEqual(messages[-1]['parts'][-1]['text'],question)
        self.assertIn('Sleepy Kettle',json.dumps(messages[:-1]))
        self.assertNotRegex(json.dumps(messages),r'Scarlet Saucer|cherries')
        self.assertEqual(voices['en'].calls,['Thanks for visiting Sleepy Kettle!'])

    def test_viewer_and_other_session_inputs_stay_outside(self):
        self.start(0)
        other=CommentInbox(self.store,scope='cloud')
        for inbox,source in ((self.inbox,'twitch'),(other,'live-host')):
            c=Comment(source,inbox.session,uuid4().hex,'host','Host','hello',time.time())
            inbox.put(c)
            with self.store.connect() as db:
                self.assertFalse(db.execute('SELECT 1 FROM studio_take_inputs WHERE receipt=?',(c.receipt,)).fetchone())

    def test_notes_with_mixed_origins_are_excluded(self):
        self.start(0)
        old,tid=self.enter('I put cherries on the pudding.')
        self.finish(old,tid,'Cherries it is.')
        self.start(1)
        new,tid=self.enter('I put ginger on the pudding.')
        self.finish(new,tid,'Ginger it is.')
        _,tid=self.enter('What goes on top?')
        with self.store.connect() as db:
            for key,receipts in [('old',[old]),('new',[new]),('both',[old,new])]:
                db.execute("""INSERT INTO memory_items(memory_id,viewer_key,scope,summary,confidence,created_at,expires_at)
                    VALUES(?,?,'cloud',?,1,?,?)""",(key,HOST,key,time.time(),time.time()+60))
                db.executemany('INSERT INTO memory_sources(memory_id,event_id) VALUES(?,?)',[(key,r['receipt']) for r in receipts])
        notes=[{'memory_id':k} for k in ('old','new','both')]
        self.assertEqual(studio_take.within_take(self.store,studio_take.for_turn(self.store,tid),notes,tid),[notes[1]])

    def test_direct_address_spacing_and_name_answers(self):
        lines=['Yep, Yuki!', "I'd go in, Yuki, mostly for the sign.",'Tell her, Yuki.',
               'Hey, Yuki, we made it!', 'Yuki, take the window seat.', 'Thanks Yuki!',
               'Great, Yuki!', 'Yuki, one more coffee.']
        played=[]
        for original in lines:
            cooling=studio_take.address_on_cooldown('yuki','What next?',played[-2:])
            reply=studio_take.without_address(original,'yuki') if cooling else original
            played.append(('model',reply))
        self.assertEqual([i+1 for i,(_,line) in enumerate(played) if 'Yuki' in line],[1,4,7])
        self.assertTrue(studio_take.address_on_cooldown('yuki','Can I graduate?',
                        [('model',"We are closing before Yuki eats the rest.")]))
        self.assertFalse(studio_take.address_on_cooldown('yuki',"What's my name?",played[-2:]))
        self.assertEqual(studio_take.without_address("Yuki! That is my apron.",'yuki'), "That is my apron.")
        for line in ('My sister, Yuki, makes coffee.', 'Your name is Yuki.', 'The sign says "Thanks, Yuki!"'):
            self.assertEqual(studio_take.without_address(line,'yuki'),line)
