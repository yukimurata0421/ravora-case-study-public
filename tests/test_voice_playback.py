"""Exercise both sides of the final transcript with an in-memory voice worker."""
import asyncio
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import wave

from ravora.conversation import MemoryStore
from ravora.fast_voice import FastVoiceSession
from ravora.irodori_worker import StudioWorker
from ravora.local_voice import IrodoriStream
from ravora.settings import ProviderSettings
from test_host_pipeline import PreviewEdge, ordered_reaction, sound


class ActingEdge(PreviewEdge):
    async def generate(self, text, **options):
        async for chunk in super().generate(text, **options):
            yield chunk.replace('{"public_output":', '{"acting":"warm","public_output":')

    generate.ray_public_output = True


class PlaybackTests(unittest.IsolatedAsyncioTestCase):
    async def check_reply(self, *, draft, fallback, late=False):
        edge, messages, audio = ActingEdge(), [], []

        async def send(message):
            messages.append(message)

        async def pcm(token, data):
            audio.append(data)

        def render(text, acting, publish, *, rate):
            if rate != 48000:
                raise AssertionError(rate)
            if fallback:
                raise OSError('worker unavailable')
            publish(b'12' * 2500)

        cfg = ProviderSettings(api_enabled=True, stt_api_enabled=True, memory_enabled=False,
                               voice_ja_tts='irodori', voice_speculative=draft, monthly_reply_llm_usd=1)
        with tempfile.TemporaryDirectory() as root, patch('ravora.irodori_protocol.render', render), \
                ordered_reaction(edge, late=late) as reacted:
            worker = StudioWorker.for_console()
            edge.local_voice = IrodoriStream(worker)
            session = FastVoiceSession(cfg, MemoryStore(Path(root)/'talk.db'), root, edge, send, pcm)
            try:
                rates = session.public()['sample_rates']
                self.assertEqual((rates['ja-JP'], rates['en-US']), (48000, 24000))
                uid = 'b' * 32
                await session.start_audio(uid, 'ja-JP')
                block = sound(100)
                for i in range(55):
                    await session.audio_chunk(uid, block if i < 52 else bytes(3200))
                    await asyncio.sleep(0)
                await session.end_audio(uid)
                if draft:
                    await asyncio.wait_for(edge.drafted.wait(), 4)
                    await asyncio.wait_for(reacted.wait(), 4)
                self.assertFalse(audio)
                edge.confirm.set()
                await asyncio.wait_for(session.task, 6)
                self.assertEqual(session.phase, 'generated', messages[-2:])
                self.assertEqual([m['sample_rate'] for m in messages if m['kind'] == 'turn'], [48000])
                metrics, = [m['metrics'] for m in messages if m['kind'] == 'complete']
                if draft:
                    self.assertEqual(metrics['voice_lead']['draft_result'], 'matched')
                    self.assertEqual(metrics['voice_lead']['adopted'], not late)
                self.assertEqual(metrics['tts_route'], 'google_after_local' if fallback else 'irodori')
                expected = b'\x01\x00' * 4800 if fallback else b'12' * 2500
                self.assertEqual(b''.join(audio), expected)
                frames = len(expected) // 2
                with wave.open(str(next(Path(root).glob('*-0.wav')))) as wav:
                    self.assertEqual((wav.getframerate(), wav.getnframes()), (48000, frames))
                    self.assertEqual(wav.readframes(frames), expected)
                self.assertFalse(session.played(session.token, frames-1))
                self.assertTrue(session.played(session.token, frames))
                self.assertFalse(session.played(session.token, frames))
            finally:
                await session.close()
                await worker.drain()

    async def test_48khz_after_final_transcript(self):
        for fallback in (False, True):
            with self.subTest(fallback=fallback):
                await self.check_reply(draft=False, fallback=fallback)

    async def test_48khz_after_matching_draft(self):
        for fallback in (False, True):
            with self.subTest(fallback=fallback):
                await self.check_reply(draft=True, fallback=fallback)

    async def test_late_expression_changes_the_prompt_and_discards_the_draft(self):
        await self.check_reply(draft=True, fallback=False, late=True)
