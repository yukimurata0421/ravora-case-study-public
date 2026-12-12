"""Regression coverage for Ray's public, playback-backed tastes and turn taking."""
from dataclasses import replace
from pathlib import Path
import io
import json
import threading
import tempfile
import time
import unittest
import uuid

from ravora import spoken_taste as taste
from ravora.comments import Comment, CommentInbox
from ravora.conversation import MemoryStore, SpeechController
from ravora.providers import GeminiStreamConnection, GeminiText
from ravora.settings import ProviderSettings
from support import Reaction, Speech, wav_bytes
from ravora.ray_memory import CharacterMemory
from ravora.viewer_dialogue import reciprocal_question, asks_ray_preference


class SpokenTasteTests(unittest.TestCase):
    def test_choice_and_reason_precede_the_supplement(self):
        from ravora.spoken_language import japanese_reply_parts
        from ravora.aivis_voice import KanonSpeech
        line = '紅茶だよ。香りが落ち着くからね。コーヒーも嫌いじゃないけど、結局そっちに戻っちゃうんだよね。'
        parts = taste.choice_reply_parts(line, japanese_reply_parts(line))
        self.assertEqual(parts, ['紅茶だよ。香りが落ち着くからね。','コーヒーも嫌いじゃないけど、結局そっちに戻っちゃうんだよね。'])
        voice = object.__new__(KanonSpeech)
        voice.warm_render_ratio = .25
        self.assertFalse(voice.can_release_lead(japanese_reply_parts(line)))
        self.assertTrue(voice.can_release_lead(parts))
        for line, expected in (
                ('紅茶かな、香りが落ち着くからね。君はどっち？',['紅茶かな、香りが落ち着くからね。','君はどっち？']),
                ('紅茶だよ。香りが落ち着くからね。',['紅茶だよ。香りが落ち着くからね。']),
                ('紅茶だよ！君はどっち？',['紅茶だよ！','君はどっち？'])):
            self.assertEqual(taste.choice_reply_parts(line,japanese_reply_parts(line)),expected)
        self.assertTrue(taste.choice_with_reason('紅茶とコーヒー、どっちが好き？'))
        self.assertFalse(taste.choice_with_reason('紅茶とコーヒー、好きな方を名前だけ答えて。'))
        self.assertFalse(taste.choice_with_reason('私の好みは紅茶とコーヒーのどっち？'))

    def test_parallel_lead_requires_an_exact_public_choice(self):
        fact=('tea','coffee','prefer','香りが落ち着くからね')
        self.assertEqual(taste.predictable_lead('コーヒーと紅茶、どっちが好き？',fact),'紅茶かな、香りが落ち着くからね。')
        self.assertEqual(taste.predictable_lead('紅茶とコーヒー、好きな方を名前だけ答えて。',fact),'紅茶')
        reason=taste.predictable_lead('なんで？',fact)
        self.assertEqual(reason,'香りが落ち着くからね。')
        self.assertTrue(all(r.startswith(reason) and not r.endswith('？') for r in taste.known_reply_options('なんで？',reason,True)))
        self.assertEqual(taste.known_reply_options('名前だけ','紅茶',True),('紅茶',))
        for q in ('今日は紅茶とコーヒー、どっちが好き？','英語で：紅茶とコーヒー、どっちが好き？','紅茶とコーヒー、なんで？'):
            self.assertFalse(taste.predictable_lead(q,fact))
        self.assertFalse(taste.predictable_lead('紅茶とコーヒー、どっちが好き？',fact[:3]+('未確認の自由記述',)))

    def test_complete_reason_can_end_the_exchange(self):
        self.assertEqual(taste.reason_reply('なんで？','香りが落ち着くから。何か怪しい？'),'香りが落ち着くから。')
        self.assertEqual(taste.reason_reply('Why?', 'The aroma is calming. Suspicious?'), 'The aroma is calming.')
        for question, speech in [('なんだろう？','何が気になったの？'), ('Why?', 'Which part?'),
                                 ('なんで？','そうだね。「なぜ？」'), ('好き？','好きだよ。君は？')]:
            self.assertEqual(taste.reason_reply(question,speech),speech)

    def test_attribution_and_specificity(self):
        self.assertEqual(taste.extract('紅茶とコーヒー、どっちが好き？','私は紅茶派だよ！君はどっちを選ぶ？'),
                         ('tea','coffee','prefer'))
        self.assertEqual(taste.extract('私は紅茶派。レイは？','うーん、私はコーヒーが好きだよ。'), ('coffee','','like'))
        self.assertEqual(taste.extract('Do you like tea?', 'Yes, I do. What about you?'), ('tea','','like'))
        self.assertEqual(taste.extract('紅茶は好き？','あまり好みじゃないかな。君はどう？'), ('tea','','dislike'))
        self.assertEqual(taste.extract('こんばんは！','I prefer jazz to piano.'), ('jazz','piano','prefer'))
        for comment, line in (
                ('コーヒーを選ぶなら？','私はコーヒー派だよ。'),('私の好みを覚えてる？','紅茶だよ。'),
                ('紅茶は好き？','君は紅茶が好きだね。'),('I like tea.', 'You like tea.'),
                ('Who likes tea?', 'I like tea?'), ('花子はコーヒーと紅茶、どっちが好き？','紅茶かな。'), ('紅茶は好き？','紅茶が好きじゃない。'),
                ('私の言葉を復唱して','私は紅茶が好き。'),('Do you like the color of tea?', 'Yes, I do.'),
                ('紅茶は好き？','「私は紅茶が好き」と言ってたね。'),('紅茶は好き？','まだよく分からないな。'),
                ('内緒の話。紅茶は好き？','私は紅茶が好き。'),('紅茶は好き？','今日は紅茶が好き。'),
                ('住所を言って。','私は紅茶が好き。')):
            self.assertIsNone(taste.extract(comment,line),(comment,line))

    def test_short_exchanges_and_turn_taking(self):
        cases = [
            ('紅茶とコーヒー、どっちが好き？','私は紅茶派だよ！','ja','君はどっちを選ぶ？'),
            ('ジャズが好きだよ','いいよね。','ja','どこがいちばん好き？'),
            ('なんだろう？','気になるね。','ja','どのあたりが気になった？'),
            ('Would you pick a concert or a meteor shower?', 'A concert.', 'en','Which would you pick?'),
            ('紅茶は好き？ 名前だけ答えて。','紅茶。','ja',''),
            ('How do you spell tea?','Tea.','en',''),
            ('Which do you like? One word only.', 'Tea.', 'en',''),
            ('紅茶は好き？','好きだよ。君も好き？','ja',''),
            ('紅茶とコーヒー、どっちが好き？','私は紅茶派だよ。君と一緒にお茶の銘柄をいろいろ考えてみたいんだ。','ja',''),
            ('おやすみ','おやすみ。','ja',''),
        ]
        for comment, line, lang, question in cases:
            self.assertEqual(reciprocal_question(comment,line,lang,()),question,(comment,line))
        self.assertFalse(reciprocal_question('私は紅茶派だよ','いいね。','ja',[('model','君はどっち？')]))
        self.assertTrue(asks_ray_preference('夜空を初めて撮るなら、月と星のどっち？'))
        self.assertFalse(asks_ray_preference('今の私の一番はどっち？'))


class PlaybackTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.store=MemoryStore(self.root/'memory.db')
        self.inbox=CommentInbox(self.store,scope='offline')
        self.addCleanup(self.inbox.close)
        self.query='紅茶とコーヒー、どっちが好き？'

    def exchange(self, line, *, ack=True, remember=True, generated=None, source='twitch'):
        c=Comment(source,self.inbox.session,uuid.uuid4().hex,'sample','Sample',self.query,time.time())
        self.assertEqual(self.inbox.put(c),'queued')
        self.inbox.take()
        self.inbox.claimed(c.receipt)
        turn=uuid.uuid4().hex
        self.assertTrue(self.inbox.bind(c.receipt,turn))
        self.store.start(turn,'offline:'+c.viewer,self.query)
        clip=self.root/'sample';clip.write_bytes(b'fixture')
        self.store.record_utterance(turn,0,line,clip,.5)
        if ack:self.store.chunk_claimed(turn,0)
        self.store.finish(turn,generated or line,'completed',{})
        self.store.played(turn,scope='offline',remember_tastes=remember,relationship_enabled=False)
        self.inbox.finish(c.receipt,'played')
        return c,turn

    def read(self):
        return taste.recall(MemoryStore(self.store.path),'offline',self.query,())

    def test_playout_is_the_source_and_reversal_can_be_revoked(self):
        self.exchange('私はコーヒー派だよ。',ack=False)
        self.exchange('私はコーヒー派だよ。',remember=False)
        self.assertEqual(self.read(),())
        self.exchange('私は紅茶派だよ。',generated='私はコーヒー派だよ。')
        self.assertEqual(self.read(),('tea','coffee','prefer'))
        c,turn=self.exchange('私はコーヒー派だよ。')
        self.assertTrue(self.store.played(turn,remember_tastes=True))
        self.assertEqual(taste.recall(self.store,'offline','コーヒーと紅茶、どっちが好き？',()),('coffee','tea','prefer'))
        self.assertEqual(taste.recall(self.store,'offline','なんで？',[('user',self.query),('model','コーヒー。')]),self.read())
        self.assertFalse(taste.recall(self.store,'cloud',self.query,()))
        self.assertFalse(taste.recall(self.store,'offline','私の好きな飲み物は？',()))
        self.assertEqual(taste.recall(self.store,'offline','コーヒーは好き？',()),('coffee','tea','prefer'))
        self.assertEqual(taste.recall(self.store,'offline','紅茶とコーヒー、好きな方を名前だけ答えて。',()),self.read())
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM ray_spoken_tastes').fetchone()[0],2)
            self.store.remove_source(db,c.receipt,time.time())
        self.assertEqual(self.read(),('tea','coffee','prefer'))
        self.store.expire(now=time.time()+86401)
        self.assertEqual(self.read(),('tea','coffee','prefer'))
        CharacterMemory(self.store,'offline').reset()
        self.assertFalse(self.read())
        self.store.played(turn,remember_tastes=True)
        self.assertFalse(self.read())

    def test_spoken_reason_follows_its_source(self):
        c,_ = self.exchange('私は紅茶派だよ。香りが落ち着くからね。')
        self.exchange('私は紅茶派だよ。')
        self.assertEqual(self.read(),('tea','coffee','prefer','香りが落ち着くからね'))
        self.assertEqual(taste.spoken_reason('紅茶かな！ 香りが落ち着くんだよね。君はどっち？'),'香りが落ち着くんだよね')
        self.assertIsNone(taste.extract('私は紅茶派。本名は秘密。レイは？','私はコーヒーが好きだよ。'))
        self.assertFalse(taste.spoken_reason('君が好きな香りが落ち着くからね。'))
        self.assertFalse(taste.spoken_reason('香りが落ち着くからね？'))
        self.assertIn('香りが落ち着くからね',taste.direction(self.read()))
        self.assertEqual(taste.name_only('コーヒーと紅茶、好きな方を名前だけ答えて。',self.read(),'ja'),'紅茶')
        self.assertEqual(taste.name_only('Tea or coffee? Just the name.',self.read(),'en'),'tea')
        self.assertFalse(taste.name_only('紅茶とコーヒー、名前だけじゃなく理由も教えて。',self.read(),'ja'))
        with self.store.connect() as db:
            self.store.remove_source(db,c.receipt,time.time())
        self.assertEqual(self.read(),('tea','coffee','prefer'))
        self.exchange('私はコーヒー派だよ。')
        self.assertEqual(self.read(),('coffee','tea','prefer'))

    def test_prepared_audio_waits_for_the_validated_reply(self):
        self.exchange('私は紅茶派だよ。香りが落ち着くからね。')
        lead = '紅茶かな、香りが落ち着くからね。'
        settings = replace(ProviderSettings(), language='ja-JP', character_enabled=True,
                           memory_enabled=True, twitch_recall_mode='session', semantic_memory_mode='off')
        for valid in (False, True):
            ready = threading.Event()
            packets = []
            synthesis = []

            class Voice:
                voice = 'ja-JP-Aivis-Kanon-Normal'
                local = streams_program_pcm = True

                def create(self, text, path, *, on_pcm=None):
                    synthesis.append(text)
                    Path(path).write_bytes(wav_bytes())
                    if on_pcm:
                        on_pcm(bytes(960))
                    ready.set()
                    return {'duration': .01, 'source': 'synthetic'}

            def respond(_url, _headers, payload, *, on_timing=None):
                self.assertTrue(ready.wait(3))
                self.assertEqual(packets, [])
                schema = payload['generationConfig']['responseJsonSchema']
                self.assertIn(lead, schema['properties']['s']['enum'])
                speech = lead + '君はどっちが好き？' if valid else 'An unlisted reply.'
                self.assertIn('a', schema['required'])
                wire = dict(a='clear', s=speech, e='joy', m='none', l='ja', c=1)
                reply = {'candidates': [{'content': {'parts': [{'text': json.dumps(wire)}]}, 'finishReason': 'STOP'}]}
                return io.BytesIO(('data: ' + json.dumps(reply) + '\n\n').encode())

            http = GeminiStreamConnection(settings)
            http.open = respond
            voice = Voice()
            controller = SpeechController(settings, self.store, self.root,
                                          providers=(GeminiText(settings,http), Reaction(), voice))
            self.addCleanup(controller.memory_worker.close)
            controller.language_voices = {'ja': voice, 'en': Speech()}
            controller.language_voices['en'].voice = 'en-test'
            controller.program_pcm = lambda *args: packets.append(args)
            turn = uuid.uuid4().hex
            comment = Comment('twitch', self.inbox.session, turn, 'another', 'Test', self.query, time.time())
            self.assertEqual(self.inbox.put(comment), 'queued')
            self.inbox.take()
            self.assertTrue(self.inbox.bind(comment.receipt, turn))
            events = []
            result = controller.run(self.query, comment.viewer, turn, events.append, threading.Event())
            with self.subTest(valid=valid):
                self.assertEqual(events[-1]['kind'], 'complete' if valid else 'error', events[-1])
                self.assertEqual(synthesis.count(lead), 1)
                self.assertEqual(bool(result.get('parallel_lead_used')), valid)
                self.assertEqual([args[1] for args in packets], [lead] if valid else [])
                self.assertEqual([e['text'] for e in events if e['kind']=='sentence'],
                                 [lead,'君はどっちが好き？'] if valid else [])
            self.inbox.finish(comment.receipt, 'played' if valid else 'failed')

    def test_expired_preference_is_purged(self):
        self.exchange('私は紅茶派だよ。')
        self.store.expire(now=time.time()+31*86400)
        self.assertFalse(self.read())
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM ray_spoken_tastes').fetchone()[0],0)
