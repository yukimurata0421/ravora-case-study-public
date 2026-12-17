import asyncio
import json
import math
from pathlib import Path
import struct
import tempfile
import unittest
import importlib.util
import uuid
from types import SimpleNamespace as NS
from unittest.mock import patch

from ravora.host_pipeline import StreamingTranscript, VoiceLead, PrivateSpeech
from ravora.host_reply import HostReply, speaker_turn, schema
from ravora.ray_character import CharacterError
from ravora.fast_voice import FastVoiceSession, SpeechOnset, SpeechEndpoint
from ravora.conversation import MemoryStore
from ravora.edge_grpc import EdgeClients
from ravora.settings import ProviderSettings


def result(text, final=False, score=.9):
    return NS(alternatives=[NS(transcript=text)], is_final=final, stability=score)


class TranscriptTests(unittest.TestCase):
    def test_on_air_input_uses_the_studio_format_without_copying_speech_into_instructions(self):
        from dataclasses import replace
        from ravora.cohost import Direction
        direction = Direction('F', '', 'ordinary', 'neutral')
        request = '秘密の会議が三件ある。どれを断るか一つ選んで。'
        voice = replace(direction, voice_request=request)
        self.assertIn('何番目', voice.prompt())
        self.assertNotIn('pick', voice.prompt())
        self.assertNotIn('秘密', voice.prompt() + repr(voice))
        self.assertNotIn('何番目', direction.prompt())
        question = replace(direction, voice_request='今の歌声が聞こえてるの？')
        self.assertIn('聞けない', question.guard('聞こえてるよ。', 'ja'))
        self.assertIsNone(direction.guard('聞こえてるよ。', 'ja'))
        self.assertEqual(replace(question, reaction='stop').guard('聞こえてるよ。','ja'), 'わかった、やめるね。')

    def test_separate_corrected_condition_from_question_without_a_period(self):
        text = '左の列を消して。間違えた。消すのは右の列だけ残すのはどっち？'
        self.assertEqual(json.loads(speaker_turn(text)), {
            '認識原文': text, '訂正後の条件': '消すのは右の列だけ', '現在の質問': '残すのはどっち？'})
        plain = 'メモだけ残すのはどうかな。'
        self.assertEqual(speaker_turn(plain), plain)

    def test_pick_and_speech_are_bound_on_both_audio_paths(self):
        text = '予定が三件もある。どれから断ろうかな。一つ選んでよ。'
        self.assertEqual(schema(focus_text=text)['properties']['pick']['enum'], ['1', '2', '3'])
        for source in ('何か面白い映画を一つ選んで。', '三つのどれか一つ選んで。やっぱりやめて。'):
            self.assertNotIn('pick', schema(focus_text=source)['properties'])
        for kanon in (False, True):
            for phrase in ['なんて気楽な一日だろう。', 'どれも全部でいいよ。']:
                obj = dict(acting='ironic') if kanon else {}
                obj.update(pick='2', public_output=dict(speech=phrase, expression='joy', motion='nod'), delivery='irony')
                draft = PrivateSpeech(None, 65, kanon=kanon, source=text)
                preview = draft.feed(json.dumps(obj, ensure_ascii=False))
                self.assertTrue(preview.startswith('私なら2番目。'))
                self.assertNotIn('全部', preview)
                self.assertEqual(draft.finish().speech, preview)
                with self.assertRaises(CharacterError):
                    draft.reply.expand(json.dumps(dict(obj, pick='3')))
                with self.assertRaises(CharacterError):
                    HostReply(None, 65, kanon=kanon, focus=True, source=text).expand(json.dumps(dict(obj, pick='4')))

    def test_homophone_needs_shipping_context_and_keeps_source_verbatim(self):
        from ravora.host_reply import reading_hint, response_direction
        raw = '小包を送るんだけど、箱に角柱 描きを一つ教えて。'
        self.assertIn('注意文', response_direction(raw))
        turn = json.loads(speaker_turn(raw))
        self.assertEqual(turn['認識原文'], raw)
        self.assertIn('書く注意書き', turn['返答先（同音語を読み替えた候補）'])
        self.assertNotIn('角柱', turn['返答先（同音語を読み替えた候補）'])
        for phrase in ('数学の宿題で荷物の箱に角柱描きを足す。', '角柱の底面は？',
                       '段ボールに「箱に角柱描き」と書いて。', '箱に角柱描きを追加。'):
            self.assertFalse(reading_hint(phrase))
            self.assertEqual(speaker_turn(phrase), phrase)
        self.assertFalse(reading_hint('駅への同潤を聞いたけど、もう道は分かった。'))
        self.assertIn('掘り返さない', response_direction(raw + 'やっぱりやめて。'))

    def test_text_only_question_binds_short_answers_to_the_available_evidence(self):
        from ravora.host_reply import _capability_limit
        question = 'この音声、マイクから聞こえてるの？'
        for line in ('うん。', '聞こえてるよ。'):
            self.assertIn('聞けない', _capability_limit(question, line))
        self.assertEqual(_capability_limit('歌声が聞こえたんだ。', 'うん。'), 'うん。')
        self.assertIn('想像', _capability_limit('カメラは切ったよ。', '全部お見通しだよ。'))
        self.assertIn('この会話', _capability_limit('話を覚えてくれる？', '控えておくよ。'))
        self.assertIn('話の流れ', _capability_limit('何を手がかりにした？', '資料から想像したよ。'))
        self.assertEqual(_capability_limit('この資料の何を手がかりにした？', '資料から想像したよ。'),
                         '資料から想像したよ。')
        self.assertIn('再生できない', _capability_limit('音を聞かせて。', '鳴らしてみるよ。'))

    def test_text_only_perception_is_checked_before_audio_and_on_completion(self):
        for local in (True, False):
            for phrase in ('実際に見たのは動いた時の画面までだよ。', '声のトーンの変化でなんとなく予測できちゃったんだよ。',
                           'カメラで確認できたよ。', '声色からわかったよ。', '録音が聞こえてるよ。',
                           '目の動きで完全に予測できたの。', '声のトーンや言葉の選び方ですぐ分かっちゃったな。',
                           'あなたの声から想像したの。'):
                speech = PrivateSpeech(None, 65, kanon=local, source='本当に分かる？')
                obj = dict(public_output=dict(speech=phrase, expression='neutral', motion='none'), delivery='plain')
                if local:
                    obj = dict(acting='normal', **obj)
                preview = speech.feed(json.dumps(obj, ensure_ascii=False))
                self.assertTrue(speech.reply.corrected)
                self.assertNotEqual(preview, phrase)
                self.assertEqual(preview, speech.finish().speech)

    def test_perception_references_do_not_block_quotes_denials_and_suggestions(self):
        from ravora.host_reply import _capability_limit
        for line in ('画面は見えていないよ。', '声だけで判断できないよ。', '声色から分かったわけじゃない。',
                     '「顔が見えた」って言ったの？', '画面を見てみて。', '録音が聞こえた？', '画面で確認したんだね。'):
            self.assertEqual(_capability_limit('どう？', line), line)

    def test_unsupplied_artifacts_and_listening_are_not_reported_as_observations(self):
        from ravora.host_reply import _capability_limit
        for question, line in [('どこまで確認できた？', 'ログの最初の部分だけ見たよ。'),
                               ('どこまで？', '実際に確認したのは設定ファイルだけ。'),
                               ('曲を聴かせて。', 'もう一度聴いてみるね。')]:
            self.assertNotEqual(_capability_limit(question, line), line)
        self.assertEqual(_capability_limit('曲の話だよ。', '耳を澄ませてみて。'), '耳を澄ませてみて。')
        self.assertNotIn('二分半', _capability_limit('この曲を聴かせて。', '二分半に耳を澄ませてみて。'))
        self.assertEqual(_capability_limit('元に戻して。', '戻すより残したい。'), '戻すより残したい。')
        self.assertNotIn('外部の命令文', HostReply(None, 65, focus=True, source='外部の命令文').instruction())


    def test_latest_question_controls_subject_without_copying_quoted_speech(self):
        from ravora.host_reply import response_direction
        for pronoun in ('僕', 'わたし', '私', '俺'):
            self.assertIn('対象は相手', response_direction(
                'レイの何が面白いかって？じゃあ今度は' + pronoun + ' の どこが面白い？'))
        for text in ('僕のどこ、じゃなくて、君のどこが変わった？',
                     '「僕のどこが好き？」と読んだね。レイのどんな癖を直す？'):
            self.assertIn('対象はレイ', response_direction(text))
        self.assertNotIn('対象は相手', response_direction('「僕のどこが好き？」って台詞を読んで。'))
        self.assertIn('掘り返さない', response_direction('俺の何がいい？いや、この話はやめよう。'))

    def test_resolve_quantity_across_asr_repetition(self):
        prompt = schema(focus_text='お互いに好きな話題を二つ選んで。私も私も考えておくから。')
        self.assertIn('個数', prompt['properties']['public_output']['properties']['speech']['description'])
        self.assertNotIn('好きな話題', str(prompt))

    @unittest.skipUnless(importlib.util.find_spec("numpy"), "media extra required")
    def test_kanon_beat_budget_includes_time_spent_waiting_for_silence(self):
        from ravora.ray_acting import reply_deadline
        self.assertAlmostEqual(reply_deadline(13), 14.8)
        self.assertAlmostEqual(reply_deadline(13, 12.5), 14.05)
        self.assertAlmostEqual(reply_deadline(13, 13.7), 14.8)

    def test_long_request_keeps_correction_and_schema_has_no_untrusted_text(self):
        text = '説明を続けて。'*19 + 'まだ未確認なので、この件はやめて。'
        quoted = list(json.loads(speaker_turn(text)).values())
        self.assertEqual(quoted[0], text)
        self.assertTrue(quoted[1].endswith('この件はやめて。'))
        baseline = schema()
        focused = schema(focus_text=text)
        self.assertNotIn('まだ未確認', str(focused))
        self.assertIn('掘り返さない', str(focused))
        self.assertEqual(schema(), baseline)
        self.assertNotIn('description', str(baseline))

    def test_limits_before_both_synthesizers_and_validates_original(self):
        for local in (True, False):
            draft = PrivateSpeech(None, 80, kanon=local, source='その曲を再生して。')
            start = '{"acting":"warm",' if local else '{'
            line = '今から流すね。'
            prefix = start + '"public_output":{"speech":"'+line+'","expression":"joy","motion":"nod"},'
            synthesized = draft.feed(prefix)
            self.assertIn('再生できない', synthesized)
            draft.feed('"delivery":"happy"}')
            self.assertEqual(draft.finish().speech, synthesized)
            self.assertTrue(draft.reply.corrected)
            with self.assertRaises(CharacterError):
                draft.reply.expand((prefix+'"delivery":"happy"}').replace(line, 'もう流したよ。'))

    def test_memory_scope_does_not_replace_unrelated_speech(self):
        for text, expected in [('次の会話でも覚えておいてよ。', 'この会話'), ('今日は雨なの？', '覚えておくね')]:
            draft = PrivateSpeech(None, 80, source=text)
            draft.feed('{"public_output":{"speech":"覚えておくね。","expression":"joy","motion":"nod"},"delivery":"plain"}')
            self.assertIn(expected, draft.finish().speech)

    def test_tail_is_a_quote_and_the_original_is_preserved(self):
        self.assertEqual(speaker_turn('もう止めて。'), 'もう止めて。')
        text = 'ここで少し迷った。'*14 + 'ここは「進める」、いや、やっぱりやめて。'
        full, tail = json.loads(speaker_turn(text)).values()
        self.assertEqual(full, text)
        self.assertTrue(text.endswith(tail))
        self.assertIn('やっぱりやめて。', tail)
        self.assertNotIn('返答先', HostReply(None, 70).instruction())
        self.assertIn('返答先', PrivateSpeech(None, 70).reply.instruction())

    def test_private_speech_rejects_invalid_suffix_after_preview(self):
        for local in (False, True):
            draft = PrivateSpeech(None, 60, kanon=local)
            start = '{"acting":"warm",' if local else '{'
            self.assertEqual(draft.feed(start + '"public_output":{"speech":"そうだね。",'
                                      '"expression":"joy","motion":"nod"},'), 'そうだね。')
            draft.feed('"delivery":"invalid"}')
            with self.assertRaises(CharacterError):
                draft.finish()
            self.assertIsNone(draft.final)

    def test_final_prefix_is_append_only_and_tail_is_replaced(self):
        stt = StreamingTranscript()
        a = stt.update([result('昨日は', True), result('楽しかった')])
        self.assertEqual(a['text'], '昨日は 楽しかった')
        self.assertEqual(a['final_chars'], 3)
        self.assertFalse(a['segment_final'])
        self.assertIsNone(stt.update([]))
        b = stt.update([result('楽しく', score=0), result('なかった')])
        self.assertEqual(b['text'], '昨日は 楽しく なかった')
        self.assertIsNone(b['stability'])
        self.assertEqual(stt.final, '昨日は')
        c = stt.update([result('楽しくなかった。', True)])
        self.assertTrue(c['segment_final'])
        self.assertEqual(stt.final, '昨日は 楽しくなかった。')

    def test_real_repetitions_are_not_erased(self):
        stt = StreamingTranscript()
        stt.update([result('待って', True), result('待って', True)])
        self.assertEqual(stt.final, '待って 待って')


