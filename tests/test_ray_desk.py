"""The encoder and local preview share one desk. All text here is fixture data."""
from importlib.util import find_spec
from unittest import SkipTest
if any(find_spec(dep) is None for dep in ('av', 'numpy', 'PIL', 'websocket')):
    raise SkipTest('Install the youtube-live extras for media tests.')

from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw

from ravora.live_media import Clip, OnAirTopic, Scene, SILENCE, Stage
from ravora.live_overlay import AMBER, BLUE, SAGE, CARD_HEIGHT, COLUMN_TOP, ChatLine, Overlay
from ravora.twitch_schedule import Slot


class DeskTests(unittest.TestCase):
    def setUp(self):
        self.desk = Overlay(live=True, animated=True, hours='19:00–21:00')
        self.news = OnAirTopic('記事の見出し', '配信元', '', '', '', '', 'discussion', 1, 0,
                               'きっかけ', '', 'google_news', 'view')
        self.base = Stage('Ray', 'さっきの星座の話だね。', language='ja', current_topic=self.news,
                          replying=True, chat=(ChatLine('kenji_t', '星のクイズを覚えてる？'),))

    def paint(self, stage):
        with patch.object(ImageDraw.ImageDraw, 'text', autospec=True, side_effect=ImageDraw.ImageDraw.text) as out:
            self.desk.compose(stage)
        text = '\n'.join(call.args[2] for call in out.call_args_list)
        self.assertNotIn('OBSERVER GLASS', text)
        self.assertNotIn('SQLite', text)
        self.assertNotIn('JEV', text)
        return text

    def test_article_sections_preserve_program_phase(self):
        article = SimpleNamespace(edition=self.news, discovery='google_news')
        for check, label in [('ja-news/report/a', '記事を読む'), ('ja-news/view/a', '記事の感想'),
                             ('ja-trend/question/3', 'レイの疑問')]:
            topic = OnAirTopic.from_article(article, 'discussion', 1, 0, check=check)
            self.assertEqual(topic.phase, 'discussion')
            stage = replace(self.base, current_topic=topic)
            self.assertEqual(self.desk._reply(stage), (label, AMBER))
            text = self.paint(stage)
            for item in ("RAY'S DESK", '19:00–21:00 LIVE', 'JA', 'Google News RSS', '読む', '疑問', label):
                self.assertIn(item, text)
            self.assertNotIn('RAYの好きなこと', text)

    def test_only_selected_recall_lights_the_note_and_names_the_target(self):
        reply = replace(self.base, selected=0, mood=(.78, .50, .14))
        self.assertNotIn('思い出したこと', self.paint(reply))
        recall = replace(reply, recalled=True)
        self.assertEqual(self.desk._reply(recall), ('kenji_t', BLUE))
        text = self.paint(recall)
        self.assertIn('思い出したこと', text)
        self.assertIn('嬉しい！', text)
        self.assertNotIn('からかい', text)
        self.assertNotIn('RAYの好きなこと', text)
        self.assertEqual(self.desk._note(recall)[-1], recall.caption)
        cleared = self.paint(replace(recall, selected=-1, chat=(), caption=''))
        self.assertNotIn('思い出したこと', cleared)
        self.assertNotIn('kenji_t', cleared)

    def test_spoken_pose_updates_the_desk_independently_of_recall(self):
        from ravora.ray_emotion import AXES, expression
        from ravora.ray_v2 import controls
        replying = replace(self.base, selected=0, recalled=True, expression='joy')
        score = dict.fromkeys(AXES, .12)
        calm = replace(replying, emotion=expression(score))
        self.assertIn('落ち着いてる', self.paint(calm))
        self.assertIn('じっくり聞く', self.paint(replace(calm, speaker='', caption='')))
        for axis, label, preset in [('seriousness', '真剣', 'neutral'), ('curiosity', 'もっと知りたい', 'allure'),
                                    ('empathy', '寄り添いたい', 'troubled'), ('embarrassment', 'ちょっと照れる', 'shy')]:
            stage = replace(replying, emotion=expression({**score, axis:.87}))
            text = self.paint(stage)
            self.assertIn(label, text)
            self.assertNotIn('嬉しい！', text)
            self.assertIn('思い出したこと', text)
            self.assertEqual(controls(stage, None)[0]['preset'], preset)

    def test_host_interrupt_and_wait_are_transient(self):
        waiting = replace(self.base, host_turn=True, host_caption='どっちだと思う？', thinking=True,
                          caption='', speaker='', previous='古い字幕', replying=False)
        text = self.paint(waiting)
        for line in ('ホスト参加中', 'ホストと対話中', '考え中…', 'どっちだと思う？'):
            self.assertIn(line, text)
        self.assertNotIn('古い字幕', text)
        self.assertNotIn('記事の見出し', text)
        self.assertEqual(self.desk._reply(waiting)[1], SAGE)
        self.assertNotIn('考え中…', self.paint(replace(waiting, speaker='Ray', thinking=False, caption='右かな。')))
        self.assertNotIn('ホスト参加中', self.paint(self.base))

    def test_host_interruption_has_one_active_badge_and_clears_old_caption(self):
        active = replace(self.base, selected=0, recalled=True, host_speaking=True)
        rows = self.paint(active)
        self.assertEqual(rows.count('発話中'), 1)
        self.assertNotIn('思い出したこと', rows)
        self.assertNotIn('古い字幕', self.paint(replace(active, speaker='', caption='', previous='古い字幕')))

    def test_caption_refresh_updates_the_note_while_reusing_the_headline(self):
        stage = replace(self.base, selected=0, recalled=True)
        with patch('ravora.live_overlay.time.time', return_value=1797069600), \
             patch.object(self.desk, '_desk', wraps=self.desk._desk) as redraw:
            self.desk.compose(stage)
            next_page = replace(stage, caption='前に話したクイズだね。今日は数字かな？')
            self.desk.compose(next_page)
            self.assertEqual(self.desk._note(next_page)[-1], '前に話したクイズだね。')
            self.assertEqual(redraw.call_count, 1)
            self.assertEqual(self.desk.compose(next_page).tobytes(),
                             Overlay(live=True, animated=True, hours=self.desk.hours).compose(next_page).tobytes())

    def test_welcome_requires_the_active_message_and_ends_with_it(self):
        for message in ('初見です！', 'はじめまして', '自己紹介して', 'First time here!'):
            stage = replace(self.base, chat=(*self.base.chat, ChatLine('new', message)))
            self.assertNotIn('RAYの好きなこと', self.paint(replace(stage, selected=0)))
            self.assertIn('RAYの好きなこと', self.paint(replace(stage, selected=1)))
            self.assertNotIn('RAYの好きなこと', self.paint(stage))

    def test_rig_cannot_cover_cards_or_subtitles_and_long_pages_clear_the_desk(self):
        image = Image.new('RGB', (1080, 1080), 'red')
        clip = Clip('Ray', '長い発言も字幕を隠さずに表示する。' * 20, pcm=SILENCE*120)
        self.assertGreater(len(clip.pages), 1)
        for page in clip.pages:
            stage = replace(self.base, chat=(ChatLine('new', '初見です！'),), selected=0,
                            caption=page, caption_font=clip.caption_font)
            base = self.desk.compose(stage)
            frame = self.desk.compose(stage, image)
            self.assertEqual(frame.getpixel((400, 430)), (255, 0, 0))
            self.assertEqual(frame.crop((807,0,1920,850)).tobytes(), base.crop((807,0,1920,850)).tobytes())
            self.assertLess(COLUMN_TOP+self.desk._what_if_card(stage).height+21+CARD_HEIGHT,
                            1050-self.desk._panel.height)

    def test_video_clock_drives_thinking_even_without_new_avatar_frames(self):
        scene = Scene(live=True, animated=True, slot=Slot(1797069600, 'ja-19'))
        self.assertEqual(scene.overlay.hours, '19:00–21:00')
        waiting = Stage(language='ja', thinking=True, host_turn=True)
        scene.render(waiting)
        first = scene.image.crop((1760,930,1850,980))
        rev, jpeg = scene.preview()
        self.assertTrue(jpeg)
        scene.render(waiting)
        self.assertGreater(scene.revision, rev)
        self.assertNotEqual(first.tobytes(), scene.image.crop((1760,930,1850,980)).tobytes())
        quiet = scene.overlay.compose(self.base)
        speaking = scene.overlay.compose(replace(self.base, voice=.8))
        self.assertNotEqual(quiet.crop((1760,930,1850,980)).tobytes(), speaking.crop((1760,930,1850,980)).tobytes())
        self.assertEqual(quiet.crop((807,0,1920,850)).tobytes(), speaking.crop((807,0,1920,850)).tobytes())
