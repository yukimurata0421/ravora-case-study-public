import asyncio
from array import array
import json
from pathlib import Path
import tempfile
import unittest
import uuid

from ravora.conversation import MemoryStore
from ravora.edge_grpc import EdgeClients
from ravora.fast_voice import FastVoiceSession, SpeechEndpoint
from ravora.host_delivery import LABELS, compact, parse_estimate, select, stable_interim
from ravora.host_reply import HostReply
from ravora.ray_character import CharacterError, PublicDecoder
from ravora.settings import ProviderSettings


TEXT = 'このまま進めて、途中で電源が落ちたりしないか心配なんだよね。'
SPEECH = '一緒に予備電源を確認しよう。'
PUBLIC = dict(speech=SPEECH, expression='concerned', motion='nod')


def estimate(label='fear', score=.91, contrast=.1, text=TEXT):
    probs = {k:(score if k == label else (1-score)/5) for k in LABELS}
    return parse_estimate({'delivery':dict(type='choice', choice=label, probabilities=probs),
                           'host_contrast':dict(type='noul', noul=contrast)}, text, partial=True)


class DeliveryTests(unittest.TestCase):
    def test_close_interim_choices_cannot_lock_the_final_delivery(self):
        scores = dict.fromkeys(LABELS, 0.)
        scores.update(annoyed=.60, surprise=.35, plain=.05)
        data = dict(delivery=dict(type='choice', choice='annoyed', probabilities=scores))
        self.assertIsNone(parse_estimate(data, TEXT, partial=True))
        self.assertEqual(parse_estimate(data, TEXT).label, 'annoyed')
        scores.update(annoyed=.75, surprise=.20)
        self.assertEqual(parse_estimate(data, TEXT, partial=True).label, 'annoyed')

    def test_early_estimate_survives_abstention_not_transcript_revision(self):
        early = estimate()
        self.assertEqual(select(TEXT+'ね。', early, estimate('plain', .3)), early)
        self.assertIsNone(select('全然違う発言', early))
        self.assertIsNone(select(TEXT+'今のは冗談だよ。', early))
        self.assertEqual(compact('電源 が、落ちる'), '電源が落ちる')
        self.assertNotIn('電源', repr(early))

    def test_weak_partial_does_not_override_longer_statement(self):
        partial = estimate('plain', .65)
        self.assertEqual(select(TEXT, partial), partial)
        self.assertIsNone(select(TEXT+'ここから一番心配していることについてもう少し話していいかな。'*3, partial))

    def test_contradiction_and_abstention(self):
        self.assertEqual(estimate('irony', .86, .94).label, 'irony')
        self.assertFalse(estimate('irony', .86, .1).label)
        self.assertFalse(estimate('happy', .7, .8).label)
        self.assertFalse(estimate('plain', .57).label)
        self.assertIsNone(parse_estimate({'delivery':{}}, TEXT))
        self.assertIsNone(estimate(score=float('nan')))

    def test_lts_uses_separate_floors_for_interim_and_confirmed_text(self):
        def label(score, partial, model='jev-1.16.0', contrast=.02):
            scores = {k:(score if k == 'plain' else (1-score)/5) for k in LABELS}
            answers = dict(delivery=dict(type='choice', choice='plain', probabilities=scores),
                           host_contrast=dict(type='noul', noul=contrast))
            return parse_estimate(answers, TEXT, partial=partial, model=model).label
        self.assertFalse(label(.68, True))
        self.assertEqual(label(.70, True), 'plain')
        self.assertFalse(label(.54, False))
        self.assertEqual(label(.55, False), 'plain')
        self.assertFalse(label(.55, False, contrast=.9))
        for model in (None, 'jev-1.14.0', 'unknown'):
            self.assertEqual(label(.68, True, model), 'plain')
            self.assertFalse(label(.55, False, model))

    def test_interim_stability(self):
        self.assertTrue(stable_interim(dict(text=TEXT, stability=.8)))
        self.assertFalse(stable_interim(dict(text=TEXT, stability=.5)))
        self.assertFalse(stable_interim(dict(text='あのね', segment_final=True)))

    def test_short_pause_and_resume(self):
        det = SpeechEndpoint(800, japanese=True)
        det.observe_pcm(1400, 32768**2, 100)
        det.activity(dict(type='SPEECH_ACTIVITY_END', offset_ms=1400))
        det.transcript(dict(text='いま確認してくれる？', stability=.9), 1480)
        self.assertIsNone(det.end_reason(1710))
        self.assertEqual(det.end_reason(1760), 'speech_activity_end')
        samples = array('h',[0]*1440+[1000]*160)
        det.observe_samples(1800, samples, 160000000)
        self.assertIsNone(det.end_reason(2170))

    def test_long_pause_inside_explanation(self):
        det = SpeechEndpoint(800, japanese=True)
        det.observe_pcm(12000, 32768**2, 100)
        det.activity(dict(type='SPEECH_ACTIVITY_END', offset_ms=12000))
        det.transcript(dict(text='それで、例えば', stability=.9), 12000)
        self.assertIsNone(det.end_reason(14750))
        self.assertTrue(det.end_reason(15000))

    def test_rhetorical_question_is_not_an_invitation(self):
        for phrase in ('それで本当に合ってるんだっけ？', '大事なところは見えないよね？', '比べなくてもいい？'):
            endpoint = SpeechEndpoint(800, japanese=True)
            endpoint.observe_pcm(4000, 32768**2, 100)
            endpoint.activity(dict(type='SPEECH_ACTIVITY_END', offset_ms=4100))
            endpoint.transcript(dict(text=phrase, stability=.95), 4600)
            self.assertIsNone(endpoint.end_reason(6500))

    def test_short_complete_statement_keeps_configured_silence(self):
        endpoint = SpeechEndpoint(800, japanese=True)
        endpoint.observe_pcm(4200, 32768**2, 100)
        endpoint.activity(dict(type='SPEECH_ACTIVITY_END', offset_ms=4200))
        endpoint.transcript(dict(text='今朝は久しぶりに散歩に行ってきました。', stability=.9), 4500)
        self.assertIsNone(endpoint.end_reason(4990))
        self.assertEqual(endpoint.end_reason(5000), 'speech_activity_end')

    def test_local_speech_can_be_prepared_but_not_released(self):
        h = HostReply(estimate(), 64, kanon=True)
        wire = json.dumps(dict(acting='warm', public_output=PUBLIC, delivery='happy'), ensure_ascii=False)
        decoder = PublicDecoder(structured=True, expand_wire=h.expand)
        split = wire.index('"expression"')
        self.assertIsNone(h.kanon_text(wire[:split-4]))
        self.assertEqual(h.kanon_text(wire[:split]), SPEECH)
        self.assertIsNone(h.kanon_text(wire))
        self.assertFalse(decoder.feed(wire))
        self.assertEqual(decoder.feed('', final=True)[0].speech, SPEECH)
        self.assertEqual((h.decision, h.model_choice, h.acting), ('fear','happy','warm'))

    def test_invalid_final_never_releases_preview(self):
        h = HostReply(None, 64)
        wire = json.dumps(dict(public_output=PUBLIC, delivery='hold'))
        self.assertEqual(h.preview_output(wire).speech, SPEECH)
        for wrong in (wire.replace('hold','other'),wire[:-1]+',"delivery":"plain"}',
                      json.dumps(dict(public_output=dict(PUBLIC,speech='違う文'), delivery='hold'))):
            with self.assertRaises(CharacterError):
                h.expand(wrong)


