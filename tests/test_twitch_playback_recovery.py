from contextlib import contextmanager
import json
import time
import unittest
from unittest.mock import MagicMock, Mock, call, patch

try:
    import av
    import requests
except ModuleNotFoundError as exc:
    raise unittest.SkipTest("studio extra required") from exc

from ravora.live_transport import PublishFIFO
from ravora.twitch_audience import TwitchAudience
from ravora.twitch_playback_recovery import PlaybackRecovery, public_playlist
from test_live_transport import Sink, packet


def evidence(generation, connected):
    return dict(state='writing', connections_with_media=generation, connection_media_started_at=connected,
                last_mux_age_seconds=.1, last_tcp_ack_age_seconds=.2)


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.fifo = Mock()
        self.clock = self.enterContext(patch('ravora.twitch_playback_recovery.monotonic', return_value=0))
        self.allowed = Mock(return_value=True)
        self.watch = PlaybackRecovery(self.fifo, '42', self.allowed)
        self.player = self.enterContext(patch('ravora.twitch_playback_recovery.public_playlist', return_value='offline'))

    def known_live(self):
        self.watch.observe(10, 'live', 'old', True, evidence(1, 1))

    def offline(self, now, generation=2, *, monotonic_now=None, **updates):
        self.clock.return_value = now if monotonic_now is None else monotonic_now
        with patch('ravora.twitch_playback_recovery.time.time',return_value=now):
            return self.watch.observe(now, 'offline', None, False, {**evidence(generation, 100), **updates})

    def test_two_offline_reads_and_missing_playlist(self):
        self.known_live()
        self.assertEqual(self.offline(109), 15)
        self.assertEqual(self.offline(124), 15)
        self.player.assert_not_called()
        self.offline(139)
        self.fifo.reopen_offline.assert_called_once_with(2)

    def test_startup_unknown_conflict_and_other_generation_do_not_trigger(self):
        self.offline(130); self.offline(145)
        self.known_live()
        self.offline(130, 1); self.offline(148, 1)
        self.offline(165); self.watch.observe(170, 'unavailable', None, False, evidence(2, 100))
        self.offline(188); self.offline(202, 3)
        self.watch.observe(210, 'live', 'foreign', False, evidence(3, 100))
        self.offline(230, 3); self.offline(250, 3)
        self.player.assert_not_called()

    def test_playable_or_unknown_and_stop_during_probe_protect_sender(self):
        self.known_live()
        self.offline(130)
        for i, result in enumerate(('available','unknown')):
            self.player.return_value = result
            self.offline(145 + 15*i)
        self.player.return_value = 'offline'
        self.allowed.side_effect = [True,False]
        self.offline(175)
        self.fifo.reopen_offline.assert_not_called()

    def test_late_helix_old_id_does_not_mask_missing_new_generation(self):
        self.known_live()
        self.watch.observe(108, 'live', 'old', True, evidence(2,100))
        self.offline(138); self.offline(153)
        self.fifo.reopen_offline.assert_called_once_with(2)

    def test_delayed_negative_does_not_reopen(self):
        self.known_live()
        self.offline(130)
        with patch('ravora.twitch_playback_recovery.time.time',return_value=160):
            self.watch.observe(145, 'offline', None, False, evidence(2, 100))
        self.fifo.reopen_offline.assert_not_called()

    def test_persistent_offline_exponential_intervals_and_repeated_cap(self):
        self.known_live()
        self.offline(130)
        self.offline(145)
        last = 145
        for generation, interval in enumerate((60, 120, 240, 300, 300, 300), start=3):
            marker = {'public_reconnect_generation': generation - 1,
                      'connection_media_started_at': last + 1}
            for now in range(last + 15, last + interval, 15):
                self.offline(now, generation, **marker)
            self.assertEqual(self.offline(last + interval - 2, generation, **marker), 2)
            self.assertEqual(self.fifo.reopen_offline.call_count, generation - 2)
            self.assertEqual(self.player.call_count, generation - 2)
            last += interval
            self.offline(last, generation, **marker)
            self.assertEqual(self.fifo.reopen_offline.call_args, call(generation))
        self.assertEqual(self.fifo.reopen_offline.call_count, 7)
        self.assertEqual(self.player.call_count, 7)

    def test_retries_require_fresh_observations_and_only_success_consumes_backoff(self):
        self.known_live()
        self.offline(130)
        self.offline(145)
        self.offline(160, 3)
        self.offline(175, 3, last_tcp_ack_age_seconds=7)
        self.offline(190, 3)
        self.offline(205, 3, public_reconnect_generation=3)
        self.offline(220, 3)
        self.player.return_value = 'unknown'
        self.offline(235, 3)
        self.player.return_value = 'offline'
        self.fifo.reopen_offline.return_value = False
        self.offline(250, 3)
        self.assertEqual(self.watch.retry_at, 205)
        self.assertEqual(self.watch.retry_delay, 60)
        self.fifo.reopen_offline.return_value = True
        self.offline(265, 3)
        self.assertEqual(self.watch.retry_at, 385)

    def test_uncertain_live_retains_interval_verified_live_resets_it(self):
        self.known_live()
        self.offline(130)
        self.offline(145)
        self.player.return_value = 'unknown'
        self.watch.observe(151, 'live', 'old', True, evidence(3, 147))
        self.watch.observe(155, 'live', 'next', True, evidence(3, 147))
        self.player.return_value = 'offline'
        self.offline(170, 3)
        self.offline(190, 3)
        self.fifo.reopen_offline.assert_called_once_with(2)
        self.offline(205, 3)
        self.assertEqual(self.watch.retry_delay, 120)
        self.player.return_value = 'available'
        self.assertIsNone(self.watch.observe(220, 'live', 'next', True, evidence(4, 207)))
        self.assertEqual(self.watch.retry_delay, 0)
        self.player.return_value = 'offline'
        self.offline(260, 4)
        self.offline(275, 4)
        self.assertEqual(self.fifo.reopen_offline.call_count, 2)
        self.offline(300, 5)
        self.offline(315, 5)
        self.assertEqual(self.watch.retry_delay, 60)
        self.assertEqual(self.watch.retry_at, 375)

    def test_wall_clock_jump_cannot_skip_retry_delay(self):
        self.known_live()
        self.offline(130)
        self.offline(145)
        self.offline(1000, 3, monotonic_now=154)
        self.offline(1020, 3, monotonic_now=174)
        self.fifo.reopen_offline.assert_called_once_with(2)
        self.offline(1051, 3, monotonic_now=205)
        self.assertEqual(self.fifo.reopen_offline.call_args_list, [call(2), call(3)])

    def test_audience_worker_waits_for_retry_deadline_and_normally_polls_every_minute(self):
        record = Mock(side_effect=[None, 15, 2.75, True])
        audience = TwitchAudience(None, record, config='fixture')
        audience.poll = Mock(return_value=('offline', None, None, None))
        audience.stop = Mock()
        audience.stop.is_set.side_effect = [False] * 8 + [True]
        audience._run()
        self.assertEqual(audience.stop.wait.call_args_list, [call(60), call(15), call(2.75), call(60)])

    def test_playlist_needs_matching_unexpired_grant_and_specific_404(self):
        http = MagicMock()
        self.enterContext(patch('ravora.twitch_playback_recovery.requests.Session', return_value=http))
        http.__enter__.return_value = http
        self.enterContext(patch.dict('os.environ', {'RAVORA_TWITCH_CHANNEL':'fixture_channel', 'RAVORA_TWITCH_PLAYER_CLIENT_ID':'fixture'}))
        grant = {'channel':'fixture_channel','channel_id':42,'expires':time.time()+120}
        token = {'value':json.dumps(grant),'signature':'test'}
        http.post.return_value.status_code = 200
        http.post.return_value.json.return_value = {'data':{'streamPlaybackAccessToken':token}}
        playlist = http.get.return_value.__enter__.return_value
        cases = ((200,[b'#EX',b'TM3U\n'],'available'),(200,[b'<html>test'],'unknown'),
                 (404,[b'[{"error":"Can not find channel"}]'],'offline'),
                 (404,[b'{"error":"Can not find channel"}'],'unknown'),
                 (404,[b'[{"type":"error","error":"twirp error not_found: transcode does not exist"}]'],'offline'),
                 (404,[b'gateway not found'],'unknown'),(404,[b'[{"type":"error","error":"geo"}]'],'unknown'),
                 (403,[],'unknown'),(503,[],'unknown'))
        for status, chunks, expected in cases:
            playlist.status_code = status
            playlist.iter_content.return_value = chunks
            self.assertEqual(public_playlist('42'),expected)
        self.assertEqual(public_playlist('wrong'),'unknown')
        http.get.side_effect = requests.Timeout()
        self.assertEqual(public_playlist('42'),'unknown')

    def test_single_writer_reopens_only_once_on_same_generation_and_starts_on_keyframe(self):
        sinks = []
        @contextmanager
        def opening():
            sink = Sink()
            sinks.append(sink)
            if len(sinks)==1:
                sink.mux = Mock(side_effect=[None, BrokenPipeError()])
            yield sink
        peer = Mock()
        @contextmanager
        def connected(_):
            probe = Mock()
            probe.sample.return_value = 'progress'
            yield probe
        peer.connected = connected
        fifo = PublishFIFO(opening, peer=peer, retry_wait=.01, recovery_seconds=5)
        self.addCleanup(fifo.close)
        def wait_for(predicate):
            until = time.monotonic()+2
            while not predicate() and time.monotonic()<until:
                time.sleep(.005)
            self.assertTrue(predicate())
        for n in (1,2):
            wait_for(lambda: len(sinks)==n and fifo.status()['state']=='waiting_keyframe')
            fifo.put(packet(1000*n,key=True))
            wait_for(lambda: fifo.status()['connections_with_media']==n)
            if n==1:
                self.assertFalse(fifo.reopen_offline(1))
                fifo.put(packet(1033))
        self.assertFalse(fifo.reopen_offline(3))
        self.assertTrue(fifo.reopen_offline(2))
        self.assertFalse(fifo.reopen_offline(2))
        wait_for(lambda: len(sinks)==3 and fifo.status()['state']=='waiting_keyframe')
        fifo.put(packet(2900))
        fifo.put(packet(3000,key=True))
        wait_for(lambda: fifo.status()['connections_with_media']==3)
        self.assertFalse(fifo.reopen_offline(2))
        self.assertTrue(fifo.reopen_offline(3))
        self.assertFalse(fifo.reopen_offline(3))
        wait_for(lambda: len(sinks)==4 and fifo.status()['state']=='waiting_keyframe')
        fifo.put(packet(3900))
        fifo.put(packet(4000,key=True))
        wait_for(lambda: fifo.status()['connections_with_media']==4)
        self.assertEqual(sinks[-1].packets, [('video',0,True)])
        self.assertEqual(fifo.status()['io_errors'],1)
