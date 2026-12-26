from contextlib import nullcontext
from io import StringIO
import json
from pathlib import Path
import socket
import stat
import struct
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import Mock, patch

from ravora import transport_history as history
from ravora.twitch_ack import AckProgress
from test_live_transport import PublishFIFO, Sink, packet


class TcpTests(unittest.TestCase):
    def test_observation_reuses_watchdog_read_and_does_not_bridge_gaps(self):
        sock = Mock()
        info = bytearray(192)
        struct.pack_into('=I', info, 24, 7)
        struct.pack_into('=I', info, 68, 68000)
        struct.pack_into('=I', info, 100, 12)
        struct.pack_into('=Q', info, 120, 2**33)
        struct.pack_into('=I', info, 144, 8192)
        sock.getsockopt.return_value = info
        ack = AckProgress(sock)
        self.assertEqual(ack.sample(1), 'sampled')
        self.assertIsNone(ack.sample(1.2))
        self.assertIsNone(ack.tcp['acked_bps'])
        struct.pack_into('=Q', info, 120, 2**33 + 3000)
        self.assertEqual(ack.sample(2.5), 'progress')
        self.assertEqual(sock.getsockopt.call_count, 2)
        self.assertEqual(ack.tcp, dict(bytes_acked=2**33+3000, acked_bps=16000, rtt_us=68000,
                                       total_retrans=12, notsent_bytes=8192, unacked=7))
        ack.sample(6)
        self.assertIsNone(ack.tcp['acked_bps'])
        sock.getsockopt.side_effect = [info[:128], OSError('private'), info]
        self.assertEqual(ack.sample(7), 'sampled')
        self.assertIsNone(ack.tcp)
        self.assertEqual(ack.sample(8), 'unknown')
        self.assertIsNone(ack.tcp)
        ack.sample(9)
        self.assertIsNone(ack.tcp['acked_bps'])

    def test_mux_rate_uses_elapsed_time_not_event_spacing(self):
        def point(t, size, attempt=1, event='sample'):
            return dict(event=event, timestamp=0, monotonic=t, muxed_bytes=size, attempt=attempt)
        output = StringIO()
        prev = history._write_batch(output, [point(1, 100)], 'run', None)
        history._write_batch(output, [point(2, 100, event='overflow'), point(2.5, 400),
                                      point(3, 600, 2), point(4, 600, 2)], 'run', prev)
        rows = list(map(json.loads, output.getvalue().splitlines()))
        self.assertEqual([r['mux_bps'] for r in rows], [None, None, 1600, None, 0])
        self.assertTrue(rows[0]['at_jst'].endswith('+09:00'))


@unittest.skipUnless(PublishFIFO, 'youtube-live extra required')
class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / 'transport.jsonl'
        self.sink = Sink()
        peer = Mock()
        peer.connected.return_value = nullcontext(None)
        self.fifo = PublishFIFO(lambda: nullcontext(self.sink), capacity=2, peer=peer)
        self.addCleanup(self.fifo.close)
        deadline = time.monotonic() + 2
        while self.fifo.status()['state'] != 'waiting_keyframe':
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.001)

    def overflow(self, count):
        with self.fifo.condition:
            for i in range(2*count + 1):
                self.fifo.put(packet(33*i, key=True))

    @unittest.skipUnless(sys.platform == 'linux', 'Linux TCP_INFO required')
    def test_overflow_includes_latest_loopback_ack_sample(self):
        def wait_for(state):
            deadline = time.monotonic() + 3
            while self.fifo.status()['tcp_ack_state'] != state:
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.005)

        with socket.socket() as server:
            server.bind(('127.0.0.1', 0))
            server.listen()
            with (socket.create_connection(server.getsockname()) as sender,
                  server.accept()[0] as receiver,
                  history.transport_history(self.fifo, self.root, 'run'),
                  self.fifo._observe_ack(AckProgress(sender))):
                wait_for('sampled')
                sender.sendall(b'a' * 512)
                self.assertTrue(receiver.recv(512))
                wait_for('progress')
                self.overflow(1)
                self.fifo.close()
        rows = list(map(json.loads, self.path.read_text().splitlines()))
        event, = [row for row in rows if row['event'] == 'overflow']
        self.assertEqual(event['tcp_ack_state'], 'progress')
        tcp = event['tcp']
        self.assertGreaterEqual(tcp['bytes_acked'], 512)
        self.assertGreater(tcp['acked_bps'], 0)
        for metric in ('rtt_us', 'total_retrans', 'notsent_bytes', 'unacked', 'age_ms'):
            self.assertGreaterEqual(tcp[metric], 0)

    def test_slow_disk_does_not_block_sender_or_merge_overflows(self):
        entered, release = threading.Event(), threading.Event()
        original = history._write_batch
        def slow(*args):
            entered.set()
            release.wait(3)
            return original(*args)

        with (patch.object(history, '_write_batch', slow),
              history.transport_history(self.fifo, self.root, 'run')):
            try:
                self.assertTrue(entered.wait(1))
                self.overflow(2)
                self.assertTrue(self.sink.wrote.wait(1))
                self.fifo.close()
            finally:
                release.set()
        rows = list(map(json.loads, self.path.read_text().splitlines()))
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        events = [r for r in rows if r['event'] == 'overflow']
        self.assertEqual([r['queue_overflows'] for r in events], [1, 2])
        self.assertEqual([r['queue_packets'] for r in events], [2, 2])
        self.assertEqual([r['packets_dropped'] for r in events], [0, 2])
        self.assertEqual(rows[-1]['packets_dropped'], 4)
        self.assertEqual(rows[-1]['event'], 'final')
        self.assertEqual(rows[-1]['state'], 'closed')
        self.assertEqual(rows[-1]['overflow_records_lost'], 0)
        self.assertTrue(all(a['monotonic'] <= b['monotonic'] for a,b in zip(rows, rows[1:])))

    def test_event_backlog_is_bounded_and_loss_is_visible(self):
        self.overflow(130)
        rows = self.fifo.history_batch()
        self.assertEqual(len(rows), 129)
        self.assertEqual(rows[-1]['overflow_records_lost'], 2)
        self.assertEqual(rows[-1]['queue_overflows'], 130)
        self.assertEqual(len(self.fifo.history_batch()), 1)

    def test_history_failure_cannot_replace_file_or_break_publishing(self):
        self.path.write_text('existing')
        with self.assertLogs(level='WARNING') as log:
            with history.transport_history(self.fifo, self.root, 'run'):
                self.fifo.put(packet(0, key=True))
                self.assertTrue(self.sink.wrote.wait(1))
        self.assertEqual(self.path.read_text(), 'existing')
        self.assertIn('TWITCH_TRANSPORT_HISTORY_UNAVAILABLE', log.output[0])
        self.assertNotIn(str(self.root), log.output[0])
        self.assertEqual(self.fifo.status()['io_errors'], 0)

    def test_write_failure_leaves_sender_running_and_omits_exception_details(self):
        with (patch.object(history, '_write_batch', side_effect=OSError('private')),
              self.assertLogs(level='WARNING') as log,
              history.transport_history(self.fifo, self.root, 'run')):
            self.fifo.put(packet(0, key=True))
            self.assertTrue(self.sink.wrote.wait(1))
        self.assertEqual(len(log.output), 1)
        self.assertIn('TWITCH_TRANSPORT_HISTORY_UNAVAILABLE', log.output[0])
        self.assertNotIn('private', log.output[0])
        self.fifo.close()
        self.assertEqual(self.fifo.status()['packets_muxed'], 1)
        self.assertEqual(self.fifo.status()['io_errors'], 0)
