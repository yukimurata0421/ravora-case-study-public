import importlib.util
import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import wave

if not importlib.util.find_spec('numpy'):
    raise unittest.SkipTest('media extra required')
import numpy as np

from ravora.conversation import MemoryStore
from ravora.local_voice import KanonStream, RATE, resample
from ravora.providers import ProviderError
from ravora.settings import ProviderSettings, SettingsError
from test_host_pipeline import PreviewEdge, ordered_reaction, sound as tone
from ravora.fast_voice import FastVoiceSession

LINE = '先に片づけるのが良さそうだね。残りは明日でも間に合うよ。'


class Speech:
    def __init__(self, fail_at=None):
        self.fail_at, self.lines = fail_at, []

    def create(self, text, output):
        self.lines.append(text)
        if len(self.lines) == self.fail_at:
            raise ProviderError('LOCAL_TTS_CONNECTION_FAILED')
        with wave.open(str(output), 'wb') as wav:
            wav.setparams((1, 2, 44100, 0, 'NONE', ''))
            wav.writeframes(np.full(44100, 1000*len(self.lines), '<i2').tobytes())


async def once(*texts):
    for text in texts:
        yield text


class StreamTests(unittest.IsolatedAsyncioTestCase):
    async def run_stream(self, speech, *texts):
        rest, codes = [], []
        async def fallback(remaining, exc):
            codes.append(str(exc))
            async for text in remaining:
                rest.append(text)
                yield b'\1\0'
        packets = [p async for p in KanonStream(None, speech).stream(once(*texts), fallback)]
        return packets, rest, codes

    async def test_first_part_is_released_before_the_rest_is_rendered(self):
        speech = Speech()
        stream = KanonStream(None, speech).stream(once(LINE), None)
        first = await anext(stream)
        self.assertEqual(speech.lines, ['先に片づけるのが良さそうだね。'])
        rest = [p async for p in stream]
        self.assertEqual(''.join(speech.lines), LINE)
        self.assertEqual(len(first)+sum(map(len, rest)), 2*2*RATE)
        self.assertTrue(all(len(p) % 2 == 0 for p in [first, *rest]))

    async def test_only_unspoken_parts_go_to_the_fallback(self):
        _, rest, codes = await self.run_stream(Speech(fail_at=1), LINE, '続きだよ。')
        self.assertEqual(rest, [LINE, '続きだよ。'])
        _, rest, codes = await self.run_stream(Speech(fail_at=2), LINE, '続きだよ。')
        self.assertEqual(rest, ['残りは明日でも間に合うよ。', '続きだよ。'])
        self.assertEqual(codes, ['LOCAL_TTS_CONNECTION_FAILED'])

    def test_resampling_keeps_length_level_and_pitch(self):
        tone = np.rint(8000*np.sin(2*np.pi*440*np.arange(44100)/44100)).astype('<i2')
        out = np.frombuffer(resample(tone, 44100), '<i2')
        self.assertEqual(len(out), RATE)
        self.assertEqual(int(np.argmax(np.abs(np.fft.rfft(out)))), 440)
        self.assertLess(abs(np.abs(out[2000:-2000]).max()-8000), 80)
        self.assertEqual(resample(np.zeros(0, '<i2'), 44100), b'')


class TextEdge(PreviewEdge):
    async def generate(self, text, **options):
        options['before_send'](450, 100, 1)
        yield json.dumps({'public_output':dict(speech='順番に話すよ。', expression='neutral', motion='nod')})

    generate.ray_public_output = True


