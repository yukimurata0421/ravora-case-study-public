"""02 調整版。実モデル・認証・GPUを使わず本番入口と異常時を確認する。"""
import io
import os
import json
from pathlib import Path
import tempfile
import unittest
import importlib.util
from unittest.mock import Mock, patch
import wave

from ravora import irodori_protocol as wire
from ravora.irodori_voice import CAPTIONS
from ravora.settings import ProviderSettings


class ProtocolTests(unittest.TestCase):
    def test_payload_is_limited_to_current_sentence(self):
        for args in (('', 'normal', 48000, 1.), ('字'*81, 'normal', 24000, 1.),
                     ('本文', 'unknown', 48000, 1.), ('本文', 'warm', 16000, 1.),
                     ('本文', 'warm', 48000, True)):
            with self.assertRaises(ValueError):
                wire.validate(*args)
        line = '短い文です。'*32
        self.assertEqual(''.join(wire.phrases(line)), line)
        self.assertTrue(all(len(p) <= wire.MAX_INPUT for p in wire.phrases(line)))

    def send(self, packet, signature=wire.GREETING, uid=123):
        import struct
        sock = Mock()
        sock.getsockopt.return_value = struct.pack('3i', os.getpid(), uid, 9)
        sock.makefile.return_value = io.BytesIO(signature+packet)
        out = []
        with (patch('socket.socket') as ctor, patch('os.getuid', return_value=123),
              patch.object(wire, '_cuda_peer')):
            ctor.return_value.__enter__.return_value = sock
            try:
                wire.render('確認。', 'warm', out.append)
            finally:
                self.transport = sock
                self.buffer = out

    def test_different_user_or_profile_never_receives_text(self):
        for change in ({'uid': 99}, {'signature': b'wrong voice\n'}):
            with self.assertRaises(OSError):
                self.send(b'', **change)
            self.transport.sendall.assert_not_called()

    def test_partial_audio_cannot_become_a_completed_response(self):
        pcm = wire.SIZE.pack(2) + b'\x01\x02'
        for packet in (b'', pcm, wire.SIZE.pack(0), pcm+wire.SIZE.pack(1)+b'x', wire.SIZE.pack(48000*31)):
            with self.assertRaises(OSError):
                self.send(packet)
        self.send(pcm+wire.SIZE.pack(0))
        self.assertEqual(self.buffer, [b'\x01\x02'])
        self.assertEqual(json.loads(self.transport.sendall.call_args.args[0]), ['確認。','warm',24000,1.0])


class SlotTests(unittest.TestCase):
    def setUp(self):
        from ravora.irodori_speech import IrodoriSpeech
        self.voice = IrodoriSpeech(ProviderSettings(twitch_ja_tts='irodori').validate())
        self.voice.enable_ray_v2()

    @unittest.skipUnless(importlib.util.find_spec('numpy'), 'media extra required')
    def test_all_acting_intents_retain_their_own_beats(self):
        from ravora.ray_acting import STYLES, BEATS
        from ravora.irodori_speech import ALIASES
        self.assertEqual(set(STYLES),set(CAPTIONS) | set(ALIASES))
        self.voice.pause_deadline = float('inf')
        pcm = b'\0\x08\0\xf8'*2400
        def synth(text, acting, publish, **opts):
            self.assertEqual(opts['rate'], 48000)
            self.assertIn(acting, CAPTIONS)
            publish(pcm)
        with tempfile.TemporaryDirectory() as d, patch('ravora.irodori_speech.render', synth):
            for name in STYLES:
                self.voice.acting = name
                path = Path(d)/'test.wav'
                row = self.voice.create('確認。', path)
                self.assertEqual(row.get('acting','normal'), name)
                self.assertEqual(row['voice_acting'], ALIASES.get(name,name))
                self.assertEqual(row.get('pause_ms',0), round(1000*BEATS.get(name,0)))
                with wave.open(str(path)) as wav:
                    self.assertEqual((wav.getnchannels(),wav.getsampwidth(),wav.getframerate()), (1,2,48000))
                    self.assertEqual(wav.readframes(wav.getnframes()),
                                     bytes(2*round(48000*BEATS.get(name,0)))+pcm)

    def test_recordings_never_fall_back_to_previous_speaker(self):
        from ravora.spoken_language import fixed_reply, CLARIFICATIONS, FIXED
        from ravora.irodori_speech import recording_key
        from ravora import host_text
        with tempfile.TemporaryDirectory() as d, patch('ravora.irodori_speech.REPLIES', Path(d)), \
                patch('ravora.spoken_language.ray_v2_recording', side_effect=AssertionError):
            for key in (*CLARIFICATIONS, *FIXED):
                text, candidate = fixed_reply(key, 'ja', self.voice)
                self.assertIs(candidate, self.voice)
                (Path(d)/(recording_key(text)+'.wav')).write_bytes(b'invalid')
                self.assertIs(fixed_reply(key,'ja',self.voice)[1],self.voice)
            self.assertIs(host_text.recorded(self.voice,host_text.ENGINE),self.voice)

    def test_duration_key_and_english_profile(self):
        from scripts.prepare_japanese_news import duration_key
        from ravora.live_voice import live_reply_profiles
        cfg = ProviderSettings(twitch_ja_tts='irodori', twitch_en_tts='kokoro').validate()
        self.assertNotEqual(duration_key(10,'本文','irodori'), duration_key(10,'本文','aivis'))
        profile = live_reply_profiles(cfg,twitch=True)
        self.assertEqual(profile['ja'][2].voice,wire.VOICE)
        self.assertTrue(profile['en'][2].voice.startswith('en-US-Kokoro-'))
        self.assertNotEqual(live_reply_profiles(cfg,twitch=False)['ja'][2].voice,wire.VOICE)



class WorkerManifestTests(unittest.TestCase):
    def test_requires_all_local_models_and_a_pinned_manifest(self):
        from hashlib import sha256
        from scripts import irodori_service as service

        with tempfile.TemporaryDirectory() as d, patch.object(service, 'ROOT', Path(d)):
            rows = []
            for name in sorted(service.REQUIRED):
                path = Path(d)/name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(name.encode())
                rows.append(f'{sha256(path.read_bytes()).hexdigest()}  {name}\n')
            manifest = Path(d)/'models.sha256'
            for entries in (rows[:-1], rows, rows + rows[:1]):
                manifest.write_text(''.join(entries))
                digest = sha256(manifest.read_bytes()).hexdigest()
                with patch.dict(os.environ, RAVORA_IRODORI_MANIFEST_SHA256=digest):
                    if entries == rows:
                        service.verify()
                    else:
                        with self.assertRaises(RuntimeError):
                            service.verify()
            manifest.write_text(''.join(rows))
            with patch.dict(os.environ, RAVORA_IRODORI_MANIFEST_SHA256=''):
                with self.assertRaisesRegex(RuntimeError, 'IRODORI_MANIFEST'):
                    service.verify()
            path.write_bytes(b'changed')
            with patch.dict(os.environ, RAVORA_IRODORI_MANIFEST_SHA256=sha256(manifest.read_bytes()).hexdigest()):
                with self.assertRaisesRegex(RuntimeError, 'IRODORI_MODEL_HASH'):
                    service.verify()
