"""並列分類の入力境界・課金・破棄。合成したテスト入力だけを使う。"""
import asyncio
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest

from ravora.conversation import MemoryStore
from ravora.settings import ProviderSettings, SettingsError
from ravora.voice_delivery import ParallelDelivery


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    text = 'この前の相談についてもう少し聞いてほしいんだ。'*6

    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.store = MemoryStore(Path(root.name)/'calls.sqlite3')
        self.gate = asyncio.Event()
        self.result = '{"delivery":"fear"}'
        self.spoken = []

        async def classify(text, spec, *, before_send, usage, model):
            before_send(1600, 100)
            self.spoken.append(text)
            await self.gate.wait()
            usage.update(input_tokens=255, output_tokens=18)
            return self.result

        self.cfg = SimpleNamespace(monthly_reply_llm_usd=1, gemini_model='gemini-3.5-flash-lite', mode='cloud')
        self.session = SimpleNamespace(store=self.store, s=self.cfg, token=None,
            clients=SimpleNamespace(classify_delivery=classify), inbox=SimpleNamespace(session='test'),
            input_current=lambda key:key=='active')
        self.probe = ParallelDelivery(self.session, 'active')
        self.addAsyncCleanup(self.probe.close)

    def states(self):
        with self.store.connect() as db:
            return [tuple(row) for row in db.execute(
                "select status,attempted,input_tokens from api_usage order by rowid")]

    def test_default_is_off(self):
        self.assertFalse(ProviderSettings().voice_parallel_delivery)
        with self.assertRaises(SettingsError):
            ProviderSettings(voice_parallel_delivery=True).validate()

    async def test_overlap_and_exact_match(self):
        self.probe.offer('短い質問')
        self.probe.offer(self.text)
        self.probe.offer(self.text, final=True)
        await asyncio.sleep(0)
        self.assertIsNone(self.probe.ready(self.text))
        self.gate.set()
        await asyncio.gather(*self.probe.jobs.values())
        self.assertEqual(self.spoken,[self.text])
        self.assertIsNone(self.probe.ready(self.text+'いや、違う。'))
        self.assertEqual(self.probe.ready(self.text),'fear')
        self.assertEqual(self.states(),[('accepted',1,255)])
        self.session.input_current=lambda key:False
        self.assertIsNone(self.probe.ready(self.text))

    async def test_cancellation_and_budget(self):
        self.probe.offer(self.text)
        await asyncio.sleep(0)
        await self.probe.close()
        self.assertIsNone(self.probe.ready(self.text))
        self.assertEqual(self.states(),[('outcome_unknown',1,None)])

    async def test_no_dispatch_on_limit(self):
        self.cfg.monthly_reply_llm_usd = .000001
        self.probe.offer(self.text)
        self.gate.set()
        await asyncio.gather(*self.probe.jobs.values())
        self.assertEqual(self.spoken,[])
        self.assertIsNone(self.probe.ready(self.text))
        self.assertEqual(self.states(),[('cancelled_before_send',0,None)])

    async def test_reject_and_final_retry_only_for_new_words(self):
        self.result = '{"delivery":"fear","delivery":"irony"}'
        self.gate.set()
        for extra in ('a','b','c'):
            self.probe.offer(self.text+extra)
        self.probe.offer(self.text+'d',final=True)
        await asyncio.gather(*self.probe.jobs.values())
        self.assertEqual(self.spoken,[self.text+x for x in 'abd'])
        self.assertFalse(any(self.probe.ready(text) for text in self.spoken))
        self.assertEqual(self.states(),[('failed',1,255)]*3)