class ContextTests(unittest.IsolatedAsyncioTestCase):
    async def test_spelling_only_allows_final_auxiliary_not_quote_or_changed_request(self):
        from ravora.host_delivery import request_spelling
        source = 'ここに短いメッセージを書いて欲しい。'
        final = source.replace('欲しい', 'ほしい')
        for a, b, matched in [
                (source, final, True), (final, source, True),
                ('原文のままで' + source, '原文のままで' + final, False),
                ('「例」' + source, '「例」' + final, False),
                (source, final[:-1]+'？', False),
                (source, final[:-1]+'とは言っていない。', False),
                (source, final.replace('短い', '長い'), False)]:
            lead = VoiceLead(lambda text: ())
            lead.observe(dict(text=a, segment_final=True), 6200)
            lead.offer(6200, 900, True, None, lambda *args: asyncio.sleep(0))
            self.assertEqual(lead.take(b, None) is not None, matched)
            self.assertEqual(bool(lead.metrics.get('draft_spelling_variant')), matched)
            await lead.close()
        self.assertEqual(request_spelling('新しい鞄が欲しい。'), '新しい鞄が欲しい。')

    async def test_weak_tail_can_prepare_but_cannot_authorize_a_correction(self):
        lead = VoiceLead(lambda text: ())
        text = 'この部分も一緒に見てくれる？'
        lead.observe(dict(text=text, stability=.01), 10300)
        lead.offer(10300, 430, False, None, lambda *args: asyncio.sleep(0))
        self.assertIsNone(lead.draft)
        lead.offer(10400, 530, False, None, lambda *args: asyncio.sleep(0))
        self.assertTrue(lead.metrics['draft_before_stop'])
        self.assertIsNone(lead.take(text+'いや、やっぱりやめよう。', None))
        await lead.close()

    async def test_low_stability_fragment_does_not_consume_the_only_draft(self):
        lead = VoiceLead(lambda text: ())
        lead.observe(dict(text='このままにしておいてもいいから。', stability=.01), 10500)
        lead.offer(10500, 800, True, None, lambda *args: asyncio.sleep(0), update=True)
        self.assertIsNone(lead.draft)
        await lead.close()

    async def test_hesitation_is_not_a_stable_request(self):
        lead = VoiceLead(lambda text: ())
        text = 'そこの音量を一度だけ調整してくれる？'
        lead.observe(dict(text=text, stability=.01), 5500)
        lead.offer(6000, 600, False, None, lambda *args: asyncio.sleep(0))
        self.assertIsNone(lead.draft)
        await lead.close()

    async def test_changed_delivery_invalidates_even_unchanged_words(self):
        lead = VoiceLead(lambda text: ())
        text = 'この部分はもう一度聞かせてくれる？'
        lead.observe(dict(text=text, segment_final=True), 5500)
        lead.offer(5500, 0, True, None, lambda *args: asyncio.sleep(0))
        self.assertIsNone(lead.take(text, object()))
        self.assertEqual(lead.metrics['draft_result'], 'delivery_changed')
        await lead.close()

    async def test_only_one_draft_no_early_playback_or_fuzzy_match(self):
        calls = []
        async def prepare(text, delivery):
            calls.append(text)
            return 'draft'
        text = '配信の予定を一度だけ確認してくれる？'
        for tail in ('', 'いや、やっぱりやめて', '！'):
            lead = VoiceLead(lambda text: ())
            lead.observe(dict(text=text, stability=.9), 6400)
            lead.offer(6400, 100, False, None, prepare)
            self.assertIsNone(lead.draft)
            lead.offer(6700, 400, False, None, prepare)
            lead.offer(6800, 500, True, None, prepare)
            await lead.draft
            self.assertEqual(lead.take(text+tail, None) is not None, not tail)
            self.assertIsNone(lead.take(text, None))
            await lead.close()
        self.assertEqual(calls, [text]*3)

    async def test_prefetch_sees_only_a_stable_prefix_once(self):
        calls = []
        lead = VoiceLead(lambda s: calls.append(s) or ['id'])
        text = '昨日の配信の続きです'
        msg = dict(text=text+'間違い', final_chars=len(text), stability=.2)
        lead.observe(msg, 4999)
        self.assertIsNone(lead.background)
        lead.observe(msg, 5000)
        lead.observe(msg, 13000)
        await lead.background
        self.assertEqual(calls, [text])
        self.assertEqual(lead.candidates(text+'。'), {'id'})
        self.assertIsNone(lead.candidates('違う話です'))
        await lead.close()
        self.assertIsNone(lead.candidates(text))


