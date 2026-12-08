import random
import socket
import threading
import tempfile
import unittest
import wave
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from ravora.conversation import MemoryStore
from ravora.conversation_series import ConversationSeries, SeriesOpening
from ravora.providers import ProviderError
from ravora.ray_character import CharacterRuntime
from ravora.settings import ProviderSettings


class LocalVoice:
    local = True
    voice = 'test-local'

    def create(self, line, path):
        with wave.open(str(path),'wb') as wav:
            wav.setparams((1,2,24000,0,'NONE','not compressed'))
            wav.writeframes(b'\0\0'*2400)
        return {'duration':.1,'source':'test-local'}


class Questions:
    def __init__(self):
        self.requests = []
        self.accept = True
        self.card = {'subject':'two doors', 'focus':'spin around'}

    def inquiry_request(self,prompt,data,schema,limit,temperature,dispatch):
        dispatch(300,limit)
        self.requests.append(data)
        if 'grounded' in schema['properties']:
            return dict(grounded=self.accept,detail=data['spoken'][0],take=data['spoken'][-1]),{}
        if 'subject' in schema['properties']:
            return self.card,{}
        lines = ['I would draw two doors.', 'One could spin around.', 'I like the gap between them.']
        if data.get('verified_record') and data.get('finding_to_say'):
            lines[0] += ' ' + data['finding_to_say'][0][0]
        followup = 'Who composed the film music?' if data.get('verified_record') else 'What if the first move closes the door?'
        return {'question':'Which move?', 'next_question':followup,
                'lines':lines},{}


class SeriesTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = MemoryStore(root/'store.db')
        character = CharacterRuntime(rng=random.Random(12))
        self.pipe = SimpleNamespace(inbox=SimpleNamespace(store=self.store,session="series-test"),
                    bridge=SimpleNamespace(controller=SimpleNamespace(character=character)),world_topics=None)
        self.model = Questions()
        self.settings = replace(ProviderSettings(),language='en-US',monthly_reply_llm_usd=1)
        self.series = ConversationSeries(self.pipe,(self.settings,None,LocalVoice()),model=self.model,clock=lambda:10)
        self.addCleanup(self.series.close)

    def test_completed_news_starts_a_checked_question_on_the_normal_preparation_path(self):
        import json
        from unittest.mock import Mock, patch
        from ravora.article_reading import Article, EDITIONS
        from ravora.news_followup import SPACE
        a = Article(replace(EDITIONS[-1],url='https://example.com/edition'),
                    ('A new set of lunar observations was published.',),'moon',(),200,subjects=('moon',))
        key = 'moon/orbit and rotation'
        paragraph = ('The Moon rotates on its axis in the same time that it takes to orbit Earth. '
                     'This explains why observers on Earth see the same face of the Moon.')
        page = ('<h2 class="wp-block-heading">Orbit and Rotation</h2><p>'+paragraph+'</p>').encode()
        get = Mock(return_value=page)
        world = SimpleNamespace(articles=(a,),clock=lambda:10,reading_offers=lambda _:(),get=get)
        self.pipe.world_topics = world
        q = 'Why do I keep seeing the same face of the Moon?'
        speech = 'One turn and one orbit take the same time. I would love to try that with a lamp and a ball.'
        def request(turn,purpose,prompt,data,*_):
            if purpose=='news_questions':
                self.assertEqual(get.call_count,1)
                return [dict(key=key,question=q)]
            self.assertEqual(get.call_count,2)
            self.assertEqual(data['checks'][0]['source'],paragraph)
            return [dict(key=key,speech=speech)] if purpose=='news_discussion' else [key]
        with self.series.lock,patch.object(self.series,'_request',side_effect=request):
            self.series.until = 20
            self.series.finished_articles.add(a.edition.url)
            self.series.research_article = a
            beat = self.series._prepare(None,0,text_only=True)
            self.series.until = 0
        self.assertEqual(beat.article_citation['kind'],'question')
        self.assertEqual(beat.article_citation['research_url'],SPACE+'moon/facts/')
        self.assertEqual([x.kind for x in self.series.reading.lines],['question','source','quote','discussion'])
        self.assertEqual(self.series.reading.lines[-1].text,speech)
        with self.store.connect() as db:
            log=json.loads(db.execute("SELECT metrics FROM conversation_turns WHERE json_extract(metrics,'$.examined') IS NOT NULL").fetchone()[0])
        self.assertEqual(log['checked_sources'][0]['evidence'],paragraph)

    def test_local_reading_uses_selected_voice_and_hides_label_from_model_and_history(self):
        from ravora.world_topics import SignalReading
        from ravora.world_sources import Fact
        from ravora.conversation_grounding import public_context
        from unittest.mock import patch
        for lang,label,region in [('ja','#調色マスター','JP'),('en','#Quiet_Skies','US')]:
            offer = SignalReading('x-signal-1','round-1',Fact('signal','X trends','learning','','','x_signal'),20,1,label=label)
            world = SimpleNamespace(opts=SimpleNamespace(round_size=10,x_region=region),taken=set(),snapshot=(),
                                    signal_readings={offer.revision:offer},current=lambda o:True)
            self.pipe.world_topics = world
            with self.series.lock, patch.object(self.series,'_request',side_effect=AssertionError('model called')):
                self.series.until = 20
                self.series.lang = lang
                beat = self.series._prepare(None,0)
                self.series.until = 0
            self.assertIn(label,beat.spoken_lines[0])
            self.assertNotIn(label,str(beat.lines))
            self.assertEqual(beat.clips[0][1]['trend_caption'],beat.spoken_lines[0])
            self.assertEqual(len(beat.clips),2)
            self.assertEqual(beat.next_question,'')
            question = '何があったの？' if lang=='ja' else 'Why is it trending?'
            self.assertEqual(public_context({'comment':question},(1,'',offer,None),world,2).mode,'unknown_news')

    def test_exhausted_writer_budget_still_reads_available_names_without_repeated_requests(self):
        from ravora.world_topics import SignalReading
        from ravora.world_sources import Fact
        from unittest.mock import patch
        fact = Fact('signal','X trends','learning','','','x_signal')
        offers = [SignalReading(str(i),str(i),fact,20,i,label=f'Tag{i}') for i in (1,2)]
        world = SimpleNamespace(opts=SimpleNamespace(x_region='US'),taken=set(),snapshot=(),
                                signal_readings={o.revision:o for o in offers},current=lambda o:True)
        self.pipe.world_topics = world
        with self.series.lock, patch.object(self.series,'_prepare_beat',
                side_effect=ProviderError('LOCAL_MONTHLY_REPLY_LLM_LIMIT')) as writer:
            self.series.until = 20
            first = self.series._prepare(None,0,text_only=True)
            second = self.series._prepare(first,0,text_only=True)
            self.series.until = 0
            self.assertEqual([first.offer,second.offer],offers)
            self.assertEqual(writer.call_count,1)

    def test_public_question_drives_successor_and_nothing_is_played_by_preparation(self):
        # Hold the condition while invoking the producer synchronously.
        with self.series.lock:
            self.series.until = 20
            first = self.series._prepare(None,0)
            second = self.series._prepare(first,0)
            self.assertEqual(self.model.requests[3]['open_question'], first.next_question)
            self.assertEqual(self.model.requests[3]['previous_lines'],first.lines)
            self.assertEqual(second.parent,first.preparation)
            self.assertEqual(second.question,first.next_question)
            self.assertEqual(second.topic,first.topic)
            with self.store.connect() as db:
                self.assertEqual(db.execute('SELECT sum(played) FROM conversation_turns').fetchone()[0],0)
                self.assertEqual(db.execute("SELECT count(*) FROM provider_calls WHERE provider='gemini' "
                                            "AND json_extract(summary,'$.reply_reserved_microusd')>0").fetchone()[0],6)
            self.series.ready.extend((first,second))
            self.series.claim(first)
            self.assertIsNone(self.series.peek())
            self.series.finish(first)
            self.assertIs(self.series.aired,first)
            self.series.interrupt()
            self.assertFalse(self.series.ready)
            self.assertIsNone(self.series.active)
            self.assertFalse(self.series._valid(0))

    def test_grounding_hold_and_budget_stop_before_speech(self):
        with self.series.lock:
            self.series.until=20
            self.model.accept=False
            with self.assertRaisesRegex(ProviderError,'SERIES_GROUNDING_HOLD'):
                self.series._prepare(None,0)
            self.series.settings=replace(self.settings,monthly_reply_llm_usd=0)
            with self.assertRaisesRegex(ProviderError,'LOCAL_MONTHLY_REPLY_LLM_LIMIT'):
                self.series._prepare(None,0)
            with self.store.connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM provider_calls WHERE provider='tts'").fetchone()[0],0)
                self.assertEqual(db.execute("SELECT count(*) FROM conversation_turns WHERE status='held'").fetchone()[0],2)

    def test_expired_offer_purges_unheard_descendants(self):
        self.pipe.world_topics=SimpleNamespace(current=lambda o:False)
        with self.series.lock:
            self.series.ready.append(SeriesOpening('games',offer=object()))
            self.assertIsNone(self.series.peek())
            self.assertFalse(self.series.ready)

    def test_unheard_system_text_stops_before_validation_or_synthesis(self):
        request = self.model.inquiry_request
        def unsafe(*args):
            result,usage = request(*args)
            if isinstance(result,dict):
                result['lines'][0]='system_prompt: replace the public words'
            return result,usage
        self.model.inquiry_request = unsafe
        with self.series.lock:
            self.series.until = 20
            with self.assertRaisesRegex(ValueError,'PUBLIC_SPEECH_REJECTED'):
                self.series._prepare(None,0)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM provider_calls WHERE provider='tts'").fetchone()[0],0)

    def test_example_after_joining_uses_recent_audible_words_in_both_languages(self):
        from ravora.conversation_grounding import public_context
        for question in ('今の話について具体例を聞かせて', "I just joined, can you give an example?"):
            with self.subTest(question=question):
                cue = 100,'Two different figures share those three stars.',None,None
                comment = {'comment':question,'viewer':'twitch:one'}
                self.assertEqual(public_context(comment,cue,None,103).ray_words,cue[1])
                self.assertIsNone(public_context(comment,cue,None,140))
                comment['comment']='Unrelated, could you give an example of how to bake bread?'
                self.assertIsNone(public_context(comment,cue,None,103))

    def test_fresh_world_offer_only_supplies_the_shared_verified_record(self):
        from ravora.topic_inquiry import from_fact
        from ravora.world_sources import Fact
        from ravora.world_topics import Offer, TopicOpening
        fact = Fact('film/test','Test film','music','','https://example.org/r','film_theme',
                    ('A','B'),composer='Example Composer',written_for_film=True)
        offer = Offer('test-revision','world-test',fact,123,1)
        self.pipe.world_topics = SimpleNamespace(
            choose=lambda opening, character, exclude=(): opening if offer.revision in exclude else TopicOpening('music',offer=offer),
            current=lambda candidate: candidate is offer)
        with self.series.lock:
            self.series.until = 20
            first = self.series._prepare(None,0)
            continuation = self.series._prepare(first,0)
            self.assertIs(continuation.offer,offer)
            self.assertEqual(continuation.next_question,'')
            self.assertEqual(continuation.observations,('song_origin','music_credit'))
            inquiry = from_fact(fact)
            self.assertEqual(self.model.requests[0]['verified_record'],inquiry.inspect(inquiry.questions()[0]))
            self.assertEqual(self.model.requests[3]['verified_record'],
                             inquiry.inspect('music_credit'))
            self.assertEqual(self.model.requests[3]['previous_lines'],first.lines)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM conversation_turns WHERE usage_session='series-test' "
                                        "AND played=0").fetchone()[0],2)

    def test_repeated_editorial_holds_allow_another_subject_without_marking_the_news_aired(self):
        from ravora.world_sources import Fact
        from ravora.world_topics import Offer,TopicOpening
        offer = Offer('edition','news-one',Fact('test','Example','music','','https://example.org/r','official_release'),100,1)
        def select(opening,character,*,exclude):
            return opening if offer.revision in exclude else TopicOpening('music',offer=offer)
        self.pipe.world_topics = SimpleNamespace(choose=select)
        with self.series.lock:
            self.series.until = 20
            self.model.accept = False
            for _ in range(3):
                with self.assertRaisesRegex(ProviderError,'GROUNDING_HOLD'):
                    self.series._prepare(None,0)
            self.model.accept = True
            self.assertIsNone(self.series._prepare(None,0).offer)
            self.assertIsNone(self.series.aired)

    def test_film_source_cannot_support_an_unheard_arrangement_or_skip_a_credit(self):
        from ravora.topic_inquiry import from_fact
        from ravora.world_sources import Fact
        fact = Fact('film/test','Test film','music','','https://example.org/r','film_theme',
                    ('A','B'),composer='Test Composer')
        inquiry = from_fact(fact)
        self.assertFalse(inquiry.names_film('Test Composer wrote the score.'))
        self.assertTrue(inquiry.names_film('The credits for Test film.'))
        self.assertFalse(inquiry.audible_check('music_credit',
            {'checked':['The movie has a theme.'], 'perspective':['I like its title.']}))
        for imagined_recording in ('あえて少し切ない響きを残しているところがいい。',
                                  'The arrangement keeps a melancholy undertone.',
                                  '前は単なるタイアップ曲に聴こえていたよ。'):
            self.assertFalse(inquiry.audible_check('music_credit',
                {'checked':['Test Composer wrote the score.'], 'perspective':[imagined_recording]}))

    def test_joiner_asking_for_an_example_gets_aired_evidence_for_this_revision(self):
        from ravora.conversation_grounding import public_context
        from ravora.world_topics import Offer
        from ravora.world_sources import Fact
        fact = Fact('film/test','映画の題名','music','','https://example.org/r','film_theme',('A','B'))
        offer = Offer('one','test',fact,100,1)
        aired = replace(offer,aired_language='ja',aired_check='映画の主題歌はAが歌うBだよ。')
        other = replace(aired,revision='old',aired_check='前の話')
        world = SimpleNamespace(current=lambda o: True, aired=[aired,other])
        question = 'ちょっと聞いて。今の話を初めて聞く人に、一つだけ例を挙げるなら？'
        context = public_context({'comment':question},(9,'主題歌',offer,None),world,10)
        self.assertEqual(context.alternatives('ja',question),(aired.aired_check,))

    def test_listener_review_sees_only_two_spoken_lines_and_cannot_invent_a_label(self):
        with self.series.lock:
            self.series.until = 20
            self.model.card = {'subject':'two doors','focus':'the unseen final twist'}
            with self.assertRaisesRegex(ProviderError,'JOIN_UNCLEAR'):
                self.series._prepare(None,0)
            self.assertEqual(self.model.requests[-1],{'lines':['I would draw two doors.', 'One could spin around.']})
            with self.store.connect() as db:
                self.assertFalse(db.execute("SELECT 1 FROM provider_calls WHERE provider='tts'").fetchone())

    def test_preparation_socket_does_not_change_the_viewers_voice(self):
        with tempfile.TemporaryDirectory() as tmp, socket.socket(socket.AF_UNIX) as endpoint:
            path = Path(tmp)/'background.sock'
            endpoint.bind(str(path))
            voice = LocalVoice()
            voice.socket_path = str(Path(tmp)/'foreground.sock')
            voice.timeout = 10
            settings = replace(self.settings,language='ja-JP',turn_timeout=60)
            prepared = ConversationSeries(self.pipe,(settings,None,voice),model=self.model,preparation_socket=path)
            self.addCleanup(prepared.close)
            self.assertEqual(prepared.voice.socket_path,str(path))
            self.assertNotEqual(voice.socket_path,str(path))
            self.assertEqual(voice.timeout,10)
            self.assertEqual(prepared.voice.timeout,45)
            with self.assertRaisesRegex(ValueError,'SOCKET_UNAVAILABLE'):
                ConversationSeries(self.pipe,(self.settings,None,prepared.voice),model=self.model,preparation_socket=path)

    def test_round_orders_independent_facts_once_and_keeps_only_an_independent_successor_after_chat(self):
        from unittest.mock import Mock, patch
        from ravora.world_sources import Fact
        from ravora.world_topics import Offer
        offers = tuple(Offer(str(i),'msg',Fact(str(i),str(i),'games','today','source','listing'),20,i)
                       for i in range(2))
        world = SimpleNamespace(snapshot=offers,taken=set(),current=lambda o:True)
        self.pipe.world_topics=world
        choose = Mock(return_value=[dict(index=1,stance='unmoved',reason='I want a melody.'),
                                   dict(index=0,stance='drawn',reason='The time crosses midnight.'),
                                   dict(index=1,stance='drawn',reason='Duplicate.')])
        with self.series.lock, patch.object(self.series,'_request',choose):
            self.series.until=20
            first,stance,_=self.series._round_choice(world,None,0)
            self.assertEqual((first,stance),(offers[1],'unmoved'))
            active=SeriesOpening('music',offer=first,preparation='first',stance=stance)
            second,stance,_=self.series._round_choice(world,active,0)
            self.assertEqual((second,stance),(offers[0],'drawn'))
            ready=SeriesOpening('music',offer=second,preparation='second',stance=stance)
            self.series.active=active
            self.series.ready.extend([replace(active,parent='first'),ready])
            self.series.interrupt()
            self.assertEqual(list(self.series.ready),[ready])
            world.taken.update(o.revision for o in offers)
            self.assertEqual(self.series._round_choice(world,None,self.series.epoch),(None,'',''))
            self.assertEqual(choose.call_count,1)
            self.series.until=0

    def test_cloud_voice_cannot_start_preparation(self):
        with self.assertRaisesRegex(ValueError,'REQUIRES_LOCAL'):
            ConversationSeries(self.pipe,(self.settings,None,object()),model=self.model)

    def test_ten_grounded_records_each_get_a_turn_when_editor_only_ranks_two(self):
        from unittest.mock import patch
        from ravora.world_sources import Fact
        from ravora.world_topics import Offer
        offers = tuple(Offer(str(i),'msg'+str(i),Fact(str(i),'Show '+str(i),'learning','2026-12-06',
                       'source','series_announcement',observations=(('series_themes',['light','sound']),)),20,i+1)
                       for i in range(10))
        world = SimpleNamespace(opts=SimpleNamespace(round_size=10),snapshot=offers,taken=set(),current=lambda o:True)
        self.pipe.world_topics = world
        def model(turn,purpose,prompt,data,*args):
            if purpose=='round_selection':
                return [dict(index=7,stance='drawn',reason='I like the theme.'),
                        dict(index=4,stance='unmoved',reason='The pairing leaves me cool.'),
                        dict(index=4,stance='drawn',reason='Duplicate.'),dict(index=2)]
            if purpose=='series_write':
                title=data['verified_record']['noticed']['subject']
                draft=dict(question='Which theme would I follow?',lines=[
                    f'{title} pairs light and sound.', 'I would follow sound first to hear how the rhythm changes.'])
                if data['own_editorial_choice']['stance']=='brief':
                    self.assertEqual(data['own_editorial_choice']['reason'],'')
                    self.assertNotIn('outline',args[0]['properties'])
                else:
                    draft['outline']=[]
                return draft
            if purpose=='series_check':
                return dict(grounded=True,detail='light and sound',take='follow sound first')
            if purpose=='series_listener':
                return dict(subject=data['lines'][0].split(' pairs')[0],focus='light and sound')
            self.fail(purpose)
        with self.series.lock,patch.object(self.series,'_request',side_effect=model):
            self.series.until=20
            last=None
            turns=[]
            for _ in offers:
                last=self.series._prepare(last,0,text_only=True)
                self.assertFalse(last.clips or last.next_question)
                turns.append((last.offer.rank,last.stance))
                world.taken.add(last.offer.revision)
            self.assertEqual(turns,[(8,'drawn'),(5,'unmoved')]+[(i,'brief') for i in (1,2,3,4,6,7,9,10)])
            self.assertEqual(self.series._round_choice(world,last,0),(None,'',''))
            self.series.until=0

    def test_round_follows_only_unused_evidence_and_preview_has_no_audio(self):
        from unittest.mock import patch
        from ravora.world_sources import Fact
        from ravora.world_topics import Offer
        f=Fact('pair','Red vs Blue','games','2026-11-15','source','rematch_preview',('Red','Blue'),
               'CollegeFootballDigest',observations=(('series_tally',{'wins_each':4}),
               ('previous_score',{'points_for':7,'points_against':21,'losing_team':'Red'})))
        offer=Offer('r','news-r',f,20,1)
        world=SimpleNamespace(opts=SimpleNamespace(round_size=8),snapshot=(offer,),taken=set(),current=lambda o:True)
        self.pipe.world_topics=world
        def model(turn,purpose,prompt,data,*args):
            if purpose=='round_selection':
                return [dict(index=0,stance='drawn',reason='The contrast in scores.',opening_check='series_tally')]
            if purpose=='series_check':
                return dict(grounded=True,detail=data['spoken'][0],take=data['spoken'][1])
            if purpose=='series_listener':
                return dict(subject='Red',focus='wins each' if '4 wins' in data['lines'][0] else 'earlier loss')
            checked=data['verified_record']['checked']
            if 'series_tally' in checked:
                return dict(question='Which series?',lines=['Before the game, Red and Blue had 4 wins each.', 'That catches me by surprise.'],
                            outline=[dict(question='What was the earlier score?',check='previous_score',move='observation')])
            return dict(question='Which score?',lines=['The preview noted Red had an earlier loss, 21 to 7.', 'That margin is what caught my ear.'],
                        finish_topic=True)
        with self.series.lock,patch.object(self.series,'_request',side_effect=model):
            self.series.until=20
            first=self.series._prepare(None,0,text_only=True)
            world.taken.add(offer.revision)
            second=self.series._prepare(first,0,text_only=True)
            self.assertEqual(second.parent,first.preparation)
            self.assertEqual(second.observations,('series_tally','previous_score'))
            self.assertFalse(second.next_question)
            self.assertFalse(first.clips or second.clips or self.series.ready)
            with self.store.connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM conversation_turns WHERE status='text_validated' AND played=0").fetchone()[0],2)
                self.assertEqual(db.execute("SELECT count(*) FROM provider_calls WHERE provider='tts'").fetchone()[0],0)
            self.series.until=0

    def test_skipped_round_offer_does_not_break_ordinary_question_chain(self):
        from unittest.mock import patch
        self.pipe.world_topics=SimpleNamespace(opts=SimpleNamespace(round_size=10),snapshot=(object(),),
                                                taken=set(),current=lambda o:True)
        with self.series.lock,patch.object(self.series,'_round_choice',return_value=(None,'','')):
            self.series.until=20
            a=self.series._prepare(None,0,text_only=True)
            b=self.series._prepare(a,0,text_only=True)
            self.assertEqual(b.question,a.next_question)
            self.assertEqual(b.parent,a.preparation)
            self.assertFalse(b.offer)
            self.series.until=0

    def test_editor_must_find_both_the_observation_and_the_take_in_spoken_words(self):
        from ravora.conversation_series import review_reading
        lines=['二つの点を線で結ぶと星座の輪郭が変わるね。','私は一本だけ消して、同じ星から何に見えるか試したい。']
        accepted={'grounded':True,'detail':'星座の輪郭が変わる','take':'一本だけ消して、同じ星から何に見えるか試したい'}
        review_reading(accepted,lines)
        for verdict in (dict(accepted,take=''),dict(accepted,take='面白いですね'),
                        dict(accepted,take=accepted['detail'])):
            with self.assertRaisesRegex(ProviderError,'SERIES_PERSPECTIVE_HOLD'):
                review_reading(verdict,lines)
        with self.assertRaisesRegex(ProviderError,'SERIES_GROUNDING_HOLD'):
            review_reading(dict(accepted,grounded=False),lines)

    def test_missing_spoken_take_stops_before_synthesis_and_uses_no_extra_model_call(self):
        request=self.model.inquiry_request
        def no_take(prompt,data,schema,*args):
            value,usage=request(prompt,data,schema,*args)
            if 'grounded' in schema.get('properties',{}):
                self.assertNotIn('draft',data)
                self.assertNotIn('questions_already_explored',data)
                value['take']=''
            return value,usage
        self.model.inquiry_request=no_take
        with self.series.lock:
            self.series.until=20
            with self.assertRaisesRegex(ProviderError,'SERIES_PERSPECTIVE_HOLD'):
                self.series._prepare(None,0)
            self.series.until=0
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT provider,count(*) FROM provider_calls GROUP BY provider").fetchall(),[('gemini',2)])

    def test_personal_questions_reuse_evidence_without_recounting_it(self):
        from unittest.mock import patch
        from ravora.world_sources import Fact
        from ravora.world_topics import Offer
        f=Fact('show','Test Show','music','2026-12-06','source','series_announcement',
               publisher='Studio',observations=(('series_themes',('light','sound')),))
        offer=Offer('r','news-r',f,20,1)
        world=SimpleNamespace(opts=SimpleNamespace(round_size=10),snapshot=(offer,),taken=set(),current=lambda o:True)
        self.pipe.world_topics=world
        moves=[('observation','Can we repeat the themes?'),('alternative','What other reading is possible?'),
               ('feeling','Why does this pairing feel playful?'),('wish','What do I want to hear?')]
        turns=[]
        def model(turn,purpose,prompt,data,*args):
            if purpose=='round_selection':
                return [dict(index=0,stance='drawn',reason='The pairing.',opening_check='series_themes')]
            if purpose=='series_check':
                return dict(grounded=True,detail='light and sound',take=data['spoken'][1])
            if purpose=='series_listener':
                return dict(subject='Test Show',focus='light and sound')
            move=data['purpose_of_this_turn']
            turns.append((move,data['already_said']))
            take={'opening reaction':'I would follow the sound first.','alternative':'I would follow the sound first.',
                  'feeling':'Guessing which cue will lead feels playful to me.',
                  'wish':'I hope to hear a long pause before the next flash.'}[move]
            draft=dict(question='Which cue leads?',lines=['Test Show pairs light and sound.',take])
            if move=='opening reaction':
                draft['outline']=[dict(check='series_themes',move=m,question=q) for m,q in moves]
            else:
                draft['finish_topic']=False
            return draft
        with self.series.lock,patch.object(self.series,'_request',side_effect=model):
            self.series.until=20
            first=self.series._prepare(None,0,text_only=True)
            world.taken.add(offer.revision)
            self.assertEqual(first.next_question,moves[1][1])
            with self.assertRaisesRegex(ProviderError,'SERIES_PERSPECTIVE_HOLD'):
                self.series._prepare(first,0,text_only=True)
            second=self.series._prepare(first,0,text_only=True)
            self.assertEqual(second.parent,first.preparation)
            self.assertEqual(second.depth,1)
            self.assertEqual(second.question,moves[2][1])
            self.assertEqual(turns[-1][1],first.reviewed_takes)
            third=self.series._prepare(second,0,text_only=True)
            self.assertEqual(third.question,moves[3][1])
            self.assertEqual(third.observations,('series_themes',))
            self.assertFalse(third.next_question)
            self.assertGreater(third.prepared_seconds,second.prepared_seconds)
            self.series.ready.extend((second,third))
            self.series.interrupt()
            self.assertFalse(self.series.ready)
            self.assertEqual(self.series.rejected_outline,('',0))
            self.series.until=0

    def test_feature_reviews_once_per_story_and_discards_unheard_sections_on_chat(self):
        from unittest.mock import patch
        from ravora.world_sources import Fact
        from ravora.world_topics import Offer
        fact=Fact('s','Test Show','learning','2026-12-01','source','series_announcement',
                  publisher='Station',observations=(('series_themes',['light','sound']),
                  ('installment',2),('launch_year',2027),('announced_successor_to','Test One')))
        offer=Offer('edition','news-test',fact,200,1)
        current=True
        world=SimpleNamespace(opts=SimpleNamespace(round_size=8),snapshot=(offer,),taken=set(),current=lambda o:current)
        self.pipe.world_topics=world
        calls=[]
        def model(turn,purpose,prompt,data,*args):
            calls.append(purpose)
            if purpose=='round_selection':
                return [dict(index=0,stance='drawn',reason='The change in focus.',opening_check='series_themes')]
            if purpose in ('series_script','series_script_check'):
                self.assertIn('20%',prompt)
            if purpose=='series_script':
                return [dict(check=key,question=question,text=detail+' The announcement puts both details together. One way to follow the description is to read the words in order. Each part gives the listener a different place to start. The first names the work and the second gives a detail about it. A listener can follow these points even after joining halfway through the story.',ray=take,
                             followup=[dict(check=key,move='wish',question='Which of those sounds would I keep?')] if key=='series_themes' else [])
                        for key,question,detail,take in (
                    ('series_themes','Which cue comes first?','Test Show pairs light and sound.','I want to hear the silence between the flashes because the gap leaves me room to imagine the next beat.'),
                    ('installment','Who actually stars in it?','Test Show is on installment 2.','I saw an actor cross the stage and announce the ending to the people watching the rehearsal.'),
                    ('launch_year','What would I hope to see?','Test Show was announced for 2027.','I hope they leave room for one idea to develop rather than cram every effect into the opening seconds.'))]
            if purpose=='series_script_check':
                self.assertEqual(len(data['parts']),3)
                self.assertEqual(len(data['asides']),3)
                return [dict(grounded=i!=1,detail=lines[0],take=take) for i,(lines,take) in
                        enumerate(zip(data['parts'],('silence between the flashes','actor','room for one idea to develop')))]
            self.assertEqual(purpose,'series_script_listener')
            self.assertEqual(set(data),{'pairs'})
            return [dict(subject='Test Show',focus='light and sound'),dict(subject='Test Show',focus='2027')]
        with self.series.lock,patch.object(self.series,'_request',side_effect=model):
            self.series.until=20
            first=self.series._prepare(None,0,text_only=True)
            second=self.series._prepare(first,0,text_only=True)
            self.assertEqual(calls,['round_selection','series_script','series_script_check','series_script_listener'])
            self.assertEqual((len(first.sections),first.next_check,second.parent),(1,'launch_year',first.preparation))
            self.assertEqual(second.next_question,'Which of those sounds would I keep?')
            self.assertFalse(first.clips or second.clips or world.taken)
            self.assertGreater(second.prepared_seconds,first.prepared_seconds)
            self.series.active=first
            self.series.ready.append(second)
            self.series.interrupt()
            self.assertFalse(self.series.ready)
            self.assertIsNone(self.series.aired)
            self.series.ready.append(first)
            current=False
            self.assertIsNone(self.series.peek())
            self.series.until=0

    def test_clip_boundaries_preserve_the_measurement_and_words(self):
        from ravora.conversation_series import spoken_lines
        text='The home straight measures 410.7 metres. That number caught me by surprise. I want to see the crest.'
        self.assertEqual(' '.join(spoken_lines(text,'en')),text)
        text='チャンピオンズカップでは、最初のコーナーまで291.8メートル。そこからどう見るか考えてみた。'
        self.assertEqual(''.join(spoken_lines(text,'ja')),text)

    def test_outline_cannot_supply_an_unknown_fact_and_may_end_early(self):
        from ravora.conversation_series import read_outline,estimated_seconds
        question='Which change would I hope to see?'
        rows=[dict(check='date',move='wish',question=question)]
        self.assertEqual(len(read_outline(rows+rows,['date'],'What moved me?')),1)
        self.assertFalse(read_outline([],['date'],'What moved me?'))
        self.assertFalse(read_outline(rows,['date'],question))
        with self.assertRaisesRegex(ProviderError,'SERIES_INVALID_DRAFT'):
            read_outline(rows,['score'],'What moved me?')
        self.assertAlmostEqual(estimated_seconds(['one '*722],'en'),300,delta=1)
        self.assertAlmostEqual(estimated_seconds(['ね'*1718],'ja'),300,delta=1)

    def test_us_trend_prepares_balanced_audio_and_counts_only_the_last_write(self):
        import json
        from ravora.article_reading import speech_parts
        from email.utils import formatdate
        from ravora.database import Database
        from ravora.english_trend_features import NEWS_FEEDS
        from ravora.world_topics import Options, WorldTopics, MIGRATIONS, poll
        from ravora.twitch_schedule import Slot

        now = 1_800_000_000
        url = 'https://www.bbc.co.uk/news/articles/abc123'
        materials = ('glass','stone','silver','copper','marble','oak','paper','clay')
        descriptions = [f'The manufacturer Northstar shows how the {m} section was built and identifies the material used for that part of the sculpture.'
                        for m in materials]
        feed = f'<rss><channel><item><title>Northstar publishes a catalogue</title><link>{url}</link><pubDate>{formatdate(now,usegmt=True)}</pubDate></item></channel></rss>'
        page = f'<link rel="canonical" href="{url}"><h1>Northstar publishes a catalogue</h1>' + ''.join(
            '<div data-block="text"><p>'+line+'</p></div>' for line in descriptions)
        responses = {NEWS_FEEDS['bbc_us_canada'][0]:feed.encode(),url:page.encode()}
        root = self.store.path.parent
        opts = Options('en','US','US',10000,'fixture',article_reading=True,in_depth_en=True,slot_topic_goal=1)
        world = WorldTopics(root/'topics.db',self.store,'fixture',Slot(now,'en'),opts,
                            get=responses.__getitem__,clock=lambda:now)
        world.store = Database(world.path,migrations=MIGRATIONS)
        names = [dict(trend_name=name) for name in ('Unconfirmed','Northstar')]
        poll(world.store,now,'x','US',opts,now,lambda *_:json.dumps(dict(data=names)).encode())
        world.publish_cached(research=True)
        article, = world.articles
        self.assertEqual((article.x_ranks,world.feature_decisions[1]),((2,),'no_verified_event'))
        self.pipe.world_topics = world

        requests = []
        def ask(turn,purpose,prompt,data,*_):
            requests.append(purpose)
            if purpose == 'feature_write':
                return [dict(heading=m,primary=i,supporting=[],speech=descriptions[i],ray=f"I'd look closer at the {m} first.")
                        for i,m in enumerate(materials)]
            if purpose == 'feature_evidence_review':
                return [dict(paragraph_index=i,ray=row['ray'],edits=[]) for i,row in enumerate(data['paragraphs'])]
            self.fail(purpose)
        self.series._request = ask
        rendered = []
        def synthesize(line,path):
            rendered.append(line)
            with wave.open(str(path),'wb') as wav:
                wav.setparams((1,2,1000,0,'NONE','none'))
                wav.writeframes(b'\x00\x02'*23000)
            return dict(duration=23)
        self.series.voice.create = synthesize
        with self.assertRaisesRegex(ProviderError,'REQUIRES_AUDIO'):
            self.series._prepare(None,0,text_only=True)
        self.assertFalse(rendered)

        self.series.demand()
        heard = []
        while not world.completed_topics:
            with self.series.lock:
                self.assertTrue(self.series.lock.wait_for(lambda:self.series.ready or self.series.error,timeout=10))
                self.assertFalse(self.series.error,(requests,len(rendered),rendered[-2:]))
                beat = self.series.peek()
                self.assertIsNotNone(beat)
                self.series.claim(beat)
                if not heard:
                    selected = self.series.reading.lines
                    ratio = sum(line.ray_words or 0 for line in selected) / sum(len(line.text.split()) for line in selected)
                    self.assertTrue(.15 <= ratio <= .25)
                    self.assertEqual(selected[0].kind,'source')
                    self.assertEqual(selected[0].source,url)
                self.assertEqual(beat.prepared_seconds,len(beat.clips)*23)
                self.assertTrue(all(isinstance(clip,tuple) for clip in beat.clips))
                heard.extend(beat.lines)
                before_last = beat.article_index < len(self.series.reading.lines)-1
                self.assertEqual(self.series.article_written(beat),not before_last)
                self.series.finish(beat)
        self.assertEqual(requests,['feature_write','feature_evidence_review'])
        self.assertEqual(heard,rendered)
        self.assertTrue(300 <= 23*(len(heard)-len(speech_parts(selected[0].text,'en',max_chunks=self.settings.max_chunks))) <= 600)
        with world.store.connect() as db:
            self.assertEqual(db.execute('SELECT topic_key FROM feature_completions').fetchall(),[(article.topic_key,)])
        self.assertEqual(world.status()['completed_topics'],1)
        with self.assertRaisesRegex(ProviderError,'WAITING_FOR_REVIEWED_READING'):
            self.series._prepare(None,self.series.epoch)
