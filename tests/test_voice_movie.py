"""Check local clip ownership, timing and cancellation with synthetic data."""
import asyncio
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from ravora import voice_movie as movie
from ravora.voice_movie_render import timeline
from ravora.voice_trace import Journal
from ravora.fast_voice_server import FastVoiceServer


def console():
    server = FastVoiceServer.__new__(FastVoiceServer)
    server.secret = 'fixture'
    server.mode = 'mock'
    server.default_input = 'dell'
    server.dell_device = 'Test,0'
    server.connection = True
    server.movie_busy = False
    server.evaluation = SimpleNamespace(config=SimpleNamespace(enabled=True, provenance='microphone_route'),
                                        closed=False, rows={}, errors=[], limit=None)
    server.session = SimpleNamespace(observer=Journal(), movie=None, closed=False,
                                     evaluation=server.evaluation, fence=SimpleNamespace(session='fixture'))
    return server


def packet(ms, signals, sound=True):
    meta = json.dumps({'duration': ms, 'signals': signals}).encode()
    return len(meta).to_bytes(4, 'little') + meta + bytes([int(sound)]) * (ms*96)


class ClipTests(unittest.TestCase):
    def test_pre_roll_stop_and_outside_turn(self):
        journal = Journal()
        old = journal.start(2)
        old.mark('mic')
        clip = movie.Clip(str(uuid4()), journal)
        new = journal.start(2)
        t = clip.start
        clip.mic(old, b'z'*32, t-4)
        old.mark('voice', at=t+50)
        clip.mic(new, b'q'*32 + b'a'*32, t+1)
        clip.mic(new, b'b'*32, t+2)
        clip.mic(new, b'c'*32, t+3)
        clip.mic(new, b'd'*32, t+movie.LIMIT_MS+1)
        new.mark('voice', at=t+1)
        samples, events = clip.snapshot(journal, 2, [[old.number,1], [new.number,2]])
        self.assertEqual(samples, b'a'*32+b'b'*32)
        self.assertEqual([row[2] for row in events if row[2] in ('signal','voice')], ['voice','signal'])
        self.assertTrue(all(row[1] == new.number for row in events))
        self.assertEqual(clip.samples, 64)

    def test_measure_played_branch_and_wire_only(self):
        rows, gaps, _ = timeline([
            (150,1,'mic',0,0,0), (700,1,'model_send',1,0,0), (780,1,'model_first',1,0,0),
            (820,1,'drop',1,0,0), (960,1,'voice',0,0,0), (1050,1,'model_send',2,0,0),
            (1100,1,'model_wire',2,0,0), (1380,1,'model_first',2,0,0), (1510,1,'tts_part',2,0,0),
            (1540,1,'final',0,0,0), (1580,1,'adopt',2,1,0), (1760,1,'tts_raw',2,0,0),
            (1770,1,'tts_pcm',2,0,0), (1780,1,'transmit',2,0,0), (1890,1,'signal',0,0,0),
            (1950,1,'signal',0,0,0), (2150,2,'mic',0,0,0)])
        self.assertEqual(rows[-2], (1890,1,930,580,280,250))
        self.assertEqual(rows[-1][2:], (None,)*4)
        self.assertEqual(gaps, [(960,1890)])

    def test_missing_stamps_are_not_zeroes(self):
        rows, gaps, _ = timeline([(0,1,'mic',0,0,0), (1,1,'signal',0,0,0)])
        self.assertFalse(gaps)
        self.assertEqual(rows[-1][2:], (None,)*4)


