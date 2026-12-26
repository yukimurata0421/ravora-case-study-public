"""RAY V4 の定時配信。素材、発話の同期、字幕と机の配置を確認する。"""
from contextlib import ExitStack
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import tempfile
import threading
import tomllib
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from importlib.util import find_spec
if any(find_spec(dep) is None for dep in ('av', 'numpy', 'PIL', 'websocket')):
    raise unittest.SkipTest('Install the youtube-live extras for media tests.')

import av
import numpy as np
from PIL import Image

from ravora import ray_v4, slot_gpu
from ravora.desk_show import Card
from ravora.desk_v4 import DeskOverlay
from ravora.live_avatar import ProgramAvatar, _complete_desk, bind_program_avatar
from ravora.live_media import Clip, OnAirTopic, SAMPLES, Stage
from ravora.live_overlay import ChatLine, NO_LINE_END, NO_LINE_START
from ravora.room_overlay import BANDS, SERIF, WALL
from ravora.settings import SettingsError

ROOT = Path(__file__).resolve().parents[1]
FOLDER = Path(ray_v4.__file__).resolve().parent/ray_v4.FOLDER
CONFIG = tomllib.loads((ROOT/'examples/ray-v4.toml').read_text())
TOPIC = OnAirTopic('図書館が夜まで開いたら、帰り道はどう変わる？', '街の暮らし新聞', 'https://example.com/a',
                   '2026-12-23', '', '', 'discussion', 1, 0, '', '', 'google_news', 'view')
TIER = Card('tier', '冬の夜食', '豚汁', '審議中', '', (('雑炊', 'S'), ('うどん', 'B')), 10)
JUDGE = Card('judge', 'AIジャッジ', '最後のプリンを食べた。', '視聴者の相談', 'ギリセーフ')


