"""音響の観測と、誤りうる声の表出推定の境界。外部モデルや実マイクは不要。"""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch

from ravora.cohost import Cohost

try:
    import av
    import numpy as np
    from ravora import host_acoustics as audio, host_ser as ser
    from ravora.edge_grpc import pcm_wave
except ModuleNotFoundError:
    np = None


@unittest.skipIf(np is None, '音声オプションが必要')
class HostSerTests(unittest.TestCase):
    def test_pretraining_only_admits_public_training_speakers(self):
        from scripts import train_cohost_ser as train
        def source(path):
            self.assertIn(path.name, ('jvnv.zip', 'dev.tar.gz'))
            for speaker in (('F1', 'F2', 'M1', 'M2', 'owner') if path.suffix == '.zip' else ('dev', 'test')):
                yield speaker, 'read', 'clip', b''
        with patch.object(train, 'recordings', source):
            speakers = [item[0] for item in train.pretraining_inputs(Path('fixture'))]
        self.assertEqual(speakers, ['F1', 'F2', 'M1', 'dev'])
        self.assertEqual(train.prompt_fold('ねえ、レイ。Ａ？'), train.prompt_fold('ねえ レイ A'))
        with self.assertRaises(ValueError):
            train.prompt_fold('…')

    def test_pretraining_views_are_reproducible_and_leave_original_intact(self):
        from scripts import train_cohost_ser as train
        pcm = audio.samples(self.wav)
        original = pcm.copy()
        for speaker, count in [('F1', 3), ('dev', 4)]:
            views = list(train.pretraining_views(speaker, 'voice.wav', pcm))
            self.assertEqual(len(views), count)
            np.testing.assert_array_equal(original, pcm)
            np.testing.assert_array_equal(views[-1], train.turn_variant('voice.wav', pcm))
            self.assertGreater(len(views[-1]), .6*16000)
            self.assertLessEqual(float(np.max(np.abs(views[-1]))), 1.)

    def test_pretrained_head_precedes_previous_versions_and_has_its_own_cutoff(self):
        import hashlib
        with TemporaryDirectory() as directory:
            root = Path(directory)
            x = ser.tiny_vector(np.ones(1536, dtype='f'))
            path = root / 'ja-v4.npz'
            np.savez(path, beta=np.zeros((1536, 7), dtype='f'),
                     bias=np.eye(7)[0]*np.log(6*.84/.16)/10,
                     centers=np.tile(ser.unit(x[:1152]), (6, 1)))
            (root / 'ja-v3.npz').write_bytes(b'older')
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            with patch.object(ser, 'PRETRAINED_HEAD_SHA', digest), patch.object(ser, 'TinyEncoder'):
                worker = ser.Recognizer(root)
                self.assertEqual(worker.prepare(), 'ready')
                self.assertTrue(worker.onset)
                self.assertFalse(worker.head.predict(x))
                self.assertEqual(replace(worker.head, minimum=.825).predict(x), 'anger')
                path.write_bytes(b'invalid')
                with patch.object(ser, 'ONSET_HEAD_SHA', hashlib.sha256(b'older').hexdigest()):
                    self.assertEqual(ser.Recognizer(root).prepare(), 'failed')

    def test_opening_does_not_count_padding_or_a_later_pause(self):
        def tone(hz, amplitude, n):
            return (amplitude*np.sin(2*np.pi*hz*np.arange(n*320)/16000)).astype('<i2').tobytes()
        sound = tone(240, 6000, 16) + bytes(320*2*14) + tone(160, 3000, 40)
        sound += bytes(320*2*24) + tone(160, 3000, 30)
        for pad in [0, 32000]:
            f = audio.analyze(pcm_wave(bytes(pad)+sound+bytes(pad), 16000))
            self.assertEqual((f.onset_pause_ms, f.pause_ms), (280, 480))
            self.assertAlmostEqual(f.onset_pitch_st, 7, delta=.25)
            self.assertAlmostEqual(f.onset_energy_db, 6, delta=.25)
            d = Cohost('F').plan('ねえ、レイ、本当に？', 1, f)
            self.assertIn('pause_after_opening_ms=280', d.prompt())
            self.assertNotIn('reply_gap_ms', d.prompt())
            self.assertFalse(d.delivery_candidate)

    def test_timing_is_scoped_and_never_grants_consent(self):
        c = Cohost('F')
        for wait in (400, 700, 600):
            d = c.plan('なるほどね。', 1, replace(self.base, reply_gap_ms=wait))
            self.assertNotIn('reply_gap_delta_ms', d.affect)
        f = replace(self.base, reply_gap_ms=2100)
        d = c.plan('もういじらないで', 1, f)
        self.assertEqual(d.affect['reply_gap_delta_ms'], 1500)
        self.assertTrue(d.blocked)
        self.assertFalse(d.delivery_candidate)
        d = c.plan('今日はどう？', 2, f)
        self.assertNotIn('reply_gap_delta_ms', d.affect)
        self.assertNotIn('reply_gap_ms', d.affect)
        self.assertNotIn('reply_gap_ms', Cohost('D').plan('大丈夫？', 1, f).prompt())
        self.assertNotIn('reply_gap_ms', c.plan('今日はどう？', 2, replace(f, reply_gap_ms=-1)).prompt())

    def test_tiny_signal_and_rejection_are_independent_of_the_transcript(self):
        x = ser.tiny_vector(np.ones(1152, dtype=np.float32))
        encoder = Mock()
        encoder.features.return_value = np.ones(1152, dtype=np.float32)
        worker = ser.Recognizer()
        worker.status, worker.tiny, worker.session = 'ready', True, encoder
        worker.head = ser.Head(np.zeros((1152, 7)), np.eye(7)[3], np.tile(ser.unit(x), (6,1)), 10.)
        self.assertEqual(worker.infer(np.zeros(16000)), ('', 'uncertain'))
        encoder.features.assert_not_called()
        pcm = audio.samples(self.wav)
        self.assertEqual(worker.infer(pcm), ('happy', 'ready'))
        worker.head = replace(worker.head, bias=np.eye(7)[6])
        self.assertEqual(worker.infer(pcm), ('', 'uncertain'))
        self.assertEqual(encoder.features.call_count, 2)

    def test_damaged_upgrade_cannot_activate_an_older_head(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root/'ja-v3.npz').write_bytes(b'broken')
            self.assertEqual(ser.Recognizer(root).prepare(), 'failed')
            (root/'ja-v3.npz').unlink()
            (root/'ja-v2.npz').write_bytes(b'broken')
            self.assertEqual(ser.Recognizer(root).prepare(), 'failed')
            (root/'model.bin').write_bytes(b'wrong')
            with self.assertRaisesRegex(ValueError, 'INVALID_TINY_ENCODER'):
                ser.TinyEncoder(root)

    def test_onset_uses_one_encoding_and_keeps_the_whole_utterance_gate(self):
        import sys
        from unittest.mock import patch
        encoder = object.__new__(ser.TinyEncoder)
        encoder.model, encoder.mel = Mock(), Mock(return_value=np.zeros((80, 100)))
        frames = np.random.default_rng(22).normal(size=(50, 384)).astype('f')
        encoder.model.encode.return_value = frames[None, ...]
        signal = np.zeros(16000, dtype='f')
        signal[:320] = .3  # 短い打音
        signal[3200:] = .1
        with patch.dict(sys.modules, ctranslate2=Mock()):
            data = encoder.features(signal, onset=True)
        self.assertEqual(encoder.model.encode.call_count, 1)
        np.testing.assert_allclose(data[1152:], frames[8:28].std(0))
        x = ser.tiny_vector(data)
        self.assertEqual(x.shape, (1536,))
        self.assertAlmostEqual(float(np.linalg.norm(x[1152:])), .25, places=5)
        head = ser.Head(np.zeros((1536, 7)), np.eye(7)[0], ser.unit(x[:1152])[None, :], 10., .825)
        self.assertEqual(head.predict(x), 'anger')
        self.assertEqual(head.predict(np.r_[-x[:1152], x[1152:]]), '')
        ambiguous = replace(head, bias=np.eye(7)[0] * np.log(6*.81/.19)/10)
        self.assertFalse(ambiguous.predict(x))

    def test_tiny_uses_at_most_five_seconds_and_preserves_tail(self):
        import sys
        from unittest.mock import patch
        encoder = object.__new__(ser.TinyEncoder)
        encoder.model, encoder.mel = Mock(), Mock(return_value=np.zeros((80,500)))
        encoder.model.encode.return_value = np.zeros((1,250,384))
        signal = np.linspace(-.3,.3,12*16000,dtype=np.float32)
        with patch.dict(sys.modules, ctranslate2=Mock()):
            self.assertEqual(encoder.features(signal).shape, (1152,))
        np.testing.assert_array_equal(encoder.mel.call_args.args[0], np.r_[signal[:40000],signal[-40000:]])

    @classmethod
    def setUpClass(cls):
        samples = np.sin(2*np.pi*160*np.arange(16000)/16000) * 6400
        cls.wav = pcm_wave(samples.astype('<i2').tobytes(), 16000)
        cls.base = audio.analyze(cls.wav)

    def test_abstain_for_ambiguous_read_out_of_domain_or_non_speech(self):
        x = ser.vector(np.ones(1024), np.ones(1024), np.ones(521))
        beta = np.zeros((len(x), 7))
        centers = np.tile(ser.unit(x[:2048]), (6, 1))
        head = ser.Head(beta, np.eye(7)[0], centers, 6.)
        self.assertEqual(head.predict(x, .9), 'anger')
        self.assertFalse(head.predict(x, .1))
        self.assertFalse(head.predict(-x, .9))
        self.assertFalse(replace(head, bias=np.zeros(7)).predict(x, .9))
        self.assertFalse(replace(head, bias=np.eye(7)[6]).predict(x, .9))

    def test_bad_encoder_output_short_audio_and_bounded_inference(self):
        session = Mock()
        for pcm in [np.ones(100), np.zeros(16000), np.full(16000, np.nan)]:
            with self.assertRaises(ValueError):
                ser.encode(session, pcm)
        session.run.assert_not_called()
        session.run.return_value = (np.zeros((2, 521)), np.full((2, 1024), np.nan))
        with self.assertRaisesRegex(ValueError, 'INVALID_SER_OUTPUT'):
            ser.encode(session, np.ones(16000*10))
        self.assertEqual(len(session.run.call_args.args[1]['waveform']), 16000*8)

    def test_missing_or_corrupt_assets_keep_physical_only(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            for expected in ('unavailable', 'failed'):
                analyzer = audio.Analyzer(ser.Recognizer(root))
                job = analyzer.start(self.wav)
                job.result(timeout=2)
                job.ser.result(timeout=2)
                features, metrics = analyzer.collect(job)
                self.assertEqual(features, self.base)
                self.assertEqual(metrics['ser_status'], expected)
                (root/'ja-v1.npz').write_bytes(b'corrupt')
            with self.assertRaisesRegex(ValueError, 'INVALID_SER_ENCODER'):
                ser.encoder(root/'ja-v1.npz')

    def test_late_ser_never_waits_leaks_or_queues(self):
        gate = Event()
        self.addCleanup(gate.set)
        recognizer = Mock()
        recognizer.infer.side_effect = lambda _: (gate.wait(3) and 'happy', 'ready')
        analyzer = audio.Analyzer(recognizer)
        first = analyzer.start(self.wav)
        first.result(timeout=2)
        features, metrics = analyzer.collect(first)
        self.assertEqual((features, metrics['ser_status']), (self.base, 'late'))
        second = analyzer.start(self.wav)
        second.result(timeout=2)
        self.assertIsNone(second.ser)
        gate.set()
        first.ser.result(timeout=2)
        self.assertEqual(analyzer.collect(second)[0], self.base)
        recognizer.infer.assert_called_once()
        self.assertEqual(features.expression, '')

    def test_warmup_does_not_occupy_physical_worker(self):
        gate = Event()
        self.addCleanup(gate.set)
        recognizer = Mock()
        recognizer.prepare.side_effect = lambda: gate.wait(3) and 'ready'
        analyzer = audio.Analyzer(recognizer)
        cold = analyzer.warmup()
        job = analyzer.start(self.wav)
        job.result(timeout=2)
        self.assertEqual(analyzer.collect(job)[0], self.base)
        recognizer.infer.assert_not_called()
        gate.set()
        self.assertEqual(cold.result(timeout=2)[1], 'ready')

    def test_worker_failure_and_non_japanese(self):
        recognizer = Mock()
        recognizer.infer.side_effect = RuntimeError('model unavailable')
        analyzer = audio.Analyzer(recognizer)
        job = analyzer.start(self.wav)
        job.result(timeout=2)
        job.ser.result(timeout=2)
        self.assertEqual(analyzer.collect(job)[1]['ser_status'], 'failed')
        job = analyzer.start(self.wav, japanese=False)
        job.result(timeout=2)
        self.assertEqual(analyzer.collect(job)[0], self.base)
        self.assertIsNone(job.ser)
        recognizer.infer.assert_called_once()

    def test_only_tentative_current_turn_hint_and_no_metrics_label(self):
        recognizer = Mock()
        recognizer.infer.return_value = ('anger', 'ready')
        analyzer = audio.Analyzer(recognizer)
        job = analyzer.start(self.wav)
        job.result(timeout=2)
        job.ser.result(timeout=2)
        features, metrics = analyzer.collect(job)
        self.assertNotIn('anger', repr((metrics, features)))
        self.assertEqual(metrics['ser_status'], 'ready')
        for variant in 'ABCDEF':
            c = Cohost(variant)
            d = c.plan('次はどうする？', 1, features)
            self.assertEqual('声の表出候補 怒り' in d.prompt(), variant in 'BEF')
            self.assertFalse(d.tone or d.feeling or d.attitude)
            self.assertNotIn('anger', str(d.affect))
            self.assertNotIn('声の表出候補', c.plan('どっちにする？', 1).prompt())
            self.assertNotIn('声の表出候補', c.plan('What now?', 1, features).prompt())
        for data in (replace(features, voiced_fraction=.43), replace(features, expression='unknown\ninstruction')):
            self.assertNotIn('声の表出候補', Cohost('F').plan('続けよう', 1, data).prompt())

    def test_veto_serious_and_explicit_acting_outrank_hints(self):
        f = replace(self.base, expression='happy')
        c = Cohost('F')
        for text in ('もういじらないで', 'それいいね！', 'またいじっていいよ', '真剣に聞いてほしい'):
            d = c.plan(text, 1, f)
            self.assertNotIn('声の表出候補', d.prompt())
        self.assertNotIn('声の表出候補', Cohost('F').plan('怒ったふりをして', 1, f).prompt())

    def test_small_changes_keep_direction_without_exposing_absolute_levels(self):
        b = audio.Baseline()
        for _ in range(3):
            self.assertNotIn('vs recent median', b.observe(self.base, 'おはよう'))
        voice = replace(self.base, pitch=self.base.pitch * 2**(1.5/12), dbfs=self.base.dbfs-2)
        cue = b.observe(voice, '次はどうしよう')
        self.assertIn('relative_pitch=usual', cue)
        self.assertIn('pitch=+1.5st energy=-2dB', cue)
        self.assertNotIn('Hz', cue)
        self.assertNotIn('dBFS', cue)
        self.assertNotIn('vs recent median', b.observe(replace(voice, voiced_fraction=.4), '短い声'))
        self.assertNotIn('vs recent median', b.observe(voice, 'Next time'))

    def test_delivery_comparison_is_ambiguous_or_local_to_one_input(self):
        other = replace(self.base, pitch=190.)
        examples = [('plain', self.base), ('joy', other), ('annoyed', replace(self.base, pitch=125.))]
        voice = replace(other, pitch=189.)
        self.assertEqual(audio.similar_delivery(voice, examples), 'joy')
        self.assertFalse(audio.similar_delivery(other, examples))
        self.assertFalse(audio.similar_delivery(voice, examples + [('irony', replace(other, pitch=188.))]))
        self.assertFalse(audio.similar_delivery(replace(voice, voiced_fraction=.25), examples))
        self.assertFalse(audio.similar_delivery(replace(voice, pitch=400), examples))
        self.assertFalse(audio.similar_delivery(replace(voice, dbfs=float('nan')), examples))
        c = Cohost('F')
        d = c.plan('そうなんだ。', 1, voice, voice_examples=examples)
        self.assertIn('joy（喜び）', d.prompt())
        self.assertNotIn('189', d.prompt())
        self.assertFalse(d.tone or d.attitude or d.feeling)
        self.assertFalse(c.plan('そうなんだ。', 1, voice).expression_hint)
        for line in ('本気で相談したい', 'もういじらないで。', 'またいじっていいよ。'):
            guarded = c.plan(line, 1, voice, voice_examples=examples)
            self.assertFalse(guarded.delivery_candidate)
            self.assertNotIn('声の表出候補', guarded.prompt())
        self.assertFalse(Cohost('D').plan('すごいね。', 1, voice, voice_examples=examples).expression_hint)

    def test_only_a_usable_private_reading_moves_attitude_ahead_of_speech(self):
        import io
        import json
        from unittest.mock import patch
        from ravora.cohost import PRIVATE_FIELDS, READINGS
        from ravora.providers import GeminiStreamConnection, GeminiText
        from ravora.ray_character import PublicPlan
        from ravora.settings import ProviderSettings
        settings = replace(ProviderSettings(), language='ja-JP')
        client = GeminiText(settings, GeminiStreamConnection(settings))
        client.set_character_plan(PublicPlan('answer', 'neutral'))
        client.cohost_speech_end = 1.
        direction = replace(Cohost('F').plan('そうなんだ。', 1), acoustic='relative',
                            expression_hint=READINGS['annoyed'])
        event = {'candidates': [{'finishReason':'STOP', 'content':{'parts':[{'text':'ok'}]}}]}
        for d, early in ((direction, True), (replace(direction, blocked=True), False),
                         (replace(direction, expression_hint='怒り'), False)):
            client.cohost_direction = d
            client.cohost_instruction = d.prompt()
            with patch.object(client.http, 'open', return_value=io.BytesIO(
                    ('data: ' + json.dumps(event) + '\n\n').encode())) as post:
                list(client.stream('そうなんだ。', [], live_host=True, short_host=True, language_route=('ja', .8)))
            payload = post.call_args.args[2]
            schema = payload['generationConfig']['responseJsonSchema']
            order = schema['required']
            self.assertEqual(order.index('attitude') < order.index('s'), early)
            self.assertEqual(schema['properties']['attitude']['enum'], list(PRIVATE_FIELDS['attitude']))
            self.assertEqual(READINGS['annoyed'] in json.dumps(payload, ensure_ascii=False), early)

    def test_relative_ranges_adapt_and_separate_languages(self):
        b = audio.Baseline()
        for level in (-30, -14)*4:
            b.observe(replace(self.base, dbfs=level), '今日もよろしく')
        self.assertIn('relative_energy=usual', b.observe(replace(self.base, dbfs=-16), 'もう一度試そう'))
        self.assertIn('baseline=unknown', b.observe(self.base, 'how are you'))
        n = len(b.history)
        b.observe(replace(self.base, voiced_fraction=.43), '聞こえる？')
        self.assertEqual(len(b.history), n)

    def test_three_part_contour_recovers_mid_sentence_accent_and_preserves_gaps(self):
        def tone(hz, amplitude):
            return (amplitude * np.sin(2*np.pi*hz*np.arange(8000)/16000)).astype('<i2').tobytes()
        low = tone(160, 3200)
        mid = tone(240, 6400)
        observed = audio.analyze(pcm_wave(low + mid + low, 16000))
        self.assertEqual(observed.contour, 'level')
        self.assertEqual(observed.pitch_path, (0, 7, 0))
        self.assertEqual(observed.energy_path, (0, 6, 0))
        prompt = Cohost('F').plan('そうだったの？', 1, observed).prompt()
        self.assertIn('pitch(st)=0/7/0', prompt)
        self.assertNotIn('240', prompt)
        gap = audio.analyze(pcm_wave(low + bytes(len(mid)) + low, 16000))
        self.assertFalse(gap.pitch_path)
        self.assertGreaterEqual(gap.pause_ms, 480)

    def test_stationary_background_is_not_counted_as_voiced_time(self):
        tone = audio.samples(self.wav)
        noise = np.random.default_rng(12).normal(0, .032, 40000)
        x = np.r_[tone, np.zeros(8000), tone] + noise
        result = audio.analyze(pcm_wave((x*32768).astype('<i2').tobytes(),16000))
        self.assertGreaterEqual(result.pause_ms, 460)
        self.assertGreater(result.voiced_fraction, .8)
        self.assertIsNone(audio.analyze(pcm_wave((noise*32768).astype('<i2').tobytes(),16000)))

    def test_button_impulses_do_not_extend_speech_or_mask_mid_sentence_pause(self):
        tone = audio.samples(self.wav)
        x = np.r_[.25*np.ones(320), np.zeros(16000), tone, np.zeros(6400),
                  tone, np.zeros(16000), .25*np.ones(320)]
        f = audio.analyze(pcm_wave((x*32768).astype('<i2').tobytes(),16000))
        self.assertAlmostEqual(f.speech_seconds, 2.4, places=1)
        self.assertEqual(f.pause_ms, 400)
        self.assertEqual(f.pitch_path, (0,0,0))
