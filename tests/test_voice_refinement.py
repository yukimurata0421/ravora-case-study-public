"""日本語音声の終話と先行生成。録音や外部APIを必要としない回帰試験。"""
import unittest
from unittest.mock import patch

from ravora.fast_voice import SpeechEndpoint


class NoiseTests(unittest.TestCase):
    silence = [0]*160
    transient = [3000, -3000]*80

    def stream(self, score=.04):
        with patch('ravora.voice_activity.speech_model',return_value=None):
            e = SpeechEndpoint(500, japanese=True, adaptive=True)
        d = e.quiet_speech
        d.model = object()
        d._infer = lambda block: None
        d.probability = score
        for n in range(10000, 10100, 10):
            e.observe_samples(n, [800]*160, 0)
        e.transcript({'text':'この話の要点を一つ教えて。','stability':.95},10100)
        for n in range(10100,10600,10):
            e.observe_samples(n,self.silence,0)
        return e

    def test_noise_does_not_take_over_the_turn(self):
        for split in [True,False]:
            e = self.stream()
            if split:
                e.split_here()
            for n in range(10600,10640,10):
                e.observe_samples(n,self.transient,0)
            self.assertFalse(e.can_finish_segment(10640,e.interim))
            self.assertTrue(e.quiet_speech.waiting(10640))
            for n in range(10640,10800,10):
                e.observe_samples(n,self.silence,0)
            self.assertEqual((e.last_loud_ms,e.pause.resumed,e.diagnostics['ignored_bursts']),(10090,0,1))
            self.assertFalse(e.quiet_speech.waiting(10800))

    def test_real_resumption_wins(self):
        for kind in ('long','again','speech','missing','broken'):
            with self.subTest(kind=kind):
                e = self.stream()
                e.split_here()
                if kind=='missing':
                    e.quiet_speech.model=None
                e.observe_samples(10600,self.transient,0)
                for n in range(10610,10680,10):
                    if kind=='broken':
                        e.quiet_speech._infer=None
                    if kind=='speech':
                        e.quiet_speech.probability=.6
                    block=self.transient if kind=='long' or (kind=='again' and n==10660) else self.silence
                    e.observe_samples(n,block,0)
                self.assertGreaterEqual(e.last_loud_ms,10600)
                self.assertEqual(e.pause.resumed,1)
                self.assertIsNone(e.end_reason(10950))


class EarlyGenerationTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_complete_long_request_can_use_first_pause(self):
        import asyncio
        from ravora.host_pipeline import PhrasePause, VoiceLead
        for suffix, expected in (('感想を教えてくれる？', True), ('どこまで。', False),
                                 ('あ、待って。', False), ('気づいたのは、', False)):
            lead=VoiceLead(lambda _: ())
            self.addAsyncCleanup(lead.close)
            text = '昨日の話をもう少し説明するね。'*9 + suffix
            pause=PhrasePause()
            pause.feed(12000,True,100)
            pause.feed(12200,False,200)
            lead.observe(dict(text=text,stability=.01),12200)
            lead.offer(12200,200,False,None,lambda *_: asyncio.sleep(0),pause=pause,update=True)
            self.assertEqual(bool(lead.draft), expected, suffix)
            if expected:
                lead.observe(dict(text=text+'まだ待って。'),12210)
                lead.offer(12210,210,False,None,lambda *_: asyncio.sleep(0),pause=pause,update=True)
                self.assertEqual(lead.attempts,1)
                pause.feed(12250,True,20)
                lead.checkpoint(pause,12250,lambda _:None)
                self.assertIsNone(lead.take(text,None))


