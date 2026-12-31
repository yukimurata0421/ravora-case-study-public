"""Synthetic transport and device observations. No live resources."""
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import unittest
from unittest.mock import Mock, patch

from ravora.safety import assess_stream
from ravora import voice_stream_guard as guard


def sample(count=81, ack=1200, **fields):
    now = datetime.now(timezone.utc).isoformat()
    transport = dict(observed_at=now, state='ACK_ADVANCING', fifo_recovering=False,
                     ffmpeg_generation='generation', ffmpeg_pid=101, connection_generation=4,
                     ack_bytes_observed_total=ack, fifo_queue_overflows_total=count,
                     fifo_recovery_failures_total=3, fifo_recovery_reports_total=3)
    transport.update(fields)
    runtime = dict(observed_at=now, stream_established=True, runtime_container_ready=True,
                   ffmpeg_running=True, pod_uid='abc-def', ffmpeg_generation='generation',
                   runtime_snapshot_status='VALID', managed_child_cardinality='1')
    return dict(transport=transport, runtime=runtime)


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.out = self.enterContext(redirect_stdout(io.StringIO()))
        self.err = self.enterContext(redirect_stderr(io.StringIO()))
        self.split = self.enterContext(patch.object(guard, 'separate_gpus', return_value=True))
        self.base = sample()

    def test_wiki_warmup_and_conversation_do_not_repeat_or_erase_warning(self):
        watch = guard.VoiceStreamGuard(self.base, interactive=True)
        watch.check(sample(82, 1300), preparing=True)
        watch.check(sample(82, 1300))
        watch.check(sample(82, 1400))
        watch.check(sample(84, 1500))
        self.assertEqual(self.split.call_count, 2)
        self.assertEqual(watch.warning_count, 2)
        self.assertEqual(watch.overflow_delta, 3)
        self.assertEqual(self.out.getvalue().count('Warning'), 2)
        self.assertIn('81 → 82', self.out.getvalue())
        self.assertEqual(assess_stream(sample(84, 1500), self.base), [guard.FIFO_ISSUE])
        with self.assertRaisesRegex(RuntimeError, 'STREAM_STATE_CHANGED'):
            watch.check(sample(83, 1700))
        self.assertEqual(watch.stop_reasons, ['FIFO_COUNTER_RESET'])

    def test_strict_checks_never_consult_gpu(self):
        watch = guard.VoiceStreamGuard(self.base, interactive=False)
        with self.assertRaisesRegex(RuntimeError, 'STREAM_NOT_READY'):
            watch.check(sample(82, 1300), preparing=True)
        self.split.assert_not_called()

    def test_single_ack_gap_verified_after_repeat_read_in_each_phase(self):
        for phase in ('initial', 'preparing', 'talk'):
            pending = sample(82, 1200, state='TCP_ESTABLISHED')
            ok = sample(83, 1550)
            with self.subTest(phase=phase), patch.object(guard.time, 'sleep'), \
                    patch.object(guard, 'read_stream', side_effect=[pending, ok]) as read:
                if phase == 'initial':
                    watch = guard.VoiceStreamGuard(pending, interactive=True)
                else:
                    watch = guard.VoiceStreamGuard(self.base, interactive=True)
                    watch.check(pending, preparing=phase == 'preparing')
                watch.check(ok)
                self.assertEqual(read.call_count, 2)
                self.assertEqual(watch.ack_confirmations, 1)
                self.assertEqual(watch.warning_count, 1)
                self.assertEqual(watch.overflow_delta, 1 if phase == 'initial' else 2)
                self.assertIs(watch.previous, ok)
        self.assertEqual(self.split.call_count, 3)

    def test_ack_gap_without_overflow_also_requires_real_progress_and_gpu_split(self):
        for split in (True, False):
            self.split.return_value = split
            watch = guard.VoiceStreamGuard(self.base, interactive=True)
            pending = sample(state='TCP_ESTABLISHED')
            with patch.object(guard.time, 'sleep'), patch.object(guard, 'read_stream', return_value=sample(ack=1400)):
                if split:
                    watch.check(pending)
                    self.assertEqual((watch.ack_confirmations, watch.warning_count), (1, 0))
                else:
                    with self.assertRaises(RuntimeError):
                        watch.check(pending)
                    self.assertIn('GPU_SEPARATION_UNCONFIRMED', watch.stop_reasons)

    def test_ack_gap_never_waits_twice_or_masks_a_second_fault(self):
        pending = sample(83, 1300, state='TCP_ESTABLISHED')
        replaced = sample(83, 1600)
        replaced['runtime']['pod_uid'] = 'different'
        for other in (sample(83, 1300, state='TCP_ESTABLISHED'), sample(83, 1300, state='TCP_ACK_STALLED'),
                      sample(83, 1300), sample(83, 1250), sample(82, 1500), sample(83, 1500, fifo_recovering=True),
                      sample(83, 1500, connection_generation=5), sample(83, 1500, ffmpeg_pid=103),
                      sample(83, 1500, fifo_recovery_reports_total=4), sample(83, 1500, fifo_recovery_failures_total=4),
                      sample(83, 1500, observed_at=pending['transport']['observed_at']), replaced,
                      {'runtime': {}, 'transport': {}}):
            watch = guard.VoiceStreamGuard(self.base, interactive=True)
            with self.subTest(other=other), patch.object(guard.time, 'sleep'), \
                    patch.object(guard, 'read_stream', side_effect=[other]) as read, self.assertRaises(RuntimeError):
                watch.check(pending)
            read.assert_called_once()
            self.assertIs(watch.previous, self.base)
            self.assertEqual((watch.ack_confirmations, watch.warning_count), (0, 0))
        self.split.assert_not_called()

    def test_pending_ack_duplicate_data_has_a_fixed_deadline(self):
        pending = sample(state='TCP_ESTABLISHED')
        watch = guard.VoiceStreamGuard(self.base, interactive=True)
        with patch.object(guard.time, 'sleep'), patch.object(guard.time, 'monotonic', side_effect=[0, .2, 1.7]), \
                patch.object(guard, 'read_stream', return_value=pending) as read, self.assertRaises(RuntimeError):
            watch.check(pending)
        self.assertEqual(read.call_count, 2)
        self.assertIn('ACK_CONFIRMATION_TIMEOUT', watch.stop_reasons)
        self.split.assert_not_called()

    def test_recheck_cannot_skip_samples_or_extend_an_old_observation(self):
        now = datetime.now(timezone.utc)
        pending = sample(state='TCP_ESTABLISHED', observed_at=now.isoformat())
        later = sample(ack=1500, observed_at=(now + timedelta(seconds=1.8)).isoformat())
        watch = guard.VoiceStreamGuard(self.base, interactive=True)
        with patch.object(guard.time, 'sleep'), patch.object(guard, 'read_stream', return_value=later) as read:
            with self.assertRaises(RuntimeError):
                watch.check(pending)
            self.assertEqual(watch.stop_reasons, ['ACK_OBSERVATION_TIME_INVALID'])
            read.assert_called_once()
            old = sample(state='TCP_ESTABLISHED', observed_at=(now - timedelta(seconds=2)).isoformat())
            with self.assertRaisesRegex(RuntimeError, 'STREAM_NOT_READY'):
                guard.VoiceStreamGuard(old, interactive=True)
            read.assert_called_once()

    def test_no_wait_for_strict_mode_reconnect_missing_or_recovering(self):
        with patch.object(guard, 'read_stream') as read:
            for interactive, fields in ((False, {}), (True, {'connection_generation':5}),
                                        (True, {'fifo_recovering':True}), (True, {'fifo_recovering':None}),
                                        (True, {'fifo_queue_overflows_total':None}),
                                        (True, {'fifo_queue_overflows_total':80})):
                watch = guard.VoiceStreamGuard(self.base, interactive=interactive)
                with self.assertRaises(RuntimeError):
                    watch.check(sample(state='TCP_ESTABLISHED', **fields))
            read.assert_not_called()

    def test_shared_or_unknown_gpu_stops(self):
        self.split.return_value = False
        watch = guard.VoiceStreamGuard(self.base, interactive=True)
        with self.assertRaisesRegex(RuntimeError, 'STREAM_STATE_CHANGED'):
            watch.check(sample(82, 1300))
        self.assertIn('GPU_SEPARATION_UNCONFIRMED', self.err.getvalue())

    def test_nonadvancing_reset_or_unknown_counters_never_warn(self):
        for frame in (sample(82,1200), sample(82,0), sample(82,None), sample(82,True),
                      sample(80,1500), sample(None,1500), sample(False,1500), sample(-1,1500)):
            watch = guard.VoiceStreamGuard(self.base, interactive=True)
            with self.subTest(frame=frame), self.assertRaisesRegex(RuntimeError, 'STREAM_STATE_CHANGED'):
                watch.check(frame)
        self.split.assert_not_called()

    def test_another_fault_even_with_an_overflow_stops(self):
        for section, key, value in [
            ('transport','observed_at','2020-01-01T00:00:00+00:00'),
            ('transport','state','TCP_ACK_STALLED'), ('transport','state','SOCKET_UNAVAILABLE'),
            ('transport','fifo_recovering',True), ('transport','fifo_recovery_reports_total',4),
            ('transport','fifo_recovery_failures_total',4), ('transport','connection_generation',5),
            ('transport','ffmpeg_pid',102), ('transport','ffmpeg_generation','replacement'),
            ('runtime','pod_uid','different'), ('runtime','stream_established',False),
            ('runtime','runtime_container_ready',False), ('runtime','managed_child_cardinality','2'),
            ('runtime','ffmpeg_running',False), ('runtime','runtime_snapshot_status','UNKNOWN'),
        ]:
            changed = sample(82, 1300)
            changed[section][key] = value
            watch = guard.VoiceStreamGuard(self.base, interactive=True)
            with self.subTest(key=key), self.assertRaisesRegex(RuntimeError, 'STREAM_STATE_CHANGED'):
                watch.check(changed)
        self.split.assert_not_called()

    def test_first_observation_and_missing_file_fail_closed(self):
        for error in (ValueError, FileNotFoundError, PermissionError):
            with self.subTest(error=error):
                with self.assertRaisesRegex(RuntimeError, 'STREAM_NOT_READY'):
                    guard.VoiceStreamGuard(guard.read_stream(Mock(side_effect=error)), interactive=True)
                watch = guard.VoiceStreamGuard(self.base, interactive=True)
                with self.assertRaisesRegex(RuntimeError, 'STREAM_STATE_CHANGED'):
                    watch.check(guard.read_stream(Mock(side_effect=error)))

    def test_reconnect_after_warning_does_not_inherit_permission(self):
        watch = guard.VoiceStreamGuard(self.base, interactive=True)
        watch.check(sample(82, 1500))
        with self.assertRaisesRegex(RuntimeError, 'STREAM_STATE_CHANGED'):
            watch.check(sample(82, 1600, connection_generation=5))
        self.assertEqual(watch.warning_count, 1)
        self.assertIn('CONNECTION_GENERATION_CHANGED', watch.stop_reasons)