class LagTests(unittest.TestCase):
    def test_partial_growth_during_quiet_only_closes_stt(self):
        from ravora.fast_voice import SpeechEndpoint
        e = SpeechEndpoint(500, japanese=True, adaptive=True)
        e.quiet_speech.model = object()
        e.quiet_speech.probability = .1
        e.pause.active = True
        e.last_loud_ms = 10000
        prefix = 'これまでのことを一度話しておくね。'*7
        e.transcript({'text':prefix+'もう少し調べ。'},10400)
        self.assertFalse(e.recognizer_behind(10650))
        e.transcript({'text':prefix+'もう少し調べた。'},10600)
        self.assertFalse(e.recognizer_behind(10600))
        self.assertTrue(e.recognizer_behind(10700))
        self.assertIsNone(e.end_reason(10700))
        e.quiet_speech.burst_start=10650
        self.assertFalse(e.recognizer_behind(10700))
        e.quiet_speech.burst_start=None
        e.transcript({'text':prefix+'訂正する、待って。'},10700)
        self.assertFalse(e.recognizer_behind(10700))
        e.last_loud_ms=10710
        self.assertFalse(e.recognizer_behind(10720))


class AttackTests(unittest.TestCase):
    def test_soft_onset_on_its_own_is_never_lost(self):
        from ravora.voice_activity import QuietSpeech
        d = QuietSpeech()
        d.model = object()
        d._infer = lambda block: None
        low = [370]*160
        self.assertFalse(d.observe(low, 370**2*160, 460, 12000, True))
        self.assertTrue(d.waiting(12000))
        self.assertTrue(d.observe([0]*160, 0, 470, 12010, False))
        self.assertFalse(d.waiting(12010))

    def test_impulse_cannot_mask_later_speech(self):
        from ravora.voice_activity import QuietSpeech
        d = QuietSpeech()
        d.model = object()
        d._infer = lambda block: None
        self.assertFalse(d.observe([370]*160, 370**2*160, 460, 12000, True))
        self.assertFalse(d.observe([2600,-2600]*80, 2600**2*160, 470, 12010, True))
        d.probability = .8
        self.assertTrue(d.observe([600]*160, 600**2*160, 480, 12020, True))
        self.assertFalse(d.waiting(12020))


class IrodoriTests(unittest.TestCase):
    def test_render_only(self):
        from ravora.irodori_voice import CAPTIONS, spoken_line
        from ravora.host_reply import ACTING
        self.assertEqual(set(CAPTIONS), set(ACTING))
        self.assertEqual(spoken_line('３つ選ぶよ'), 'みっつ選ぶよ。')
        self.assertEqual(spoken_line('3つ目は？'), 'みっつ目は？')
        for line in ('13つ。', '0.3つ。', '1つき。', '次は？', 'あ'*130):
            self.assertEqual(spoken_line(line), line)


class ResumptionTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_a_new_pause_with_new_words_can_take_the_second_slot(self):
        from ravora.host_pipeline import PhrasePause, VoiceLead
        lead = VoiceLead(lambda _: ())
        self.addAsyncCleanup(lead.close)
        pause = PhrasePause()
        base = '昨日の打ち合わせの背景をもう少し説明するよ。' * 6
        first = base + '感想を教えてくれる？'
        second = first + 'やっぱり、どれが一番いいか教えてくれる？'

        def offer(t, quiet):
            lead.offer(t, quiet, False, None, lambda *_: asyncio.sleep(0), pause=pause, update=True)

        pause.feed(12000, True, 100)
        pause.feed(12300, False, 300)
        lead.observe(dict(text=first, stability=.9), 12300)
        offer(12300, 300)
        self.assertEqual(lead.attempts, 1)
        pause.feed(12400, True, 100)
        lead.checkpoint(pause, 12400, lambda _: None)
        lead.observe(dict(text=second, stability=.9), 12400)
        offer(12400, 0)
        pause.feed(12430, True, 30)
        pause.feed(12730, False, 300)
        offer(12730, 300)
        self.assertEqual(lead.attempts, 1)
        lead.observe(dict(text=second, stability=.9), 12730)
        offer(12730, 300)
        self.assertEqual(lead.attempts, 2)
        self.assertIsNone(lead.take(first, None))