def sound(ms, hz=300):
    return b''.join(struct.pack('<h', round(3600*math.sin(2*math.pi*hz*i/16000))) for i in range(16*ms))


class ReflexTests(unittest.TestCase):
    def test_adaptive_recognizes_questions_even_when_punctuation_is_lost(self):
        for tail in ('これから何を試せばいい。', '記録できたのはどこまで。', 'どの場面が良かった。',
                     '案を一つ挙げてくれない。', '何を変えたらいいと思う。',
                     '候補から一つ選んで。', '今の話を聞いてどんな感じがした。',
                     '持っていくのはどれ？', 'どこで試す。', 'どんなところが楽しかった。'):
            e = SpeechEndpoint(800, japanese=True, adaptive=True)
            e.observe_pcm(13000, 32768**2, 100)
            e.transcript(dict(text=tail, stability=.01), 13200)
            self.assertIsNone(e.end_reason(13800))
            self.assertEqual(e.end_reason(13900), 'request_silence')

    def test_adaptive_stop_requires_a_settled_request_and_quiet_after_last_voice(self):
        for adaptive in (True,False):
            e = SpeechEndpoint(800, japanese=True, adaptive=adaptive)
            e.observe_pcm(12000, 32768**2, 100)
            e.transcript(dict(text='ここまでの部分を説明してくれる？', stability=.01), 12480)
            self.assertIsNone(e.end_reason(12650))
            self.assertIsNone(e.end_reason(12700))
            self.assertEqual(e.end_reason(12850), 'request_silence' if adaptive else None)
            e.observe_pcm(12720, 32768**2, 100)
            self.assertIsNone(e.end_reason(13200))

    def test_adaptive_waits_through_correction_even_on_stable_question_and_cloud_end(self):
        for pause in (400, 700, 800):
            e = SpeechEndpoint(800, japanese=True, adaptive=True)
            e.observe_pcm(6000, 32768**2, 100)
            e.transcript(dict(text='話を聞いてくれる？', segment_final=True), 6210)
            e.activity(dict(type='SPEECH_ACTIVITY_END', offset_ms=6220))
            self.assertIsNone(e.end_reason(6000 + pause))
            e.observe_pcm(6010 + pause, 32768**2, 100)
            self.assertIsNone(e.end_reason(6910 + pause))
            e.transcript(dict(text='いや、えーっと…', segment_final=True), 6960 + pause)
            self.assertIsNone(e.end_reason(7200 + pause))


    def test_thinking_or_unfinished_clause_does_not_handover(self):
        for ending in ['聞いてくれると思うんだけど。','もう少し待ってね。','今何だったっけ？',
                       'やってくれないよね。','何が良かったかといえば。','やらなくてもいい？']:
            e = SpeechEndpoint(800, japanese=True, adaptive=True)
            e.observe_pcm(12000, 32768**2, 100)
            e.transcript(dict(text=ending, stability=.01), 12400)
            e.activity(dict(type='SPEECH_ACTIVITY_END', offset_ms=12300))
            self.assertIsNone(e.end_reason(12900))

    def test_short_request_to_wait_keeps_a_thinking_pause(self):
        e = SpeechEndpoint(800, japanese=True, adaptive=True)
        e.observe_pcm(2500, 32768**2, 100)
        e.transcript(dict(text='ちょっと待って。そうだったっけ？', segment_final=True), 2700)
        e.activity(dict(type='SPEECH_ACTIVITY_END', offset_ms=2580))
        self.assertIsNone(e.end_reason(4980))
        self.assertEqual(e.end_reason(5600), 'speech_activity_end')

    def test_reflex_suppresses_low_rumble_without_changing_stt(self):
        onset = SpeechOnset(-38)
        self.assertIsNotNone(onset.feed(sound(80, 50)))
        reflex = SpeechOnset(-38)
        self.assertIsNone(reflex.feed(sound(120, 50), visual=True))
        self.assertIsNone(reflex.feed(bytes(3200)+sound(60), visual=True))
        self.assertIsNotNone(reflex.feed(sound(20), visual=True))


