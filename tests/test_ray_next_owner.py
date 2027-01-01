"""本人用会話の分割先と、既存の呼び出し側との境界を検証する。"""

import unittest
from unittest.mock import AsyncMock, patch

from ravora import fast_voice, host_pipeline, nano_stt
from ravora.llm.openai import voice
from ravora.voice import draft, endpoint, intent, name_correction, owner_style, response


class OwnerModules(unittest.TestCase):
    def test_compatibility_paths_point_to_the_same_functions(self):
        for existing, implementation in (
            (voice._owner_direction, owner_style.owner_direction),
            (voice._agreement_reply, owner_style._agreement_reply),
            (nano_stt._name_edits, name_correction.name_edits),
            (nano_stt._rename, name_correction.rename),
            (nano_stt._normalize_message, name_correction.normalize_message),
            (host_pipeline.completed_alternative, intent.completed_alternative),
            (endpoint.completed_alternative, intent.completed_alternative),
            (draft.completed_alternative, intent.completed_alternative),
        ):
            with self.subTest(function=implementation.__name__):
                self.assertIs(existing, implementation)

    def test_only_a_finished_second_choice_can_rearm(self):
        for sentence, expected in (
            ('午前中にしますか、それとも', False),
            ('午前中にしますか、それとも夕方に', False),
            ('午前中にしますか、それとも午後にしますか？', True),
            ('朝にしますか、それとも昼ですか、それとも夕方ですか？', False),
        ):
            with self.subTest(sentence=sentence):
                self.assertIs(intent.completed_alternative(sentence), expected)

    def test_focus_never_promotes_a_correction_or_an_unrelated_name(self):
        first = '名前の読み方はカナです。'
        self.assertEqual(owner_style.resumed_request(first, ''), (first, False, False))
        self.assertEqual(owner_style.resumed_request(first + ' うん。', 'うん。'), (first, True, False))
        for text, tail in (
            (first + ' 訂正して。', '訂正して。'),
            ('その名前は言わないで。 うん。', 'うん。'),
            ('二人の名前を紹介したよ。 はい。', 'はい。'),
            ('名前の読み方は別の話です。', 'うん。'),
        ):
            with self.subTest(text=text):
                self.assertEqual(owner_style.resumed_request(text, tail), (tail, False, False))

    def test_calling_ray_corrects_offsets_without_rewriting_the_input(self):
        raw = dict(kind='stt_partial', text='霊、聞こえる？', final_chars=1, overlap_chars=3)
        updated = name_correction.normalize_message(raw)
        self.assertEqual((raw['text'], raw['final_chars'], raw['overlap_chars']), ('霊、聞こえる？', 1, 3))
        self.assertEqual(
            (updated['text'], updated['final_chars'], updated['overlap_chars']), ('レイ、聞こえる？', 2, 4)
        )
        window = dict(raw, kind='stt_window')
        self.assertIs(name_correction.normalize_message(window), window)


class SessionBoundary(unittest.IsolatedAsyncioTestCase):
    async def test_forwarding_preserves_mode_and_recovery_identity(self):
        session, lead, draft_state = object(), object(), object()
        for mode, typed in ((False, False), (True, False), (False, True)):
            recovery = (object(), object()) if mode else None
            with (
                self.subTest(mode=mode, typed=typed),
                patch.object(response, 'respond', AsyncMock(return_value=recovery)) as call,
            ):
                args = {'handsfree': True} if mode else {}
                if typed:
                    args['typed'] = True
                result = await fast_voice.FastVoiceSession.respond(
                    session, '確認', 'ja-JP', lead=lead, draft=draft_state, **args
                )
                self.assertIs(result, recovery)
                call.assert_awaited_once_with(
                    session, '確認', 'ja-JP', lead=lead, draft=draft_state, handsfree=mode, typed=typed
                )