class LongReplyTests(unittest.TestCase):
    def test_long_delivery_before_speech(self):
        from ravora.host_reply import HostReply, schema
        from ravora.ray_character import CharacterError
        source = '本当に嬉しかった。'*14 + 'この後どうしようか？'
        for acting in (False,True):
            spec = schema(kanon=acting,focus_text=source)
            self.assertEqual(spec['propertyOrdering'][0],'delivery')
            wire = '{"delivery":"happy",' + ('"acting":"warm",' if acting else '') + (
                '"public_output":{"speech":"ちょっと一息つこう。","expression":"neutral","motion":"none"}}')
            for call in ('closed_speech','preview_output'):
                reply = HostReply(None,100,kanon=acting,focus=True,source=source)
                self.assertTrue(getattr(reply,call)(wire))
                with self.assertRaises(CharacterError):
                    reply.expand(wire.replace('happy','plain'))
                reply.expand(wire)
                self.assertEqual(reply.decision,'happy')
                self.assertEqual(reply.acting,'warm' if acting else '')
                self.assertIsNone(HostReply(None,100,kanon=acting,focus=True,source=source).closed_speech(
                    wire.replace('happy','unknown')))

    def test_unmeasured_time(self):
        from ravora.host_reply import _capability_limit
        self.assertIn('測ってない', _capability_limit('もうこんな時間経ってた？','早かったね。'))
        self.assertEqual(_capability_limit('二時間経ってたの？','二時間だね。'),'二時間だね。')


class NativeActingTests(unittest.TestCase):
    def test_acting_belongs_to_one_reply(self):
        from ravora.local_voice import KanonStream
        from unittest.mock import Mock
        backend = Mock(spec=['create_styled','create'])
        backend.create_styled.side_effect = RuntimeError('probe')
        shared = KanonStream(None,backend)
        self.assertTrue(shared.native_acting)
        a = shared.with_acting(lambda:'ironic')
        b = shared.with_acting(lambda:'serious')
        for voice in (b,a):
            with self.assertRaisesRegex(RuntimeError,'probe'):
                voice.render('そうだね。')
        self.assertEqual([call.args[-1] for call in backend.create_styled.call_args_list],['serious','ironic'])
        with self.assertRaisesRegex(ValueError,'INVALID_LOCAL_ACTING'):
            shared.with_acting(lambda:'fear').render('今はやめておこう。')
        self.assertEqual(backend.create_styled.call_count,2)
        self.assertIsNone(shared._acting)
        self.assertFalse(KanonStream(None,Mock(spec=['create'])).native_acting)


class StreamingActingTests(unittest.IsolatedAsyncioTestCase):
    def test_streamed_decision_precedes_the_reply(self):
        from ravora.host_pipeline import PrivateSpeech
        from ravora.ray_character import CharacterError

        text = 'うまくいったのは正直ちょっと嬉しい。'*8
        wire = ('{"delivery":"happy","acting":"serious","public_output":'
                '{"speech":"次は手順を確認しよう。","expression":"neutral","motion":"none"}}')
        for cut in range(len(wire)+1):
            draft = PrivateSpeech(None, 100, kanon=True, source=text, local_preview=True)
            lines = [v for part in (wire[:cut], wire[cut:]) if (v := draft.feed(part))]
            self.assertEqual(lines, ['次は手順を確認しよう。'])
            self.assertEqual(draft.finish().speech, lines[0])
            self.assertEqual((draft.reply.decision, draft.reply.acting), ('happy', 'serious'))

        draft = PrivateSpeech(None, 100, kanon=True, source=text, local_preview=True)
        draft.feed(wire)
        with self.assertRaises(CharacterError):
            draft.reply.expand(wire.replace('serious', 'amused'))

    async def test_parallel_render_does_not_share_acting(self):
        import asyncio
        import wave
        from ravora.local_voice import KanonStream

        class Voice:
            def create_styled(self, line, output, acting):
                with wave.open(str(output), 'wb') as f:
                    f.setparams((1, 2, 24000, 0, 'NONE', ''))
                    f.writeframes(acting[0].encode() + bytes(1))

        shared = KanonStream(None, Voice())

        async def render(acting):
            async def words():
                yield '同じ言葉だよ。'
                await asyncio.sleep(0)
                yield 'もう一度。'
            stream = shared.with_acting(lambda: acting).stream(words(), None)
            return b''.join([pcm async for pcm in stream])
        self.assertEqual(await asyncio.gather(render('ironic'), render('serious')), [b'i\0i\0', b's\0s\0'])