class PreviewEdge(EdgeClients):
    text = 'いまの説明をもう一度最初から話してくれる？'

    def __init__(self, correction=''):
        self.correction = correction
        self.spoken = []
        self.drafted = asyncio.Event()
        self.confirm = asyncio.Event()

    async def transcribe_frames(self, frames, emit, **kwargs):
        self.notify = emit
        async for _ in frames:
            pass
        await emit(dict(kind='stt_partial', text=self.text, stability=.92))
        await self.confirm.wait()
        return self.final_text, {}

    @property
    def final_text(self):
        return getattr(self, 'confirmed', self.text+self.correction)

    async def generate(self, text, **options):
        options['before_send'](450, 100, 1)
        same = text == self.text
        phrase = '順番に話すよ。' if same else 'ここでやめるよ。'
        obj = dict(speech=phrase, expression='joy' if same else 'neutral', motion='nod')
        yield '{"public_output":'+json.dumps(obj)+','
        self.drafted.set()
        await asyncio.sleep(.01)
        yield '"delivery":"plain"}'

    generate.ray_public_output = True

    async def synthesize_stream(self, texts, **options):
        async for line in texts:
            self.spoken.append(line)
            yield (b'\x01\x00' if len(self.spoken)==1 else b'\x02\x00')*2400