class ProgramTests(unittest.TestCase):
    def test_incomplete_desk_is_not_published(self):
        # 配信と同じ NV12 の輝度面。細部が動いても広い範囲の欠けを区別する。
        pixels = np.full((1080, 1920), 43, dtype=np.uint8)
        pixels[310:569, 505:784] = 227
        pixels[400:426, 540:717] = 42
        pixels[530:544, 600:669] = 90
        pixels[594:775, 550:725] = 203
        pixels[710:856, 291:435] = 215
        pixels[733:935, 875:970] = 120

        def surface(y):
            frame = av.VideoFrame(1920, 1080, 'nv12')
            plane = frame.planes[0]
            np.ndarray(y.shape, np.uint8, plane, strides=(plane.line_size, 1))[:] = y
            return frame

        good = surface(pixels)
        self.assertTrue(_complete_desk(good))
        self.assertTrue(_complete_desk(Image.fromarray(pixels)))
        avatar = ProgramAvatar.__new__(ProgramAvatar)
        avatar.condition = threading.Condition()
        avatar.renderer, avatar.finished, avatar.failure = 'ray-v4', good, None
        avatar.rendered = avatar.incomplete = 0

        def submit(frame):
            def draw(*args, **kwargs):
                avatar.closed = True
                return frame
            avatar.closed, avatar.pending, avatar.draw = False, (1,), draw
            avatar._run()
            self.assertIsNone(avatar.failure)

        for rows, cols, fill in ((slice(300, 575), slice(450, 810), 43),
                                 (slice(579, 873), slice(250, 844), 43),
                                 (slice(80, 349), slice(300, 928), 172),
                                 (slice(600, 901), slice(239, 432), 43),
                                 (slice(679, 970), slice(860, 996), 43)):
            damaged = pixels.copy()
            damaged[rows, cols] = fill
            submit(surface(damaged))
            self.assertIs(avatar.finished, good)
        self.assertEqual((avatar.incomplete, avatar.rendered), (5, 0))
        next_pose = surface(pixels)
        submit(next_pose)
        self.assertIs(avatar.finished, next_pose)
        self.assertEqual(avatar.rendered, 1)
        avatar.renderer = 'ray-v3'
        submit(surface(damaged))
        self.assertEqual(avatar.rendered, 2)

    def test_default_and_gpu(self):
        self.assertEqual(CONFIG['program_avatar']['renderer'], 'ray-v4')
        avatar = SimpleNamespace(renderer='ray-v4', evaluate=lambda _: 'ANGLE (NVIDIA GeForce)')
        self.assertIn('NVIDIA', slot_gpu.check_avatar(avatar))
        for gpu in ('SwiftShader', 'NVIDIA software', '', None):
            avatar.evaluate = lambda _: gpu
            with self.assertRaisesRegex(SettingsError, 'JA_SLOT_GPU_AVATAR_REQUIRED'):
                slot_gpu.check_avatar(avatar)

    def test_expressive_voice_is_scoped_to_the_scheduled_studio(self):
        from ravora import ray_emotion
        settings = SimpleNamespace(mode='cloud', api_enabled=True, jev_key='fixture', jev_model='jev-1.14.0')
        controller = SimpleNamespace(s=settings, store=SimpleNamespace(scheduled_budget=True),
                                     reaction=SimpleNamespace(expressive=False))
        pipeline = SimpleNamespace(bridge=SimpleNamespace(controller=controller))
        slot = SimpleNamespace(arm='en-11', start=0)
        with patch.object(ray_emotion, 'ChunkEmotions') as engine, ExitStack() as resources:
            ray_emotion.attach(resources, pipeline, slot, CONFIG)
            engine.assert_not_called()
            slot.arm = 'ja-19'
            ray_emotion.attach(resources, pipeline, slot, CONFIG)
            self.assertIs(controller.ray_emotions, engine.return_value)
            self.assertTrue(controller.reaction.expressive)
        engine.return_value.close.assert_called_once()

    def test_only_pinned_files_and_no_partial_install(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))/ray_v4.FOLDER
        folder.mkdir(parents=True)
        server = SimpleNamespace()
        def bind(mapping):
            raw = json.dumps(mapping).encode()
            (folder/'manifest.json').write_bytes(raw)
            ray_v4.bind(server, folder.parents[2], dict(bundle_sha256=sha256(raw).hexdigest()))
        files = dict.fromkeys(sorted(ray_v4.REQUIRED), sha256(b'fixture').hexdigest())
        with self.assertRaisesRegex(SettingsError, 'INVALID_PROGRAM_AVATAR_ASSET'):
            bind({**files, '../test': 'x'})
        with self.assertRaisesRegex(SettingsError, 'INVALID_PROGRAM_AVATAR_ASSET'):
            bind({k: v for k, v in files.items() if k != 'assets/face_hires/face_base_facemap.png'})
        first = folder/next(iter(files))
        first.parent.mkdir(parents=True)
        first.write_bytes(b'changed')
        with self.assertRaisesRegex(SettingsError, 'PROGRAM_AVATAR_ASSET_CHANGED'):
            bind(files)
        first.unlink()
        first.symlink_to(folder/'manifest.json')
        with self.assertRaisesRegex(SettingsError, 'INVALID_PROGRAM_AVATAR_ASSET'):
            bind(files)
        self.assertFalse(hasattr(server, 'program_model'))

    def test_only_dry_ray_voice_opens_the_mouth(self):
        pcm = bytes(SAMPLES * 4) + np.full(SAMPLES, 8000, '<i2').tobytes()
        clip = Clip('Ray', 'お', pcm=pcm, mouth_plan=[dict(shape='O', start=0., end=.1)])
        clip.playout_pcm *= 2
        clip.take()
        stage = Stage(speaker='Ray', chat_glance=True)
        self.assertEqual(ray_v4.controls(stage, clip, lead_frames=1)[1], 0.)
        pose, opening, _, rounded = ray_v4.controls(stage, clip, lead_frames=2)
        self.assertEqual((pose['gaze'], pose['state']), ('chat_read', 'speaking'))
        self.assertGreater(min(opening, rounded), .5)
        self.assertEqual(ray_v4.controls(stage, clip, lead_frames=3)[1], 0.)
        for stage, gaze in ((Stage(speaker='Host'), 'listen'), (Stage(thinking=True), 'think'),
                            (Stage(bookend='opening'), 'camera')):
            face, opening, _, _ = ray_v4.controls(stage, clip, lead_frames=2)
            self.assertEqual((face['gaze'], opening), (gaze, 0.))

    def test_first_compressed_pose_and_jpeg_fallback(self):
        avatar = ProgramAvatar.__new__(ProgramAvatar)
        avatar.renderer, avatar.pose_lead, avatar.video_poses = 'ray-v4', 1, True
        avatar.evaluate = lambda _: None
        self.assertIsNone(avatar.draw(0, Stage(), None, None, pipelined=True))
        self.assertEqual(avatar.pose_lead, 2)
        avatar.evaluate = lambda _: 'jpeg'
        with patch('ravora.live_avatar._decode_rgb') as decode:
            avatar.draw(1, Stage(), None, None, pipelined=True)
            decode.assert_called_once_with('jpeg')
        self.assertFalse(avatar.video_poses)
        self.assertEqual(avatar.pose_lead, 1)


