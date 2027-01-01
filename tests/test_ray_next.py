"""Check the portable entry points, bounded retrieval and local encoder settings."""

from importlib.util import find_spec
import json
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from ravora import conversation, edge_grpc, fast_voice, host_pipeline, providers
from ravora.adapters import errors, gemini, jev, wavenet
from ravora.context_prompt import context_text
from ravora.storage import retrieval, turns, usage
from ravora.voice import draft, endpoint


class Boundaries(unittest.TestCase):
    def test_entry_points_share_implementations_and_errors(self):
        for entry, implementation in (
            (providers.ProviderError, errors.ProviderError),
            (edge_grpc.EdgeError, errors.EdgeError),
            (providers.GeminiText, gemini.GeminiText),
            (providers.JevReaction, jev.JevReaction),
            (providers.WaveNetSpeech, wavenet.WaveNetSpeech),
            (fast_voice.SpeechEndpoint, endpoint.SpeechEndpoint),
            (host_pipeline.VoiceLead, draft.VoiceLead),
            (conversation.MemoryStore, turns.MemoryStore),
            (conversation.MemoryStore.dispatch_budgeted_reply, usage.UsageLedger.dispatch_budgeted_reply),
        ):
            self.assertIs(entry, implementation)

    @unittest.skipUnless(find_spec('PIL') and find_spec('numpy'), 'requires the avatar extra')
    def test_caption_entry_point(self):
        from ravora import live_overlay
        from ravora.rendering import background, captions
        self.assertIs(live_overlay.ChatLine, captions.ChatLine)
        self.assertIs(live_overlay.caption_layout, captions.caption_layout)
        self.assertIs(live_overlay.backdrop, background.backdrop)

    def test_invalid_scope_or_excessive_search_stops_before_reading(self):
        connect = Mock(side_effect=AssertionError('unexpected query'))
        for scope, limit in (('other', 4), ('cloud', 13), ('offline', True)):
            with self.assertRaisesRegex(ValueError, 'INVALID_EPISODE_LIMITS'):
                retrieval.find_episodes(
                    connect, 'a', 'topic', scope=scope, limit=limit, max_chars=1000, clock=time.time
                )
        connect.assert_not_called()

    def test_serialized_context_excludes_duplicate_turn_and_preserves_room(self):
        def row(tier, key):
            return dict(tier=tier, source_turn_id=key, text='犬と散歩。' * 230)

        groups = {1: [row(1, 'a')], 2: [row(2, 'b')], 3: [row(3, 'a'), row(3, 'c')]}
        original = json.dumps(groups)
        selected = retrieval.select_context(groups, 6, 1800)
        self.assertEqual([s['source_turn_id'] for s in selected], ['a', 'b', 'c'])
        self.assertLessEqual(len(context_text(selected)), 1800)
        self.assertEqual(json.dumps(groups), original)


class Program(unittest.TestCase):
    @unittest.skipUnless(find_spec('av'), 'requires the live media extra')
    def test_handsfree_resampling_does_not_allocate_a_worker_pool_per_preview(self):
        import io
        import wave
        from ravora import live_handsfree as host
        from ravora.live_media import RATE

        with patch.object(host.av, 'AudioResampler', wraps=host.av.AudioResampler) as resampler:
            for length in (RATE // 10, RATE // 2):
                body = host.host_wave(b'\x01\x20' * length)
                with wave.open(io.BytesIO(body)) as wav:
                    self.assertEqual((wav.getframerate(), wav.getnchannels()), (16000, 1))
                    self.assertEqual(wav.getnframes(), length // 3)
                resampler.assert_called_with(format='s16', layout='mono', rate=16000, threads=1)

    def test_closes_rate_limit_and_gone_without_changing_their_meaning(self):
        from io import BytesIO
        from urllib.error import HTTPError
        from ravora.program.news_source import SourceBusy, gone, read_source

        url = 'https://example.invalid/topic'
        for status, removed in ((404, True), (410, True), (429, False), (502, False)):
            error = HTTPError(url, status, 'test', {}, BytesIO())
            self.assertEqual(gone(url, Mock(side_effect=error)), removed)
            self.assertTrue(error.closed)
        missing = HTTPError(url, 404, 'removed', {}, BytesIO())
        with self.assertRaises(HTTPError) as failure:
            read_source(url, Mock(side_effect=missing))
        self.assertEqual(failure.exception.code, 404)
        self.assertTrue(missing.closed)
        for status, limited in ((429, True), (503, True), (502, False)):
            error = HTTPError(url, status, 'test', {'Retry-After': '80'}, BytesIO())
            get = Mock(side_effect=error)
            with self.assertRaises(SourceBusy) as caught:
                read_source(url, get)
            self.assertEqual((caught.exception.retry_after, caught.exception.limited), (80, limited))
            get.assert_called_once_with(url)
            self.assertTrue(error.closed)

    def test_encoder_selection_preserves_transport_options(self):
        from ravora.program.codecs import add_streams

        for name in ('libx264', 'libx265', 'h264_nvenc', 'hevc_nvenc'):
            for publish in (True, False):
                twitch = '264' in name
                output = Mock()
                output.add_stream.side_effect = lambda *a, **kw: SimpleNamespace(
                    codec_context=SimpleNamespace()
                )
                video, audio = add_streams(
                    output,
                    name,
                    fps=30,
                    sample_rate=48000,
                    size=(1920, 1080),
                    twitch=twitch,
                    publish=publish,
                )
                codec = video.codec_context
                self.assertEqual((codec.width, codec.height, codec.pix_fmt), (1920, 1080, 'yuv420p'))
                self.assertEqual(codec.bit_rate, 4500000 if twitch else 6000000)
                self.assertEqual(codec.options.get('forced-idr'), '1' if publish else None)
                if name.endswith('nvenc'):
                    self.assertEqual((codec.gop_size, codec.max_b_frames), (60, 0))
                if twitch:
                    self.assertEqual(codec.options.get('profile'), 'high')
                self.assertEqual(
                    (audio.codec_context.layout, audio.codec_context.bit_rate), ('stereo', 128000)
                )
                output.add_stream.assert_any_call('aac', rate=48000)
                output.add_stream.assert_any_call(name, rate=30)

    @unittest.skipUnless(find_spec('av'), 'requires the live media extra')
    def test_cpu_scene_conversion_matches_original_and_preserves_previous_frame(self):
        import av
        from PIL import Image
        from ravora.live_media import Scene, Stage

        scene = Scene()
        scene.overlay = Mock(room=False, animating=False)
        scene.overlay.compose.side_effect = [
            Image.new('RGB', (320, 180), 'darkgreen'),
            Image.new('RGB', (320, 180), 'crimson'),
        ]
        original = av.VideoFrame.from_image(Image.new('RGB', (320, 180), 'darkgreen'))
        expected = original.reformat(format='yuv420p', dst_colorspace='ITU709').to_ndarray().tobytes()
        first = scene.render(Stage(caption='first'))
        second = scene.render(Stage(caption='second'))
        self.assertEqual(expected, first.to_ndarray().tobytes())
        self.assertNotEqual(expected, second.to_ndarray().tobytes())