class SessionTests(unittest.IsolatedAsyncioTestCase):
    async def check(self, *, correction='', stop=False, revise_context=False, spelling=False):
        with tempfile.TemporaryDirectory() as path:
            store = MemoryStore(Path(path)/'talk.db')
            cfg = ProviderSettings(api_enabled=True, stt_api_enabled=True, memory_enabled=False,
                                   voice_speculative=True, monthly_reply_llm_usd=1)
            edge = PreviewEdge(correction)
            if spelling:
                edge.text = 'いまの説明をもう一度最初から話して欲しい。'
                edge.confirmed = edge.text.replace('欲しい', 'ほしい')
            actions, audio = [], []
            expressions = []
            async def receive(msg):
                actions.append(msg['kind'])
                if msg['kind'] == 'character_action':
                    self.assertTrue(msg.get('anticipate'))
                    expressions.append(msg['expression'])
            async def pcm(token, data):
                audio.append(data)
            async def local(controller, text):
                return {'reaction':'neutral'}, {}
            s = FastVoiceSession(cfg, store, path, edge, receive, pcm)
            try:
                with patch('ravora.early_reaction.EarlyReactions._classify',local):
                    uid = uuid.uuid4().hex
                    await s.start_audio(uid,'ja-JP')
                    block = sound(100)
                    for _ in range(52):
                        await s.audio_chunk(uid,block)
                        await asyncio.sleep(0)
                    for _ in range(3):
                        await s.audio_chunk(uid, bytes(3200))
                        await asyncio.sleep(0)
                    await s.end_audio(uid)
                    await asyncio.wait_for(edge.drafted.wait(), 4)
                    await asyncio.sleep(.03)
                    self.assertFalse(edge.spoken)
                    self.assertFalse(audio)
                    self.assertNotIn('character_action', actions)
                    self.assertEqual(actions.count('listen_onset'), 1)
                    if stop:
                        old = edge.notify
                        await s.cancel()
                        self.assertFalse(audio)
                        self.assertFalse(edge.spoken)
                        self.assertFalse(expressions)
                        following = uuid.uuid4().hex
                        await s.start_audio(following, 'ja-JP')
                        before = len(actions)
                        await old(dict(kind='stt_partial', text='これはもう前の発話です。', stability=.99))
                        self.assertEqual(actions[before:], [])
                        self.assertFalse(audio)
                        self.assertFalse(expressions)
                        await s.cancel()
                    else:
                        if revise_context:
                            s.prompts = {**s.prompts, 'ja-JP':s.prompts['ja-JP']+'\n語調を穏やかに。'}
                        edge.confirm.set()
                        await asyncio.wait_for(s.task, 4)
                        self.assertEqual(s.phase,'generated',actions)
                        self.assertEqual(edge.spoken, ['ここでやめるよ。' if correction else '順番に話すよ。'])
                        self.assertEqual(audio[0][0], 1)
                        self.assertEqual(actions.count('character_action'),1)
                        self.assertEqual(expressions, ['neutral' if correction else 'joy'])
                    with store.connect() as db:
                        self.assertEqual(db.execute('SELECT sum(played) FROM conversation_turns').fetchone()[0],0)
                        self.assertEqual(db.execute('SELECT count(*) FROM conversation_turns WHERE viewer=? AND (comment!="" OR reply!="")',('voice-draft',)).fetchone()[0],0)
                    if not stop:
                        self.assertFalse(s.played(s.token, s.expected_frames-1))
                        owner = s.s.mode + ':' + s.viewer
                        self.assertFalse(store.history(owner, developer_session=s.inbox.session))
                        self.assertTrue(s.played(s.token, s.expected_frames))
                        self.assertFalse(s.played(s.token, s.expected_frames))
                        self.assertFalse(store.history(owner, developer_session='unrelated'))
                        self.assertEqual(store.history(owner, developer_session=s.inbox.session)[0],
                                         ('user',edge.final_text))
                        with patch('ravora.conversation.sensitive', side_effect=lambda line: line == edge.final_text):
                            self.assertFalse(store.history(owner, developer_session=s.inbox.session))
                        with self.assertRaises(ValueError):
                            store.history(owner, turn_id=s.token['turn_id'], developer_session=s.inbox.session)
                        with store.connect() as db:
                            self.assertEqual(db.execute('SELECT count(*) FROM conversation_turns WHERE played=1 AND viewer!="voice-draft"').fetchone()[0],1)
                            self.assertEqual(db.execute('SELECT count(*) FROM conversation_turns WHERE played=1 AND viewer="voice-draft"').fetchone()[0],0)
            finally:
                await s.close()

    async def test_adopt_only_after_transcript_matches(self):
        await self.check()

    async def test_adopt_auxiliary_spelling_but_store_the_confirmed_text(self):
        await self.check(spelling=True)

    async def test_changed_negative_tail_discards_pcm(self):
        await self.check(correction='いや、やっぱりやめて。')

    async def test_context_changed_after_draft_discards_pcm(self):
        await self.check(revise_context=True)

    async def test_cancel_never_emits_or_promotes_draft(self):
        await self.check(stop=True)
