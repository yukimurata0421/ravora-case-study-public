import importlib.util
import unittest
if not importlib.util.find_spec('av') or not importlib.util.find_spec('numpy') or not importlib.util.find_spec('requests'):
    raise unittest.SkipTest('Install the youtube-live extra for this integration test.')

from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import wave
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from ravora.comments import Comment, CommentInbox
from ravora.conversation import ConversationBridge, MemoryStore, SpeechController
from ravora.developer_identity import viewer_key
from ravora.input_pipeline import InputPipeline
from ravora.live_media import SILENCE, Stage
from ravora.live_program import LiveProgram
from ravora.providers import FixtureReaction, ProviderError
from ravora.ray_character import CharacterError, PublicOutput, public_fixture
from ravora.safety import TurnFence
from ravora.settings import ProviderSettings
from ravora.twitch_chat import MESSAGE, TwitchReader
from ravora.twitch_intake import attach_intake
from ravora.twitch_privacy import preferences_path
from scripts.archive_chat import transfer
from scripts.twitch_privacy import pending
from support import Text, Reaction, Speech

EMAIL = 'ray-fixture@example.invalid'


class PrivacyTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root/'conversation.sqlite3'
        self.store = MemoryStore(self.path)
        self.now = time.time()
        self.inbox = CommentInbox(self.store, scope='cloud', clock=lambda: self.now)
        self.reader = TwitchReader(self.inbox, self.root/'grant', config=self.root/'cfg', irc_token_path=self.root/'irc')

    def notify(self, text, mid, author='101', name='Mia', channel='42', offset=0):
        self.reader._notification({'subscription_type':MESSAGE,
            'message_timestamp':datetime.fromtimestamp(self.now+offset, timezone.utc).isoformat()},
            {'event':{'broadcaster_user_id':channel,'message_id':mid,'chatter_user_id':author,
                      'chatter_user_name':name,'message':{'text':text}}},'42')

    def irc(self, text, mid):
        self.reader.irc._event('PRIVMSG', {'room-id':'42','user-id':'101','id':mid,'display-name':'Mia',
                                         'tmi-sent-ts':str(int(self.now*1000))}, text, '42')

    def test_no_private_sources_in_queues_model_memory_or_archive(self):
        self.inbox.twitch_moderation = Mock(side_effect=AssertionError('moderation before privacy'))
        self.assertTrue(attach_intake(SimpleNamespace(pipeline=SimpleNamespace()), self.reader))
        self.addCleanup(self.reader.intake.close)
        with patch('ravora.twitch_intake.remember_language') as hint:
            for i, text in enumerate(('このコメントは保存しないで', '記 憶しないで', 'オフレコ', '覚えないで',
                                      'Please don’t save this.', 'off the record', EMAIL,
                                      '連絡先は ｒａｙ＠\u200bｅｘａｍｐｌｅ．ｉｎｖａｌｉｄ',
                                      '電話 ０９０ー１２３４ー５６７８', '住所は東京都架空区1-2-3です')):
                self.notify(text, str(i))
                self.irc(text, str(i)+'irc')
            self.notify('こんにちは', 'badname', name=EMAIL)
            self.reader.intake.close()
            hint.assert_not_called()
        self.assertFalse(self.reader.intake.failed)
        self.assertFalse(self.reader.intake.committed.is_set())
        self.assertEqual(self.reader.counts['private'],21)
        self.assertEqual(self.inbox.display_comments(None),[])
        self.assertIsNone(self.inbox.take())
        with self.store.connect() as db:
            for table in ('source_events','comment_inbox','relationship_events','chat_candidates','memory_jobs','provider_calls'):
                self.assertEqual(db.execute('SELECT count(*) FROM '+table).fetchone()[0],0,table)
        self.assertEqual(transfer(self.path,self.root/'history.sqlite3')['total'],0)
        self.assertFalse(preferences_path(self.store).exists())

    def test_preferences_are_rechecked_without_opening_a_raw_descriptor(self):
        from ravora.twitch_privacy import _update, preferences_for
        path=preferences_path(self.store)
        self.assertFalse(preferences_for(self.store,('viewer',)))
        self.assertFalse(path.exists())
        _update(path,'viewer','42','!ray-off',self.now,self.now)
        with patch('os.open',side_effect=AssertionError('raw fd')):
            self.assertEqual(preferences_for(self.store,('viewer',))['viewer'][0],1)
            _update(path,'viewer','42','!ray-on',self.now+1,self.now+1)
            self.assertEqual(preferences_for(self.store,('viewer',))['viewer'][0],0)
        path.rename(path.with_name('original'))
        path.symlink_to('missing')
        with self.assertRaisesRegex(OSError,'PRIVACY_FILE'):
            preferences_for(self.store,('viewer',))
        with self.assertRaisesRegex(OSError,'PRIVACY_FILE'):
            _update(path,'viewer','42','!ray-on',self.now+2,self.now+2)

    def test_persistent_refusal_and_authenticated_request_keep_history(self):
        self.notify('昨日のテスト', 'old')
        self.notify('!ray-delete 202','not-authorized')
        self.notify('!ray-delete','foreign',channel='99')
        self.notify('!ray-delete','stale',offset=-120)
        self.assertEqual(pending(self.path),[])
        self.now += 1
        self.irc('!ray-delete','request')
        self.notify('!ray-delete','request')
        self.notify('!ray-on','older',offset=-.5)
        self.notify('秘密のテスト', 'hidden')
        self.now += 1
        other = CommentInbox(self.store, scope='cloud', clock=lambda: self.now)
        post = Comment('twitch','42','test','101','Mia','テストです',self.now)
        self.assertEqual(other.put(post),'private')
        self.assertEqual(other.put(replace(post, author_id='202',message_id='different')),'queued')
        self.notify('!ray-on','resume')
        self.assertEqual(other.put(replace(post, published_at=self.now+.1)), 'queued')
        self.assertEqual(other.put(replace(post, message_id='late',published_at=self.now-.2)),'private')
        transfer(self.path, self.root/'chat-history.sqlite3')
        request, = pending(self.path, self.root)
        self.assertEqual(request['archives'], dict(chat_text=1, spoken_text=None))
        self.assertEqual((request['not_removed'],request['sources'],request['status']),(1,1,'pending'))
        self.assertNotIn('Mia',str(request))
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT external_event_id,is_deleted FROM source_events ORDER BY rowid').fetchall(),
                             [('old',0),('different',0),('test',0)])
        self.assertEqual(preferences_path(self.store).stat().st_mode & 0o777,0o600)
        with closing(sqlite3.connect(preferences_path(self.store))) as db:
            self.assertEqual(db.execute('SELECT viewer FROM requests').fetchall(),[(post.viewer,)])

    def test_batch_obeys_optout_before_next_admission_and_keeps_other_viewer(self):
        from ravora.twitch_moderation import suppress
        self.inbox.twitch_moderation = suppress
        self.assertTrue(attach_intake(SimpleNamespace(pipeline=SimpleNamespace()),self.reader))
        self.addCleanup(self.reader.intake.close)
        with self.reader.intake.changed:
            self.notify('!ray-off','a')
            self.irc('Should never be saved','b')
            self.notify('通常の挨拶','c',author='202')
        self.reader.intake.close()
        self.assertFalse(self.reader.intake.failed)
        self.assertEqual([item[2] for item in self.inbox.display_comments(None)],['通常の挨拶'])
        self.assertEqual(self.inbox.take()['viewer'],viewer_key('twitch','202'))

    def test_old_unsafe_label_or_body_is_not_rendered(self):
        self.notify('普通の挨拶','a')
        self.notify('もうひとつの挨拶','b',author='202')
        with self.store.connect() as db:
            db.execute("UPDATE comment_inbox SET display_name=? WHERE message_id='a'",(EMAIL,))
            db.execute("UPDATE comment_inbox SET text=? WHERE message_id='b'",(EMAIL,))
        self.assertEqual(self.inbox.display_comments(None),[])

    def test_private_output_never_reaches_speech_and_normal_reply_survives(self):
        class Model:
            def stream(self,*a,**k):
                yield public_fixture('連絡先は '+EMAIL+' です。')
            stream.ray_public_output=True
        speech = Mock(local=True,voice='fixture')
        ctrl = SpeechController(replace(ProviderSettings(),memory_enabled=False,character_enabled=True),
                                self.store,self.root,providers=(Model(),FixtureReaction(),speech))
        self.addCleanup(ctrl.memory_worker.close)
        events=[]
        ctrl.run('Hello!',viewer_key('twitch','101'),'unsafe',events.append,threading.Event())
        speech.create.assert_not_called()
        self.assertFalse(any(e['kind'] in ('audio','sentence') for e in events))
        for value in (EMAIL, 'my phone number is 012-345-6789','住所は架空市です','０９０－１２３４－５６７８'):
            with self.assertRaises(CharacterError):
                PublicOutput.validate(dict(speech=value,expression='neutral',motion='none'))
        normal = '2026年12月15日、19時に会おうね。'
        self.assertEqual(PublicOutput.validate(dict(speech=normal,expression='neutral',motion='none')).speech,normal)

    def test_frame_and_first_pcm_guard_while_normal_chat_still_plays(self):
        s = replace(ProviderSettings(),memory_enabled=False,character_initiative_enabled=False)
        class Audible(Speech):
            def create(self, text, output):
                with wave.open(str(output), 'wb') as audio:
                    audio.setparams((1, 2, 48000, 0, 'NONE', ''))
                    audio.writeframes(b'\x10\x04'*4800)
                return dict(duration=.1,source='test',visemes=[])
        bridge = ConversationBridge(s,self.store,self.root,TurnFence(),threading.RLock(),
                                    providers=(Text(),Reaction(),Audible()))
        pipeline = InputPipeline(s,self.store,bridge,[])
        program = LiveProgram(pipeline,self.root)
        self.addCleanup(program.close)
        with self.assertRaises(ProviderError):
            program._receive_pcm('preview',EMAIL,b'\0\0')
        with patch.object(program,'_turn_frame',return_value=(Stage(speaker='Ray',caption=EMAIL),b'\1'*len(SILENCE))):
            stage,pcm=program.next_frame()
            self.assertEqual((stage.caption,pcm),('',SILENCE))
        comment = Comment('twitch','42','public','101','Mia','Hi',time.time())
        self.assertEqual(pipeline.inbox.put(comment),'queued')
        program.next_frame()
        bridge.worker.join(3)
        stage,pcm=program.next_frame()
        self.assertEqual((stage.speaker,stage.chat[0].text),('Ray','Hi'))
        self.assertTrue(any(pcm))
