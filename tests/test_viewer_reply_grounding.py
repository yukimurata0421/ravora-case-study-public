import io
import json
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import Mock, patch
import wave

from ravora import reply_extension

from ravora.aivis_voice import KanonSpeech
from ravora.conversation import MemoryStore, SpeechController
from ravora.providers import GeminiText, ProviderError, WaveNetSpeech
from ravora.ray_character import CharacterError, PublicDecoder, PublicPlan, studio_public_wire
from ravora.settings import ProviderSettings
from ravora.spoken_language import supports_pace, voice_at_pace
from support import HTTP, Reaction, Speech


def packet(line, language='ja', **extra):
    return dict(input_language=language, language_confidence=1,
                public_output=dict(speech=line, expression='joy', motion='nod'), **extra)


class ViewerReplyTests(TestCase):
    def test_current_viewer_and_initiative_select_different_material(self):
        plan = PublicPlan('try_challenge', 'joy', topic='puzzles', project='puzzles',
                          preferences=(('puzzles', .9),), delivery='Invent a test for the puzzle.')
        self.assertIn('puzzle', plan.instruction())
        viewer = plan.for_viewer(('ja',))
        self.assertNotIn('puzzle', viewer.instruction())
        self.assertEqual(viewer.intent, 'answer')
        asked = plan.for_viewer(('ja',), ('puzzles',))
        self.assertIn('puzzles', asked.instruction())
        self.assertNotIn('What-If Notebook', asked.instruction())
        self.assertIn('public profile', viewer.instruction())
        invitation = replace(plan, dialogue_policy='SELF_DISCLOSURE').for_viewer(('ja',))
        self.assertIn('puzzle', invitation.instruction())

    def test_optional_action_is_private_and_validated_on_both_transports(self):
        plan = PublicPlan('answer','joy').for_viewer(('ja',))
        for compact in (False, True):
            raw = dict(s='こんにちは。', l='ja', c=1, e='joy', m='nod', pace='slower') if compact else packet('こんにちは。',pace='slower')
            expand = (lambda s: studio_public_wire(s, viewer_pace=True)) if compact else None
            decoder=PublicDecoder(structured=True,language_routing=True,plan=plan,expand_wire=expand)
            self.assertEqual(decoder.feed(json.dumps(raw)), [])
            self.assertEqual(decoder.feed('',final=True)[0].speech,'こんにちは。')
            self.assertEqual(decoder.requested_pace,'slower')
            for invalid in ('unknown', None, 2):
                with self.subTest(compact=compact,value=invalid), self.assertRaises(CharacterError):
                    PublicDecoder(structured=True,language_routing=True,plan=plan,expand_wire=expand).feed(
                        json.dumps({**raw,'pace':invalid}),final=True)
        with self.assertRaises(CharacterError):
            PublicDecoder(structured=True,language_routing=True).feed(json.dumps(packet('hi',pace='slower')),final=True)

    def test_failed_audio_does_not_mark_rate_applied(self):
        settings = replace(ProviderSettings(), mode='cloud', api_enabled=True, character_enabled=True,
                           memory_enabled=False, language='ja-JP')
        voice = KanonSpeech(settings)
        voice._post = Mock(side_effect=ProviderError('LOCAL_TTS_HTTP_503'))
        reply = {'candidates': [{'content': {'parts': [{'text': json.dumps(packet('うん。', pace='slower'))}]},
                                 'finishReason': 'STOP'}]}
        http = HTTP(stream=('data: ' + json.dumps(reply) + '\n\n').encode())
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            ctl = SpeechController(settings, MemoryStore(root/'db'), root,
                                   providers=(GeminiText(settings,http), Reaction(), voice))
            en = Speech()
            en.voice = 'fixed-english'
            ctl.language_voices = {'ja':voice,'en':en}
            events = []
            try:
                # No local recording is available either. Do not use the machine's warm cache.
                with patch('ravora.spoken_language.ASSETS',root):
                    m = ctl.run('ゆっくり話せる？', 'twitch:viewer', 'failure', events.append, Event())
            finally:
                ctl.memory_worker.close()
            self.assertEqual(events[-1]['kind'], 'error')
            self.assertEqual(m['reply_voice_recovery'][0]['outcome'], 'unavailable')
            self.assertFalse(m['voice_delivery']['applied'])
            self.assertNotIn('first_pcm_ms', m)

    def test_narrow_profile_fact_is_authoritative_in_both_languages(self):
        from ravora.ray_self_disclosure import disclosure
        self.assertEqual(disclosure('初めまして。お名前を聞いてもいい？', [], 'ja')[1], ('レイだよ。',))
        self.assertEqual(disclosure("Hi, what's your name?", [], 'en')[1], ("I'm Ray.",))
        self.assertFalse(disclosure("What's your name and how does your voice work?", [], 'en')[1])

    def test_delivery_adverb_preserves_input_language(self):
        from ravora.spoken_language import clear_reply_language
        self.assertEqual(clear_reply_language('Could you speak a little more slowly, please?'), 'en')
        self.assertIsNone(clear_reply_language('Could you speak Finnish?'))
        self.assertIsNone(clear_reply_language('Can you speak slowly in Russian?'))

    def test_combined_request_is_retained_when_the_model_omits_delivery(self):
        from ravora.spoken_language import explicit_content_pace
        for text, result in (
                ('いつもより少しゆっくり、君の名前を教えて。','slower_and_answer'),
                ('速めに、次の段落を読んでください。','faster_and_answer'),
                ('Tell me your name a little more slowly, please.','slower_and_answer'),
                ('Tell me why ice melts slowly.', None),
                ('私はゆっくり話す人が好き。', None),
                ('Tell the actors to speak more slowly.', None)):
            self.assertEqual(explicit_content_pace(text),result,text)

    def test_extension_receives_actual_capabilities_and_public_facts(self):
        client = Mock()
        client.http.origin = 'https://generativelanguage.googleapis.com/'
        client.http.open.return_value = io.BytesIO(json.dumps({'candidates': [
            {'finishReason': 'STOP', 'content': {'parts': [{'text': 'null'}]}}
        ]}).encode())
        context = {'viewer_reply': True, 'original': 'I am Ray.', 'language': 'en',
                   'voice_delivery': {'requested': 'slower', 'supported': False, 'applied': False}}
        self.assertIsNone(reply_extension.review(client, Mock(), 'key', ProviderSettings(), context, Mock()))
        payload = client.http.open.call_args.args[2]
        instruction = payload['systemInstruction']['parts'][0]['text']
        self.assertIn('Kokoro-82M', instruction)
        self.assertIn('no body', instruction)
        self.assertEqual(json.loads(payload['contents'][0]['parts'][0]['text'])['voice_delivery'],
                         context['voice_delivery'])

    def test_rate_is_per_reply_including_the_backup(self):
        settings=ProviderSettings()
        primary=KanonSpeech(settings)
        primary.fallback_voice=WaveNetSpeech(settings)
        tuned=voice_at_pace(primary,'slower')
        self.assertEqual(primary.pace_factor,1)
        self.assertEqual(tuned.pace_factor,.82)
        self.assertEqual(tuned.fallback_voice.s.speaking_rate,settings.speaking_rate*.82)
        self.assertEqual(primary.fallback_voice.s.speaking_rate,settings.speaking_rate)
        primary.fallback_voice=Speech()
        self.assertFalse(supports_pace(primary))
        primary.fallback_voice=WaveNetSpeech(replace(settings,speaking_rate=.5))
        self.assertFalse(supports_pace(primary,'slower'))
        self.assertTrue(supports_pace(primary,'faster'))

    def test_real_controller_routes_speed_after_choosing_voice(self):
        for lang,action,body,expected in (
                ('ja','slower','変えたよ。','この速さはどうかな？'),
                ('en','slower','I changed the speed.', 'My speed is fixed. I can keep it short.'),
                ('ja','slower_and_answer','レイだよ。','レイだよ。'),
                ('en','slower_and_answer','Call me Ray.', 'My speed is fixed. Call me Ray.'),
                ('ja','inferred','レイだよ。','レイだよ。'),
                ('ja','none','こんにちは。','こんにちは。'),
                ('ja',None,'こんにちは。','こんにちは。')):
            with self.subTest(lang=lang,action=action), TemporaryDirectory() as tmp:
                root=Path(tmp)
                settings=replace(ProviderSettings(),mode='cloud',api_enabled=True,memory_enabled=False,
                                 character_enabled=True,language='ja-JP')
                jp=KanonSpeech(settings)
                data=io.BytesIO()
                with wave.open(data,'wb') as f:
                    f.setparams((1,2,24000,0,'NONE','not compressed'))
                    f.writeframes(b'\x01\x00'*240)
                jp._post=Mock(side_effect=[b'{"speedScale":1}',data.getvalue()])
                en=Speech();en.voice='fixed-english'
                wire=packet(body,lang,**({'pace':action} if action and action != 'inferred' else {}))
                reply={'candidates':[{'content':{'parts':[{'text':json.dumps(wire)}]},'finishReason':'STOP'}]}
                transport=HTTP(stream=('data: '+json.dumps(reply)+'\n\n').encode())
                store=MemoryStore(root/'db')
                ctl=SpeechController(settings,store,root,providers=(GeminiText(settings,transport),Reaction(),jp))
                ctl.language_voices={'ja':jp,'en':en}
                events=[]
                try:
                    request='Can you slow down?' if lang=='en' else 'もう少しゆっくり話して。'
                    if action == 'inferred':
                        request = 'ゆっくり、君の名前を教えて。'
                    metrics=ctl.run(request if action else 'やあ！','twitch:viewer','test',events.append,Event())
                finally:
                    ctl.memory_worker.close()
                self.assertEqual(events[-1]['kind'],'complete',events[-1].get('code'))
                self.assertEqual(len(transport.calls),1)
                self.assertIn('pace',transport.calls[0][2]['generationConfig']['responseJsonSchema']['required'])
                self.assertIn('no body',transport.calls[0][2]['systemInstruction']['parts'][0]['text'])
                with store.connect() as db:
                    self.assertEqual(db.execute('select reply from conversation_turns').fetchone()[0],expected)
                if lang=='ja':
                    query=json.loads(jp._post.call_args_list[-1].args[2])
                    self.assertEqual(query['speedScale'],.82 if action and action != 'none' else 1.)
                    self.assertEqual(jp.pace_factor,1.)
                if action and action != 'none':
                    self.assertEqual(metrics['voice_delivery']['applied'],lang=='ja')
                else:
                    self.assertNotIn('voice_delivery',metrics)