class MovieRequests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.server = console()
        self.session = self.server.session
        self.headers = {'origin': 'http://127.0.0.1',
                        'authorization': 'Bearer fixture', 'x-ray-session': 'fixture',
                        'x-ray-clip': str(uuid4()), 'content-type': 'application/octet-stream'}
        self.server.origin = self.headers['origin']
        self.enterContext(patch.object(movie, 'available', return_value=True))
        self.addCleanup(lambda: movie.clear(self.session, self.session.movie))

    async def send(self, action, data=b'', **changes):
        headers = {**self.headers, 'content-length':str(len(data)), **changes}
        stream = asyncio.StreamReader()
        stream.feed_data(data)
        stream.feed_eof()
        async with asyncio.timeout(2) as deadline:
            return await movie.request(self.server, action, headers, stream, deadline)

    async def start(self):
        self.assertEqual((await self.send('start'))[0], 200)
        clip = self.session.movie
        clip.start -= 3050
        flow = self.session.observer.start(2)
        clip.mic(flow, b'x'*640, clip.start+100)
        return clip

    async def test_recording_requires_active_local_host_evaluation(self):
        self.assertTrue(self.server.recording_options()['voice_movie'])
        for name, value in [('mode', 'cloud'), ('connection', None), ('dell_device', None),
                            ('default_input', 'windows'), ('evaluation', None)]:
            with self.subTest(name=name), patch.object(self.server, name, value):
                self.assertFalse(self.server.recording_options()['voice_movie'])
                self.assertEqual((await self.send('start'))[0], 409)
        with patch.object(movie, 'available', return_value=False):
            self.assertFalse(self.server.recording_options()['voice_movie'])
            self.assertEqual((await self.send('start'))[0], 409)
        self.assertIsNone(self.session.movie)

    async def test_requires_owner_recording_and_source(self):
        for headers, status in (({'authorization':''},401), ({'origin':'null'},403),
                                ({'x-ray-session':'old'},409), ({'x-ray-clip':'bad'},400)):
            self.assertEqual((await self.send('start', **headers))[0],status)
        self.server.default_input='windows'
        self.assertEqual((await self.send('start'))[0],409)
        self.server.default_input='dell'
        self.server.evaluation.config.enabled=False
        self.assertEqual((await self.send('start'))[0],409)
        self.assertIsNone(self.session.movie)

    async def test_only_one_clip_and_same_session(self):
        clip = await self.start()
        first = clip.timer
        self.assertEqual((await self.send('start'))[0],409)
        self.assertEqual((await self.send('ping'))[0],200)
        self.assertTrue(first.cancelled())
        self.assertEqual((await self.send('cancel', **{'x-ray-clip':str(uuid4())}))[0],409)
        self.assertIs(self.session.movie, clip)
        self.assertEqual((await self.send('cancel'))[0],200)
        self.assertIsNone(self.session.movie)
        self.assertTrue(clip.timer.cancelled())
        self.assertEqual((await self.send('finish',packet(3000,[])))[0],409)

    async def test_stop_does_not_render_partial_or_invalid_recordings(self):
        for data, status in [(packet(200,[]),400), (packet(3000,[],False),422),
                             (packet(3000,[[1,3100]]),400), (packet(3000,[])[:-2],400)]:
            await self.start()
            self.assertEqual((await self.send('finish',data))[0],status)
            self.assertFalse(self.server.movie_busy)
            self.assertIsNone(self.session.movie)
        await self.send('start')
        self.session.movie.start -= 3050
        self.assertEqual((await self.send('finish',packet(3000,[])))[0],422)

    async def test_expiry_and_duplicate_finish(self):
        await self.start()
        with patch('ravora.voice_movie_render.encode',return_value=b'movie'):
            results=await asyncio.gather(*(self.send('finish',packet(3000,[])) for _ in range(2)))
        self.assertEqual(sorted(r[0] for r in results),[200,409])
        self.assertIn((200,b'movie','video/mp4'),results)
        await self.start()
        self.session.movie.start -= movie.LIMIT_MS+5000
        await self.send('ping')
        await asyncio.sleep(.01)
        self.assertIsNone(self.session.movie)

    async def test_does_not_release_after_connection_change(self):
        await self.start()
        def disconnect(*args):
            self.session.closed=True
            return b'orphan'
        with patch('ravora.voice_movie_render.encode',side_effect=disconnect):
            self.assertEqual((await self.send('finish',packet(3000,[])))[0],409)
        self.assertFalse(self.server.movie_busy)
        self.assertIsNone(self.session.movie)