class DeviceProof(unittest.TestCase):
    def test_offline_demo(self):
        from ravora.case_study import voice_guard_replay
        report = voice_guard_replay()
        self.assertEqual(report['confirmed_gaps'], 1)
        self.assertEqual(report['queue_warnings'], 1)
        self.assertEqual(report['stopped_on'], ['CONNECTION_GENERATION_CHANGED'])
        self.assertFalse(report['broadcast_access'])

    def test_only_one_encoder_and_an_identified_different_voice_device(self):
        for encoders, voice in ((set(), 'voice'), ({'video','other'}, 'voice'),
                                ({'video'}, ' video'), ({''}, 'voice'), ({'video'}, None)):
            self.assertFalse(guard.separate_gpus(sample(), lambda _: (encoders, voice)))
        self.assertFalse(guard.separate_gpus(sample(), None))
        self.assertTrue(guard.separate_gpus(sample(), lambda _: ({'video'}, 'voice')))

    def test_injected_observer_is_bound_to_the_session(self):
        pending = sample(82, 1200, state='TCP_ESTABLISHED')
        next_frame = sample(82, 1600)
        read = Mock(return_value=next_frame)
        devices = Mock(return_value=({'encoder'}, 'speech'))
        watch = guard.VoiceStreamGuard(sample(), interactive=True, reader=read, devices=devices)
        watch.check(pending)
        read.assert_called_once()
        devices.assert_called_once_with(next_frame)
        self.assertEqual(watch.ack_confirmations, 1)
        self.assertEqual(watch.overflow_delta, 1)