class Stream(EdgeClients):
    def __init__(self, invalid):
        self.invalid = invalid
        self.prepared = asyncio.Event()
        self.released = asyncio.Event()

    async def transcribe_frames(self, frames, emit, **kwargs):
        async for _ in frames:
            await emit(dict(kind='stt_partial',text=TEXT,stability=.9))
        return TEXT, {}

    async def generate(self, text, **kwargs):
        self.options = kwargs
        yield '{"public_output":'+json.dumps(PUBLIC)+','
        await asyncio.wait_for(self.prepared.wait(), 2)
        if self.released.is_set():
            raise AssertionError('audio released before validation')
        yield '"delivery":"invalid"}' if self.invalid else '"delivery":"hold"}'

    generate.ray_public_output = True

    async def synthesize_stream(self, texts, **kwargs):
        async for text in texts:
            self.spoken = text
            self.prepared.set()
            yield bytes(4800)


class HostStreamTests(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, invalid):
        with tempfile.TemporaryDirectory() as path:
            store = MemoryStore(Path(path)/'conversation.sqlite3')
            edge = Stream(invalid)
            messages = []
            async def emit(data):
                messages.append(data)
            async def audio(token, data):
                edge.released.set()
            s = FastVoiceSession(ProviderSettings(memory_extractor='local_rules'), store, path,
                                 edge, emit, audio, mock=True)
            try:
                uid = uuid.uuid4().hex
                await s.start_audio(uid, 'ja-JP')
                s.early.japanese_voice = True
                async def classify(text):
                    return dict(reaction='neutral', _host_delivery=estimate()), {}
                s.early.classify = classify
                await s.audio_chunk(uid, b'\x00\x10'*3200)
                async with asyncio.timeout(3):
                    while not s.early.delivery:
                        await asyncio.sleep(.01)
                await s.end_audio(uid)
                await asyncio.wait_for(s.task, 5)
                self.assertTrue(edge.options.get('host_reply'),messages)
                self.assertEqual(edge.spoken, SPEECH)
                self.assertNotIn('_host_delivery', json.dumps(messages))
                self.assertEqual(edge.released.is_set(), not invalid)
                self.assertEqual(s.phase,'failed' if invalid else 'generated', messages)
                if not invalid:
                    with store.connect() as db:
                        metrics, played = db.execute('SELECT metrics,played FROM conversation_turns').fetchone()
                    self.assertFalse(played)
                    self.assertEqual(json.loads(metrics)['host_delivery_selected'],'fear')
            finally:
                await s.close()

    async def test_held_until_valid(self):
        await self.exercise(False)

    async def test_rejected_suffix(self):
        await self.exercise(True)
