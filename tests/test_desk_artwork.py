"""日本語の参加企画を、配信と同じ描画関数で確認する。"""
from dataclasses import replace
from importlib.util import find_spec
import unittest
from unittest.mock import patch

if any(find_spec(dep) is None for dep in ('av', 'numpy', 'PIL', 'websocket')):
    raise unittest.SkipTest('youtube-live extra required')

from PIL import ImageDraw

from ravora import desk_artwork
from ravora.desk_show import Card
from ravora.live_media import Stage
from ravora.live_overlay import ChatLine, COLUMN, COLUMN_TOP, DESK_X, Overlay


def paint(draw, card):
    with patch.object(ImageDraw.ImageDraw, 'text', autospec=True, side_effect=ImageDraw.ImageDraw.text) as output:
        image = draw(card)
    return image, [call.args[2] for call in output.call_args_list]


class DeskArtworkTests(unittest.TestCase):
    def setUp(self):
        self.tier = Card('tier', '冬の夜食', 'おにぎり', '審議中', board=(('雑炊', 'S'),),
                         total=10, rule='湯気を見るだけで報われるか')
        self.judge = Card('judge', 'AIジャッジ', '昨日ポテチ2袋食べた', '視聴者の相談')

    def test_panel_sizes_and_transparency(self):
        for view in (self.tier, self.judge):
            for draw, size in ((desk_artwork.show_card, (COLUMN, 311)), (desk_artwork.listener_note, (460, 166))):
                image = draw(view)
                self.assertEqual(image.mode, 'RGBA')
                self.assertEqual(image.size, size)
                self.assertEqual(image.getpixel((0, 0))[3], 0)
                self.assertEqual(image.getpixel((100, 100))[3], 255)

    def test_item_reveal_and_rank_change(self):
        _, before = paint(desk_artwork.show_card, self.tier)
        self.assertEqual(before.count('おにぎり'), 1)
        self.assertNotIn('ランク決定', before)
        rank = replace(self.tier, label='判定', result='B', board=self.tier.board + (('おにぎり', 'B'),))
        _, after = paint(desk_artwork.show_card, rank)
        self.assertEqual(after.count('おにぎり'), 2)
        self.assertIn('ランク決定', after)
        changed = replace(rank, label='再評価', result='B → S', board=self.tier.board + (('おにぎり', 'S'),))
        _, labels = paint(desk_artwork.show_card, changed)
        self.assertEqual((labels.count('B'), labels.count('S')), (2, 2))
        self.assertIn('再評価', labels)

    def test_long_names_and_question_fit(self):
        names = tuple('深夜に食べたい熱々の' + name for name in ('餃子', '肉饅', '雑炊', '焼芋'))
        self.assertTrue(all(len(name) == 12 for name in names))
        view = replace(self.tier, board=tuple((name, 'B') for name in names), item=names[-1],
                       label='判定', result='B', question='あ' * 54 + '？', music=True)
        _, text = paint(desk_artwork.show_card, view)
        for name in names:
            self.assertIn(name, ''.join(text))
        _, note = paint(desk_artwork.listener_note, view)
        self.assertIn(view.question, ''.join(note))
        self.assertNotIn(view.rule, note)
        _, normal = paint(desk_artwork.listener_note, self.tier)
        self.assertIn(self.tier.rule, normal)
        self.assertIn('相談：', ''.join(normal))
        self.assertNotIn(view.question, ''.join(normal))

    def test_verdict_appeal_and_intermission(self):
        _, before = paint(desk_artwork.show_card, self.judge)
        self.assertIn('審議中', before)
        for verdict in ('有罪', '無罪', 'ギリセーフ', '却下'):
            self.assertNotIn(verdict, before)
            case = replace(self.judge, result=verdict, item='ほ' * 79 + '？')
            _, after = paint(desk_artwork.show_card, case)
            self.assertIn(verdict, after)
            self.assertIn(case.item, ''.join(after))
            _, note = paint(desk_artwork.listener_note, case)
            self.assertIn('本人は1回', ''.join(note))
            self.assertIn('控訴：', ''.join(note))
        for label in ('控訴棄却', '逆転判決'):
            _, note = paint(desk_artwork.listener_note, replace(self.judge, label=label, result='無罪'))
            self.assertIn('判決確定', note)
            self.assertNotIn('控訴できます', note)
        waiting = replace(self.judge, label='相談受付中', music=True)
        _, card = paint(desk_artwork.show_card, waiting)
        self.assertIn('受付中', card)
        _, note = paint(desk_artwork.listener_note, waiting)
        self.assertIn('相談：', ''.join(note))

    def test_note_reuse_and_chat_priority(self):
        desk = Overlay(animated=True)
        stage = Stage('Ray', 'まずは、', language='ja', desk_card=self.tier)
        with patch.object(desk_artwork, 'listener_note', wraps=desk_artwork.listener_note) as render:
            first = desk.compose(stage)
            paged = desk.compose(replace(stage, caption='次はおにぎり！'))
            changed = desk.compose(replace(stage, expression='joy'))
            render.assert_called_once_with(self.tier)
        pos = (DESK_X + 25, COLUMN_TOP + 311 + 21 + 198)
        box = (*pos, pos[0] + 460, pos[1] + 166)
        self.assertEqual(first.crop(box), paged.crop(box))
        self.assertEqual(first.crop(box), changed.crop(box))
        self.assertIs(desk._note(stage), self.tier)
        chat = replace(stage, chat=(ChatLine('テスト', 'それは絶対S'),), selected=0)
        self.assertEqual(desk._note(chat)[-1], 'それは絶対S')
        self.assertNotEqual(desk.compose(chat).crop(box), first.crop(box))
        intro = replace(chat, chat=(ChatLine('テスト', '初見です'),))
        self.assertEqual(desk._note(intro)[0], 'はじめまして')
        self.assertEqual(desk._note(replace(stage, host_turn=True))[0], 'いまの対話')
        self.assertEqual(desk.compose(stage).crop(box), first.crop(box))

    def test_board_and_verdict_reach_the_composed_frame(self):
        desk = Overlay(animated=True)
        for card in (self.tier, replace(self.judge, result='有罪')):
            frame = desk.compose(Stage(language='ja', desk_card=card))
            panel = desk_artwork.show_card(card)
            box = (DESK_X + 30, COLUMN_TOP + 30, DESK_X + panel.width - 30, COLUMN_TOP + panel.height - 30)
            crop = panel.crop((30, 30, panel.width - 30, panel.height - 30))
            self.assertEqual(frame.crop(box).convert('RGB'), crop.convert('RGB'))