class DeskTests(unittest.TestCase):
    def setUp(self):
        self.desk = DeskOverlay(FOLDER, live=True, hours='19:00–21:00')
        self.news = Stage('Ray', '何を読もうかな。', language='ja', current_topic=TOPIC)

    def layer(self, stage, ticks=1):
        for _ in range(ticks):
            stamp, _ = self.desk._update_motion(stage)
            self.desk._write(stage, stamp)
        return self.desk._layer.getchannel('A')

    def test_scoped_studio_model_and_desk(self):
        for live in (True, False):
            overlay = SimpleNamespace(live=live, hours='19:00–21:00')
            server = SimpleNamespace(scene=SimpleNamespace(overlay=overlay))
            bind_program_avatar(server, ROOT, CONFIG)
            self.assertIsInstance(server.scene.overlay, DeskOverlay)
            self.assertEqual((server.scene.overlay.live, server.scene.overlay.hours), (live, overlay.hours))
            self.assertEqual(server.avatar_manifest['sha256'], CONFIG['program_avatar']['bundle_sha256'])
            self.assertEqual(set(server.program_model), {'/program-avatar', '/ray-v4.js', *('/'+x for x in ray_v4.MODEL)})
            body, mime = server.program_model['/program-avatar']
            self.assertIn(f'data-live="{int(live)}"'.encode(), body)
            self.assertIn(b'/ray-v4.js', body)
            self.assertFalse(any(x in body for x in (b'debug', b'ws://', b'wss://')))
            self.assertIn('text/html', mime)
            self.assertIsInstance(server.program_model['/assets/parts_meta.json'][0], bytes)
            self.assertEqual(server.program_model['/assets/parts_meta.json'][1], 'application/octet-stream')

    def test_clear_note_and_keep_props_visible(self):
        layer = self.layer(self.news)
        self.assertIsNotNone(layer.crop(WALL).getbbox())
        self.assertIsNone(layer.crop((0, 0, 1050, 700)).getbbox())
        self.assertIsNone(layer.crop((0, 930, 450, 1080)).getbbox())
        self.assertIsNone(layer.crop((1534, 952, 1878, 1038)).getbbox())
        self.assertIsNone(self.layer(Stage(language='ja')).getbbox())

    def test_title_breaks_and_long_subtitles(self):
        fields = list(self.desk._title_rows(TOPIC.title))
        self.assertEqual(''.join(row for _, (_, row) in fields), TOPIC.title)
        for y, (size, row) in fields:
            self.assertLessEqual(y, 232)
            self.assertLessEqual(self.desk.face(SERIF)(size).getlength(row), 377)
            self.assertNotIn(row[0], NO_LINE_START)
            self.assertNotIn(row[-1], NO_LINE_END)
        for text in ('あ' * 84, 'W' * 60, '駅で借りた長い物語を、家に帰ってから読む。' * 3):
            panel, left = self.desk._subtitles(replace(self.news, caption=text))
            self.assertGreaterEqual(left, 450)
            self.assertLess(left + panel.width, 1534)
        self.assertIsNone(self.desk._subtitles(Stage(language='ja', thinking=True, previous='直前の話')))

    def test_letter_host_and_chalkboard_transitions(self):
        letter = replace(self.news, chat=(ChatLine('みお', 'こんばんは！'),), selected=0)
        band = (1050, BANDS[1][0], 1528, BANDS[1][1])
        self.assertIsNotNone(self.layer(letter, 12).crop(band).getbbox())
        host = replace(letter, host_speaking=True, speaker='Host', host_turn=True)
        self.assertIsNone(self.layer(host).crop(band).getbbox())
        for card in (TIER, JUDGE):
            board = Stage(language='ja', desk_card=card)
            layer = self.layer(board)
            self.assertEqual(self.desk._ink_key[0], card.kind)
            self.assertIsNotNone(layer.crop(WALL).getbbox())
            self.assertIsNone(layer.crop((0, 0, 1050, 700)).getbbox())
        self.layer(self.news)
        self.assertEqual(self.desk._ink_key[0], 'note')


class CompositorTests(unittest.TestCase):
    def test_gpu_layers_follow_changes_and_clear(self):
        from ravora.gpu_compositor import Compositor

        def pixels(plane):
            return np.ndarray((plane.height, plane.width), dtype=np.uint8,
                              buffer=plane, strides=(plane.line_size, 1))

        try:
            gpu = Compositor()
        except (OSError, RuntimeError) as exc:
            self.skipTest(type(exc).__name__)
        self.addCleanup(gpu.close)
        desk = DeskOverlay(FOLDER, live=True)
        video = SimpleNamespace(device=gpu, render=gpu.render)
        portrait = Image.new('RGBA', (1920, 1080), (78, 60, 47, 255))
        news = Stage('Ray', '図書館の帰り道。', language='ja', current_topic=TOPIC)
        for stage in (news, replace(news, caption='字幕が変わった。'), Stage(desk_card=TIER),
                      Stage(desk_card=JUDGE), Stage(language='ja')):
            for _ in range(60):
                desk._update_motion(stage)
            frame = desk.compose(stage, portrait, video=video)
            # RGB に戻すと単色でも丸めで2階調ずれる。送出時の BT.709 で比較する。
            cpu = av.VideoFrame.from_image(desk.compose(stage, portrait)).reformat(
                format='yuv420p', dst_colorspace='ITU709')
            self.assertEqual((frame.format.name, frame.colorspace, frame.color_range), ('yuv420p', 1, 1))
            for index, (actual, expected) in enumerate(zip(frame.planes, cpu.planes, strict=True)):
                with self.subTest(stage=stage.caption or getattr(stage.desk_card, 'kind', 'idle'), plane=index):
                    error = np.abs(pixels(actual).astype('int16') - pixels(expected))
                    self.assertLess(error.mean(), 1.1)
                    if index == 0:
                        self.assertLessEqual(error.max(), 2)
