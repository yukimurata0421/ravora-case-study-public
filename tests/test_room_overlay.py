"""夜の部屋：画角の選択、文字の収まり、GPUとCPUの一致、固定バンドル。"""
from dataclasses import replace
from pathlib import Path
import os
import secrets
import tempfile
import threading
from types import SimpleNamespace
import tomllib
import unittest
from unittest.mock import patch

from importlib.util import find_spec
from unittest import SkipTest
if any(find_spec(dep) is None for dep in ('av', 'numpy', 'PIL', 'websocket')):
    raise SkipTest('Install the youtube-live extras for media tests.')

import numpy as np
from PIL import Image

from ravora import ray_v3
from ravora.desk_show import Card
from ravora.developer_http import DeveloperHTTP
from ravora.live_avatar import ProgramAvatar, bind_program_avatar
from ravora.live_http import LiveHandler
from ravora.live_media import OnAirTopic, Scene, Stage
from ravora.live_overlay import ChatLine
from ravora.room_overlay import CAPTION_SIZES, HAND, MOVE_DELAY, ROUND, SERIF, WALL, RoomOverlay, _fit, _wrap
from ravora.settings import SettingsError

ROOT = Path(__file__).resolve().parents[1]
FOLDER = ray_v3.FOLDER
CONFIG = tomllib.loads((ROOT/'examples/ray-v3.toml').read_text())
TOPIC = OnAirTopic('深夜まで開く駅前の新しい図書館', '街の暮らし新聞', 'https://example.com/a', '2026-12-20',
                   '', '', 'discussion', 1, 0, '', '', 'google_news', 'view')
TIER = Card('tier', '冬の夜食', '豚汁', '審議中', '', (('雑炊', 'S'), ('うどん', 'B')), 10)


class RoomTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.room = RoomOverlay(FOLDER, live=True)

    def setUp(self):
        self.desk = RoomOverlay(FOLDER, live=True)
        self.stage = Stage('Ray', 'こんばんは。', language='ja', current_topic=TOPIC)

    def settle(self, stage, frames=70):
        for _ in range(frames):
            self.desk.compose(stage)
        return self.desk._layer

    def test_bundle_is_pinned_and_replaces_the_overlay(self):
        server = SimpleNamespace(scene=Scene(live=True, animated=True))
        bind_program_avatar(server, ROOT, CONFIG)
        self.assertEqual(server.avatar_manifest['type'], 'ray-v3')
        self.assertTrue(server.scene.overlay.room and server.scene.overlay.live)
        self.assertFalse(any('/fonts/' in name for name in server.program_model))
        with self.assertRaisesRegex(SettingsError, 'ASSET_CHANGED'):
            bind_program_avatar(server, ROOT, dict(program_avatar=dict(renderer='ray-v3', bundle_sha256='bad')))

    def test_shot_follows_program_and_holds_a_letter_briefly(self):
        self.settle(self.stage, 2)
        self.assertEqual(self.desk.direct(self.stage), dict(board='note', letter=False))
        reply = replace(self.stage, chat=(ChatLine('mio', '初見です'),), selected=0)
        self.assertEqual(self.desk.direct(replace(reply, desk_card=TIER)), dict(board='tier', letter=True))
        self.settle(reply, 20)
        self.assertTrue(self.desk.direct(self.stage)['letter'])
        self.settle(self.stage, self.desk.theme.comment_linger_frames + 4)
        self.assertFalse(self.desk.direct(self.stage)['letter'])
        judge = replace(self.stage, desk_card=Card('judge', 'AIジャッジ', '相談', '本日の相談'))
        self.assertEqual(self.desk.direct(judge)['board'], 'judge')

    def test_words_wait_for_the_camera(self):
        self.settle(self.stage)
        wall = lambda: np.asarray(self.desk._layer.crop(WALL).getchannel('A')).max()
        self.assertGreater(wall(), 200)
        tier = replace(self.stage, desk_card=TIER)
        self.desk.compose(tier)
        self.assertEqual(wall(), 0)
        self.settle(tier, MOVE_DELAY - 2)
        self.assertEqual(wall(), 0)
        self.settle(tier, 20)
        self.assertGreater(wall(), 200)

    def test_departing_letter_follows_paper_even_on_repeated_frames_and_zoom(self):
        tier = Stage(language='ja', desk_card=TIER)
        reply = replace(tier, chat=(ChatLine('みお', 'いつもの帰り道'),), selected=0)
        self.settle(reply, 2)
        self.settle(tier, self.desk.theme.comment_linger_frames + 1)
        self.assertFalse(self.desk.direct(tier)['letter'])
        room = dict(tier=1., judge=0., zoom=1., x=0, y=0, letter=1.)
        def bounds():
            self.desk._write(tier, 1., room)
            ink = self.desk._layer.crop((1000, 700, 1680, 1000)).getchannel('A')
            return ink.getbbox(), ink.getextrema()[1]
        full, opacity = bounds()
        self.assertEqual(opacity, 255)
        self.assertEqual(bounds(), (full, opacity))
        room.update(letter=.5, zoom=1.05, x=-7.5, y=-12.5)
        moved, half = bounds()
        self.assertGreater(moved[0], full[0] + 35)
        self.assertGreater(moved[1], full[1] + 16)
        self.assertAlmostEqual(half, 128, delta=1)
        room.update(letter=0.)
        self.assertEqual(bounds(), (None, 0))
        self.assertIsNone(self.desk._letter)

    def test_dissolve_keeps_ink_on_the_visible_board_and_finishes_in_either_direction(self):
        tier = Stage(language='ja', desk_card=TIER)
        judge = replace(tier, desk_card=Card('judge', 'AIジャッジ', '夜中のプリン', '本日の相談'))
        self.settle(tier, 2)
        def wall():
            return self.desk._layer.crop(WALL).getchannel('A')
        for stage, end in ((judge, 1), (tier, 0)):
            before = wall().tobytes()
            for t in (0., 0., .1, .3, .5, .5, .7, .9, 1.):
                weight = t if end else 1. - t
                room = dict(tier=1. - weight, judge=weight, letter=0., zoom=1., x=0., y=0.)
                self.desk._write(stage, 1., room)
                if not t:
                    self.assertEqual(wall().tobytes(), before)
                self.assertGreater(wall().getextrema()[1], 54)
            self.assertIsNone(self.desk._departing)
            self.assertNotEqual(wall().tobytes(), before)
            self.assertGreater(wall().getextrema()[1], 200)

    def test_long_text_fits_without_splitting_words(self):
        serif, hand = self.room.face(SERIF), self.room.face(HAND)
        size, rows = _fit('Late-night library near the station draws readers with quiet seats', serif,
                          ((34, 3), (31, 4), (28, 4), (25, 5), (22, 6)), 376)
        self.assertEqual(' '.join(rows), 'Late-night library near the station draws readers with quiet seats')
        for text in ('宇宙の話が好きです。' * 60, 'w' * 900, '😊' * 40 + '髙橋'):
            size, rows = _fit(text, hand, ((29, 2), (24, 3), (20, 4)), 390)
            self.assertLessEqual(len(rows), 4)
            self.assertTrue(all(hand(size).getlength(row) <= 391 for row in rows))
        self.assertEqual(_wrap('2袋目は、さすがに言い逃れできないね。有罪。でも今日は、早めに休もう。', self.room.face(ROUND)(44), 1300, 2),
                         ['2袋目は、さすがに言い逃れできないね。有罪。', 'でも今日は、早めに休もう。'])

    def test_longest_caption_page_stays_between_the_props(self):
        for text in ('あ' * 84, 'W' * 60, '宇宙が生まれてからまだ8億年くらいしか経っていない頃で、' * 3):
            panel, left = self.desk._subtitles(replace(self.stage, caption=text[:84]))
            self.assertGreaterEqual(left, 400)
            self.assertLessEqual(left + panel.width, 1770)
        self.assertLess(CAPTION_SIZES[-1], CAPTION_SIZES[0])

    def test_tier_thinking_clears_last_subtitle_without_inventing_speech(self):
        waiting = Stage(language='ja', desk_card=TIER, thinking=True)
        spoken = replace(waiting, speaker='Ray', caption='次は、単語帳！', thinking=False)
        area = (400, 900, 1780, 1070)
        self.assertIsNotNone(self.settle(spoken, 2).crop(area).getbbox())
        for previous in ('', spoken.caption):
            with self.subTest(previous=previous):
                stage = replace(waiting, previous=previous)
                self.assertIsNone(self.settle(stage, 2).crop(area).getbbox())
                self.assertEqual(ray_v3.acting(stage, None), ('think', 'thinking'))
        self.assertIsNotNone(self.settle(replace(waiting, speaker='Ray', caption='うーん…'), 2)
                             .crop(area).getbbox())

    def test_thinking_never_substitutes_a_caption_or_hides_a_real_one(self):
        for lang, words in (('ja', 'うーん…'), ('en', 'Hmm…')):
            with self.subTest(lang=lang):
                pause = Stage(language=lang, previous=words)
                self.assertIsNotNone(self.desk._subtitles(pause))
                self.assertIsNone(self.desk._subtitles(replace(pause, thinking=True)))
                for speaker in ('Ray', 'Host'):
                    line = Stage(language=lang, speaker=speaker, caption=words)
                    self.assertEqual(self.desk._subtitles(replace(line, thinking=True)), self.desk._subtitles(line))

    def test_close_caption_clears_cup_and_badge(self):
        for text in ('窓ぎわの席でページをめくっているうちに、気づいたらもう閉館の時間。'
                     'あと一章だけ読みたいのに、そういうときに限って続きが気になるんだよね。',
                     'あ' * 84, 'W' * 60):
            panel, left = self.desk._subtitles(replace(self.stage, caption=text), close=True)
            x0, _, x1, _ = panel.getchannel('A').getbbox()
            self.assertGreater(left + x0, 450)
            self.assertLess(left + x1, 1760)

    def test_badge_stays_bottom_left_during_zoom_and_board_changes(self):
        news = replace(self.stage, caption='')
        reply = replace(news, chat=(ChatLine('mio', 'こんばんは'),), selected=0)
        tier = replace(news, desk_card=TIER)
        judge = replace(news, desk_card=Card('judge', 'AIジャッジ', '夜中のプリン', '本日の相談'))
        for live in (False, True):
            desk = RoomOverlay(FOLDER, live=live)
            expected = desk._badge_tile(live)
            for stage in (news, reply, tier, judge, news):
                for _ in range(MOVE_DELAY + 10):
                    stamp, _ = desk._update_motion(stage)
                    desk._write(stage, stamp)
                    self.assertEqual(desk._layer.crop((34, 1007, 254, 1067)), expected)
                    self.assertIsNone(desk._layer.crop((1750, 990, 1920, 1050)).getbbox())

    def test_host_quote_keeps_its_own_credit_and_restores_the_article(self):
        for section in ('current_topic', 'resume_topic'):
            news = Stage(language='ja', **{section: TOPIC})
            host = replace(news, host_turn=True, host_caption='ねえ、レイ。図書館、行ってみない？', thinking=True)
            self.settle(host, 2)
            _, _, label, title, small = self.desk._ink_key
            self.assertEqual((label, title), ('ホストと対話中', host.host_caption))
            self.assertNotIn(TOPIC.publisher, ''.join(small))
            self.assertNotIn(TOPIC.date, ''.join(small))
            self.settle(news, 2)
            self.assertEqual(self.desk._ink_key[3], TOPIC.title)
            self.assertIn(TOPIC.publisher, ''.join(self.desk._ink_key[4]))

    def test_twelve_items_in_one_rank_are_all_drawn(self):
        names = [f'とても長い夜食の名前{i}' for i in range(12)]
        size, rows = self.room._tier_rows(names, 500)
        self.assertEqual([name for row in rows for name, _, _ in row], names)
        self.assertTrue(all(sum(t[2] for t in row) <= 500 for row in rows))
        self.assertLessEqual(len(rows) * (self.room._tag_size(size, False)[1] + 8), 88)

    def test_crowded_rank_can_use_the_empty_rows_without_truncation(self):
        names = '豚汁 かけそば 焼きおにぎり わかめスープ 温泉たまご きつねうどん 味噌ラーメン お茶漬け チーズトースト ホットミルク おでん 雑炊'.split()
        for rank in ('S', 'F'):
            with self.subTest(rank=rank), patch.object(self.desk, '_tag', wraps=self.desk._tag) as paint:
                card = replace(TIER, board=tuple((name, rank) for name in names), total=len(names))
                self.desk._tier_board(card, True)
                self.assertEqual([call.args[0] for call in paint.call_args_list], names)
                self.assertGreaterEqual(min(call.args[1] for call in paint.call_args_list), 22)

    def test_stamp_waits_for_the_verdict(self):
        waiting = replace(self.stage, desk_card=Card('judge', 'AIジャッジ', '夜中のプリン', '視聴者の相談'))
        self.settle(waiting)
        before = np.asarray(self.desk._layer.crop((1460, 420, 1700, 560)).getchannel('A')).sum()
        decided = replace(waiting, desk_card=replace(waiting.desk_card, result='有罪'))
        with patch.object(self.desk, '_judge_paper', wraps=self.desk._judge_paper) as paper:
            self.settle(decided, 14)
            paper.assert_called_once_with(decided.desk_card)
        self.assertGreater(np.asarray(self.desk._layer.crop((1460, 420, 1700, 560)).getchannel('A')).sum(), before + 100000)
        self.settle(waiting)
        self.assertEqual(np.asarray(self.desk._layer.crop((1460, 420, 1700, 560)).getchannel('A')).sum(), before)

    def test_gaze_and_state_follow_the_turn(self):
        clip = object()
        self.assertEqual(ray_v3.acting(self.stage, clip), ('auto', 'speaking'))
        self.assertEqual(ray_v3.acting(replace(self.stage, thinking=True), None), ('think', 'thinking'))
        self.assertEqual(ray_v3.acting(replace(self.stage, host_speaking=True), None), ('listen', 'listening'))
        self.assertEqual(ray_v3.acting(replace(self.stage, chat_glance=True), clip), ('chat_read', 'speaking'))

    @unittest.skipUnless(os.environ.get('RAY_TEST_GPU') == '1', 'optional OpenCL test')
    def test_gpu_matches_cpu_and_updates_only_after_changes(self):
        from ravora.gpu_compositor import Compositor
        try:
            gpu = Compositor()
        except (OSError, RuntimeError) as exc:
            self.skipTest(type(exc).__name__)
        self.addCleanup(gpu.close)
        picture = Image.new('RGBA', (1920, 1080), (96, 70, 64, 255))
        video = SimpleNamespace(device=gpu, render=gpu.render)
        for stage in (self.stage, replace(self.stage, caption='字幕だけ変わったよ。'), replace(self.stage, desk_card=TIER)):
            self.settle(stage, 60)
            frame = self.desk.compose(stage, picture, video=video)
            actual = np.asarray(frame.to_image(src_colorspace='ITU709')).astype(int)
            expected = np.asarray(self.desk.compose(stage, picture)).astype(int)
            self.assertLess(np.abs(actual - expected).mean(), 1.5)


