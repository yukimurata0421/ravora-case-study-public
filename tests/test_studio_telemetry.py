"""Check that the studio never combines timings from unrelated inputs."""
import json
from http.client import HTTPConnection
import time
import unittest
from unittest.mock import patch

import test_studio_text as studio_fixture
from ravora.comments import Comment, CommentInbox
from ravora.studio_observations import StudioObservations
from ravora.studio_telemetry import snapshot


@unittest.skipUnless(studio_fixture.HAS_MEDIA, "youtube-live extra required")
class StudioTelemetryTests(unittest.TestCase):
    def setUp(self):
        self.case = studio_fixture.StudioTextTests('test_auth_validation_and_draining')
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.program = self.case.program
        self.program.observe('twitch', 'telemetry-test')
        self.inbox = self.program.pipeline.inbox


    def test_client_clock_is_bound_to_first_accepted_input(self):
        sent_ms = time.time()*1000-125
        h = {'X-Ray-Client-Clock': f'{sent_ms},3.5'}
        self.assertEqual(self.case.request('時計を測る', headers=h)[0], 202)
        self.case.request('時計を測る', headers={'X-Ray-Client-Clock': f'{sent_ms-300},1'})
        data = snapshot(self.program)
        t = data['turn']
        self.assertEqual(t['input_id'], self.case.key)
        self.assertAlmostEqual(t['client_ms'], t['received']*1000-sent_ms, places=2)
        self.assertEqual(t['client_error_ms'], 3.5)
        self.assertIsNone(t['client_total_ms'])
        self.assertLessEqual(*data['clock_ms'])
        with self.inbox.store.connect() as db:
            db.execute('UPDATE studio_inputs SET first_written=received+1.75 WHERE receipt=?',(t['key'],))
        after = snapshot(self.program)['turn']
        self.assertAlmostEqual(after['client_total_ms'], 1750 + t['client_ms'],places=2)
        self.assertTrue(after['within_target'])

    def test_dell_receipt_precedes_queue_wait(self):
        put = self.inbox.put
        entered = []
        def held(*args, **kwargs):
            entered.append(time.time())
            time.sleep(.12)
            return put(*args, **kwargs)
        with patch.object(self.inbox, 'put', side_effect=held):
            self.assertEqual(self.case.request('受付時刻を確認')[0], 202)
        received = snapshot(self.program)['turn']['received']
        self.assertLessEqual(received, entered[0])
        self.assertGreaterEqual(time.time() - received, .12)

    def test_future_or_invalid_client_sample_does_not_hide_dell_timing(self):
        self.assertEqual(self.case.request('測定なし', headers={'X-Ray-Client-Clock':'nan,inf'})[0],202)
        self.assertIsNone(snapshot(self.program)['turn']['client_ms'])

    def test_empty_session_and_authenticated_endpoint(self):
        self.assertIsNone(snapshot(self.program)['turn'])
        for auth, expected in [('', 401), ('Bearer fixture', 200)]:
            c = HTTPConnection('127.0.0.1', self.case.server.server_port, timeout=3)
            try:
                c.request('GET', '/v1/host/telemetry', headers={'Authorization': auth})
                response = c.getresponse()
                self.assertEqual(response.status, expected)
                if expected == 200:
                    self.assertGreater(json.load(response)['meta']['started'], 0)
            finally:
                c.close()

    def test_newest_viewer_or_host_is_session_scoped_and_content_free(self):
        self.assertEqual(self.case.request('host fixture')[0], 202)
        for platform in ('twitch', 'youtube'):
            viewer = Comment(platform, self.inbox.session, 'sample', 'speaker', 'Private Name',
                             'Private message text', time.time())
            self.inbox.put(viewer)
            result = snapshot(self.program)
            self.assertEqual((result['turn']['key'], result['turn']['source']), (viewer.receipt, platform))
            for private in (viewer.display_name, viewer.text, viewer.author_id):
                self.assertNotIn(private, json.dumps(result['turn']))
        other = CommentInbox(self.inbox.store)
        obs = StudioObservations(other, 'twitch', False, 'twitch', sample_rate=48000, fps=30)
        self.addCleanup(obs.close, 0, 'ended')
        other.put(Comment('twitch', other.session, 'another', 'speaker', 'Guest', 'Later session', time.time()))
        self.assertEqual(snapshot(self.program)['turn']['key'], viewer.receipt)

    def test_measured_pcm_matches_ledger_and_does_not_carry_to_next_input(self):
        self.assertEqual(self.case.request('測定用テキスト')[0], 202)
        self.assertIsNone(snapshot(self.program)['turn']['play_ms'])
        end = time.monotonic()+6
        while time.monotonic()<end and not self.program.completed:
            stage, _ = self.program.next_frame()
            self.program.encoded(stage)
            time.sleep(.006)
        while time.monotonic()<end and snapshot(self.program)['turn']['play_ms'] is None:
            time.sleep(.01)
        t = snapshot(self.program)['turn']
        self.assertEqual((t['source'], t['status']), ('live-host','played'))
        self.assertIsNone(t['llm_ms'])  # The offline reply made no model request.
        self.assertGreater(t['play_ms'], 0)
        self.assertGreaterEqual(t['audio_ms'], 0)
        with self.inbox.store.connect() as db:
            received, written = db.execute('SELECT received,first_written FROM studio_inputs WHERE receipt=?',(t['key'],)).fetchone()
            self.assertAlmostEqual(t['play_ms'], 1000*(written-received), places=2)
            db.execute('UPDATE studio_inputs SET first_written=received+1.8 WHERE receipt=?', (t['key'],))
        self.assertIs(snapshot(self.program)['turn']['within_target'], True)
        with self.inbox.store.connect() as db:
            db.execute('UPDATE studio_inputs SET first_written=received+1.80002 WHERE receipt=?',(t['key'],))
        self.assertFalse(snapshot(self.program)['turn']['within_target'])
        self.inbox.put(Comment('ray-initiative',self.inbox.session,'self','self','Ray','雑談',time.time()))
        self.assertEqual(snapshot(self.program)['turn']['key'],t['key'])
        self.assertEqual(self.case.request('次のテキスト',key='e'*32)[0],202)
        next_turn = snapshot(self.program)['turn']
        self.assertNotEqual(next_turn['key'],t['key'])
        self.assertIsNone(next_turn['play_ms'])
        self.assertIsNone(next_turn['audio_ms'])
        self.assertIsNone(next_turn['llm_ms'])