class SessionTests(unittest.IsolatedAsyncioTestCase):
    async def talk(self, speech, *, speculative, language='ja-JP'):
        self.enterContext(patch('ravora.early_reaction.EarlyReactions._classify',
                                return_value=({'reaction': 'neutral'}, {})))
        with tempfile.TemporaryDirectory() as path:
            store = MemoryStore(Path(path)/'talk.db')
            cfg = ProviderSettings(api_enabled=True, stt_api_enabled=True, memory_enabled=False,
                                   voice_speculative=speculative, monthly_reply_llm_usd=1)
            edge, sound, messages = TextEdge(), [], []
            edge.local_voice = KanonStream(None, speech)
            async def send(message): messages.append(message)
            async def pcm(_token, data): sound.append(data)
            session = FastVoiceSession(cfg, store, path, edge, send, pcm)
            try:
                await session.start_text('a'*32, 'この机を先に片づけた方がいいかな？', language=language)
                await asyncio.wait_for(asyncio.gather(session.task, return_exceptions=True), 10)
                with store.connect() as db:
                    calls = db.execute('''SELECT a.model,a.mode,p.state,p.code FROM provider_calls p
                        JOIN api_usage a ON a.id=p.id WHERE p.provider='tts' ORDER BY p.rowid''').fetchall()
                    usage = db.execute('SELECT status FROM speech_usage').fetchall()
            finally:
                await session.close()
            done = [m for m in messages if m['kind'] == 'complete']
            return calls, usage, sound, done and done[0]['metrics'], messages

    async def test_reply_uses_kanon_without_cloud_characters(self):
        calls, usage, sound, metrics, messages = await self.talk(Speech(), speculative=False)
        self.assertTrue(metrics, messages)
        self.assertEqual([tuple(c) for c in calls], [(KanonStream.voice, 'local', 'accepted', None)])
        self.assertEqual(usage, [])
        self.assertEqual(metrics['tts_route'], 'kanon')
        self.assertTrue(sound)

    async def test_failed_kanon_is_recorded_and_google_speaks(self):
        calls, usage, sound, metrics, messages = await self.talk(Speech(fail_at=1), speculative=False)
        self.assertTrue(metrics, messages)
        self.assertEqual([(c[1], c[2]) for c in calls], [('local', 'failed'), ('cloud', 'accepted')])
        self.assertEqual([u[0] for u in usage], ['completed'])
        self.assertEqual(metrics['tts_route'], 'google_after_local')
        self.assertEqual(metrics['tts_fallback'], 'LOCAL_TTS_CONNECTION_FAILED')

    async def test_english_stays_on_google(self):
        speech = Speech()
        calls, usage, sound, metrics, messages = await self.talk(speech, speculative=False, language='en-US')
        self.assertEqual(speech.lines, [])
        self.assertNotIn('local', [c[1] for c in calls], messages)

    async def test_draft_speaks_with_kanon_or_falls_back(self):
        for fail, states in ((None, [('local','accepted')]), (1, [('local','failed'),('cloud','accepted')])):
            with self.subTest(fail=fail), tempfile.TemporaryDirectory() as path:
                store = MemoryStore(Path(path)/'talk.db')
                cfg = ProviderSettings(api_enabled=True, stt_api_enabled=True, memory_enabled=False,
                                       voice_speculative=True, monthly_reply_llm_usd=1)
                edge, sound, messages = PreviewEdge(), [], []
                edge.local_voice = KanonStream(None, Speech(fail_at=fail))
                async def send(message): messages.append(message)
                async def pcm(_token, data): sound.append(data)
                session = FastVoiceSession(cfg, store, path, edge, send, pcm)
                try:
                    with ordered_reaction(edge):
                        uid = 'b'*32
                        await session.start_audio(uid, 'ja-JP')
                        for index in range(55):
                            await session.audio_chunk(uid, tone(100) if index < 52 else bytes(3200))
                            await asyncio.sleep(0)
                        await session.end_audio(uid)
                        await asyncio.wait_for(edge.drafted.wait(), 4)
                        await asyncio.sleep(.03)
                        self.assertFalse(sound)
                        edge.confirm.set()
                        await asyncio.wait_for(session.task, 6)
                    with store.connect() as db:
                        calls = db.execute('''SELECT a.mode,p.state FROM provider_calls p JOIN api_usage a
                            ON a.id=p.id WHERE p.provider='tts' ORDER BY p.rowid''').fetchall()
                        usage = db.execute('SELECT characters,status FROM speech_usage').fetchall()
                finally:
                    await session.close()
                done = [m for m in messages if m['kind'] == 'complete']
                self.assertTrue(done and done[0]['metrics']['voice_lead']['adopted'], messages)
                self.assertEqual([tuple(c) for c in calls], states)
                self.assertEqual(len(usage), bool(fail))
                self.assertEqual(done[0]['metrics']['tts_route'], 'google_after_local' if fail else 'kanon')
                self.assertTrue(sound)

    def test_engine_choice_is_validated(self):
        with self.assertRaises(SettingsError):
            ProviderSettings(voice_ja_tts='other').validate()


if __name__ == '__main__':
    unittest.main()