@unittest.skipUnless(os.environ.get('RAY_TEST_BROWSER') == '1', 'optional browser rendering')
class RoomBrowserTests(unittest.TestCase):
    """配信用の実バンドルをローカルで描画する。音声入力や配信先への接続は行わない。"""
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        server = DeveloperHTTP(None, secrets.token_urlsafe(32), 0, handler=LiveHandler)
        self.addCleanup(server.server_close)
        server.scene = Scene(live=True, animated=True)
        bind_program_avatar(server, ROOT, CONFIG)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        try:
            self.avatar = ProgramAvatar(server.server_port, Path(folder.name), software=True)
        except SettingsError as exc:
            if str(exc) == 'PROGRAM_AVATAR_CHROMIUM_REQUIRED':
                self.skipTest(str(exc))
            raise
        self.addCleanup(self.avatar.close)

    def picture(self, tick, board, *, video=False):
        stage = Stage()
        pose = ray_v3.controls(stage, None, shot=dict(board=board, letter=False))
        image = self.avatar.draw(tick, stage, None, None, pose, pipelined=video)
        self.room = None if image is None else image.info['ray_room']
        return None if image is None else np.asarray(image, dtype=np.float32)[:, :, :3]

    def test_zoom_keeps_desk_and_dissolve_only_blends_the_two_boards(self):
        wall = np.s_[210:499, 1160:1550]
        tier = self.picture(26, 'tier')[wall]
        middle = self.picture(32, 'judge')[wall]
        self.assertAlmostEqual(self.room['judge'], .5)
        self.assertAlmostEqual(self.room['tier'], .5)
        judge = self.picture(46, 'judge')[wall]
        self.assertGreater(np.abs(tier - judge).mean(), 50)
        self.assertLess(np.abs(middle - (tier + judge) / 2).mean(), 5)
        # 寄りへ戻る10枚目。以前の寄り専用の机は y=986 で水平に切れていた。
        desk = self.picture(56, 'note')[979:993, 40:960].mean(axis=2)
        self.assertLess(np.abs(np.diff(desk, axis=0)).mean(axis=1).max(), 6)

    def test_pipeline_returns_preceding_frame_and_drops_stale_one_on_fallback(self):
        if not self.avatar.evaluate('window.programAvatar.then(a=>a.compressed)'):
            self.skipTest('WebCodecs AVC unavailable')
        wall = np.s_[210:499, 1160:1550]
        tier = self.picture(30, 'tier')[wall]
        judge = self.picture(60, 'judge')[wall]
        self.assertIsNone(self.picture(90, 'tier', video=True))
        self.assertEqual(self.avatar.pose_lead, 2)
        self.assertLess(np.abs(self.picture(120, 'judge', video=True)[wall] - tier).mean(), 8)
        self.assertEqual(self.room['tier'], 1.)
        # このテストが所有するタブだけでエンコーダーを失敗させる。
        self.avatar.evaluate("void (VideoEncoder.prototype.encode=()=>{throw new Error('test')})")
        self.assertLess(np.abs(self.picture(150, 'tier', video=True)[wall] - tier).mean(), 5)
        self.assertEqual(self.room['tier'], 1.)
        self.assertFalse(self.avatar.video_poses)
        self.assertEqual(self.avatar.pose_lead, 1)
        self.assertLess(np.abs(self.picture(180, 'judge', video=True)[wall] - judge).mean(), 5)
        self.assertEqual(self.room['judge'], 1.)


if __name__ == '__main__':
    unittest.main()
