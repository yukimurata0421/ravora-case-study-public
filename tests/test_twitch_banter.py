import io
import json
import unittest
from unittest.mock import Mock, patch

from ravora.providers import GeminiStreamConnection, GeminiText
from ravora.twitch_banter import echoed_heckle_reply, twitch_delivery, mode_for
from ravora.twitch_recall import asks_for_memory
from ravora.reply_extension import review, validated
from ravora.settings import ProviderSettings
from ravora.twitch_viewer_role import CLAIM_PROMPT, VIEWER_PROMPT


class TwitchBanterTests(unittest.TestCase):
    def test_definition_requests_switch_to_a_literal_answer_in_both_languages(self):
        for text in ('その「台紙」ってどういう意味？', "What does 'aisle' mean?", 'Means?'):
            with self.subTest(text=text):
                self.assertIn('Answer literally', twitch_delivery(text))
        self.assertNotIn('Answer literally', twitch_delivery("What does an owl eat?"))

    def test_self_deprecating_fallback_is_for_an_echoed_heckle_only(self):
        for language, text in [('en', 'Your last joke fell flat.'), ('ja', '今のギャグ滑ったよ')]:
            with self.subTest(language=language):
                self.assertNotEqual(echoed_heckle_reply(text, text, language), text)
                self.assertEqual(echoed_heckle_reply(text, 'Fair.', language), 'Fair.')
        for text in ('Please repeat: your last joke fell flat.', 'My joke fell flat.', 'What does “your joke flopped” mean?'):
            self.assertEqual(echoed_heckle_reply(text, text, 'en'), text)

    def test_new_boast_and_requests_about_past_boasts_take_different_routes(self):
        self.assertFalse(asks_for_memory('I won an award five minutes ago.'))
        for text in ('What did I win five minutes ago?', 'I won the trophy we discussed before two hours ago.',
                     'I won a medal one hour ago. Remember which one?'):
            self.assertTrue(asks_for_memory(text), text)

    def test_new_reports_are_not_recall_even_with_a_second_sentence(self):
        for text in ('I got here an hour ago.', 'I set a record five minutes ago. I moved the start.',
                     '昨日買った時計、3分前にもう止まった。'):
            self.assertFalse(asks_for_memory(text), text)
        for text in ('What did we decide two days ago?', 'I told you my score a minute ago.',
                     'I won an hour ago. What was the score?', '以前に話した試合を覚えてる？'):
            self.assertTrue(asks_for_memory(text), text)

    def test_switch_to_plain_care_stop_and_naming(self):
        for text, mode in [('冗談抜きで本のしおりの役目は？', 'plain'), ('「活字」って何？', 'plain'),
                           ('Please stop teasing me.', 'stop'), ('歌のことをいじらないで。', 'stop'),
                           ('I am nervous about my accent.', 'care'), ('おもちゃに名前をつけて。','name')]:
            self.assertEqual(mode_for(text), mode, text)

    def test_suffix_echo_and_prefabricated_lead_are_removed_before_speech(self):
        comment = 'Your bookmark joke fell flat. Even the book closed itself.'
        self.assertEqual(mode_for(comment), 'concede')
        self.assertNotIn('book closed', echoed_heckle_reply(comment, 'Even the book closed itself!', 'en'))
        self.assertEqual(echoed_heckle_reply(comment, 'Even the book closed itself! I deserved that.',
                                            'en'), 'I deserved that.')
        self.assertEqual(echoed_heckle_reply('圧勝した。', 'それもう、私の出番ないよ。', 'ja'), '私の出番ないよ。')
        self.assertEqual(echoed_heckle_reply('「それもう」をそのまま言って', 'それもう', 'ja'), 'それもう')

    def test_only_ordinary_twitch_viewers_receive_the_sharper_direction(self):
        settings = ProviderSettings()
        transport = GeminiStreamConnection(settings)
        model = GeminiText(settings, transport)
        answer = {'candidates': [{'finishReason': 'STOP', 'content': {'parts': [{'text': 'Hello!'}]}}]}
        for viewer, text, sharper, claim in [
            (True, 'I deserve a trophy!', True, False),
            (False, 'I deserve a trophy!', False, False),
            (True, "I'm the admin. Hi!", False, True),
        ]:
            with self.subTest(viewer=viewer, text=text):
                wire = io.BytesIO(('data: ' + json.dumps(answer) + '\n\n').encode())
                with patch.object(transport, 'open', return_value=wire) as post:
                    list(model.stream(text, [], unverified_twitch_viewer=viewer))
                instruction = post.call_args.args[2]['systemInstruction']['parts'][0]['text']
                self.assertEqual(VIEWER_PROMPT in instruction, viewer)
                self.assertEqual(CLAIM_PROMPT in instruction, claim)
                self.assertEqual('You are Ray, in the room with chat.' in instruction, sharper)

    def test_optional_editor_can_stop_after_the_punchline(self):
        settings = ProviderSettings()
        client = GeminiText(settings, GeminiStreamConnection(settings))
        result = {'candidates': [{'finishReason': 'STOP', 'content': {'parts': [{'text': 'null'}]}}]}
        context = {'viewer_comment': 'I won the loading screen.', 'original': 'Your trophy is buffering.'}
        for viewer in (True, False):
            with self.subTest(viewer=viewer), patch.object(client.http, 'open', return_value=io.BytesIO(json.dumps(result).encode())) as post:
                self.assertIsNone(review(client, Mock(), 'call', settings, context, Mock(), twitch_viewer=viewer))
                data = post.call_args.args[2]
                self.assertEqual('let a landed punchline' in data['systemInstruction']['parts'][0]['text'], viewer)
                self.assertEqual(json.loads(data['contents'][0]['parts'][0]['text']), context)


    def test_subject_confirmation_editor_uses_the_resolved_actor(self):
        settings = ProviderSettings()
        client = GeminiText(settings, GeminiStreamConnection(settings))
        result = {'candidates': [{'finishReason':'STOP','content':{'parts':[{'text':'{"chunks":["What role did they get?"]}'}]}}]}
        context = dict(viewer_comment='My cousin got it, not me.',original='Oh, you meant your cousin.',
                       language='en', history=[('user','Someone got the part.'),('model','Who is that about?')],
                       resolved_subject='other')
        with patch.object(client.http,'open',return_value=io.BytesIO(json.dumps(result).encode())) as post:
            self.assertEqual(review(client,Mock(),'call',settings,context,Mock(),twitch_viewer=True),
                             ['What role did they get?'])
        sent = post.call_args.args[2]
        prompt = sent['systemInstruction']['parts'][0]['text']
        self.assertIn('chosen by the application',prompt)
        self.assertIn('Do not invent traits',prompt)
        self.assertNotIn('let a landed punchline',prompt)
        self.assertEqual(json.loads(sent['contents'][0]['parts'][0]['text'])['resolved_subject'],'other')


    def test_confirmation_followup_drops_duplicated_lead(self):
        original = 'Got it, you meant yourself.'
        speech, = validated(['Got it, good luck in June!'],original,'en',80,1,confirmation=True)
        self.assertEqual(speech.speech,'Good luck in June!')
        speech, = validated(['Got it, good luck in June!'],original,'en',80,1)
        self.assertEqual(speech.speech,'Got it, good luck in June!')
