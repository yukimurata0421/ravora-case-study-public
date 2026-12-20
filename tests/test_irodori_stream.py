"""実音声・GPU不要。仮音声の失効、部分送信、話者固定を確認する。"""
import asyncio
from contextlib import aclosing
import threading
import unittest
from unittest.mock import patch

from ravora.irodori_voice import CAPTIONS, studio_pitch, synthesis_options
from ravora.irodori_worker import StudioWorker
from ravora.local_voice import IrodoriStream, PACKET


async def line(text='ここから始めよう。'):
    yield text


class StudioVoiceTests(unittest.TestCase):
    def test_studio_never_falls_back_to_a_different_speaker(self):
        for ref in (None, ' ', False):
            with self.assertRaises(ValueError):
                synthesis_options('だよね。', preset='studio', reference_latent=ref)
        for role in CAPTIONS:
            with self.subTest(role=role):
                cfg = synthesis_options('だよね。', role, preset='studio', reference_latent='pinned.pt')
                self.assertNotIn('voice_caption', cfg)
                self.assertEqual((cfg['ref_latent'], cfg['num_steps']), ('pinned.pt', 2))
                self.assertEqual(studio_pitch(role), 0. if role in ('warm','serious','worried','weary') else 1.05)
        with self.assertRaises(KeyError):
            studio_pitch('undefined')

    def test_worker_is_explicit(self):
        with self.assertRaises(TypeError):
            IrodoriStream(object())


class StudioStreamTests(unittest.IsolatedAsyncioTestCase):
    async def test_even_an_immediate_render_queues_audio_before_the_end_marker(self):
        async def immediate(fn):
            return fn()
        worker = StudioWorker(lambda text, acting, send: send(b'12'))
        with patch('ravora.irodori_worker.asyncio.to_thread', immediate):
            self.assertEqual([p async for p in worker.stream_styled('short', 'warm')], [b'12'])
        await worker.drain()

    async def test_order_and_per_request_style(self):
        calls = []
        def render(text, style, publish):
            calls.append((text, style))
            buf = bytearray(b'12' * (PACKET//2+1))
            publish(buf)
            buf[:] = b'00'
            publish(b'34')
        worker = StudioWorker(render)
        shared = IrodoriStream(worker)
        for voice in (shared.with_acting(lambda: 'warm'), shared):
            parts = [p async for p in voice.stream(line(), None)]
            self.assertEqual(parts, [b'12'*(PACKET//2), b'12', b'34'])
        self.assertEqual(calls, [('ここから始めよう。', 'warm'), ('ここから始めよう。', 'normal')])
        await worker.drain()

    async def test_cancel_discards_the_rest_and_skips_waiting_items(self):
        release = threading.Event()
        calls = []
        def render(text, _acting, publish):
            calls.append(text)
            if text == 'old':
                publish(b'01')
                if not release.wait(3):
                    raise RuntimeError('timeout')
                publish(b'02')
            else:
                publish(b'03')
        worker = StudioWorker(render)
        try:
            async with aclosing(worker.stream_styled('old', 'warm')) as old:
                self.assertEqual(await asyncio.wait_for(anext(old), 1), b'01')
            waiting = worker.stream_styled('retired', 'normal')
            job = asyncio.create_task(anext(waiting))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            job.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await job
            self.assertEqual(calls, ['old'])
        finally:
            release.set()
        self.assertEqual([p async for p in worker.stream_styled('new', 'normal')], [b'03'])
        await worker.drain()
        self.assertEqual(calls, ['old', 'new'])

    async def test_never_repeat_a_part_after_sending_its_first_packet(self):
        fallback_calls = []
        def render(text, _acting, publish):
            publish(b'12')
            raise ValueError('broken')
        async def fallback(texts, exc):
            fallback_calls.extend([s async for s in texts])
            yield b'00'
        worker = StudioWorker(render)
        stream = IrodoriStream(worker).stream(line(), fallback)
        self.assertEqual(await anext(stream), b'12')
        with self.assertRaisesRegex(ValueError, 'broken'):
            await anext(stream)
        await worker.drain()
        self.assertFalse(fallback_calls)

    async def test_bad_first_packet_and_empty_render_fail_before_fallback(self):
        calls = []
        async def fallback(texts, exc):
            calls.append(([s async for s in texts], str(exc)))
            yield b'00'
        for packet in (b'', b'1', b'0' * (30 * 48000 + 2), None):
            worker = StudioWorker(lambda text, acting, send: send(packet) if packet is not None else None)
            self.assertEqual([p async for p in IrodoriStream(worker).stream(line(), fallback)], [b'00'])
            await worker.drain()
            self.assertEqual(calls[-1], (['ここから始めよう。'], 'EMPTY_IRODORI_RESPONSE'
                                         if packet is None else 'INVALID_IRODORI_PACKET'))
