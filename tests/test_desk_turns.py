"""Japanese news playout, at the encoder sample boundary."""
from importlib.util import find_spec
from unittest import SkipTest
if any(find_spec(dep) is None for dep in ('av', 'numpy', 'PIL', 'websocket')):
    raise SkipTest('Install the youtube-live extras for media tests.')

from collections import deque
from dataclasses import replace
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import Mock
import threading

from ravora.conversation import ConversationBridge, host_greeting_reply
from ravora.conversation_series import ConversationSeries, SeriesOpening
from ravora.japanese_news_desk import approved_notes
from ravora.live_media import Clip, FPS, SILENCE, OnAirTopic, Stage
from ravora.live_overlay import Overlay
from ravora.live_program import LiveProgram
from ravora.on_air_thread import OnAirThread
from ravora.ray_v2 import controls
from ravora.safety import TurnFence
from ravora.speech_priority import SpeechPriority


class DeskNotes(TestCase):
    def test_only_approved_distinct_notes(self):
        speech = '初めて挑戦するときは練習する？'
        notes = ['練習派と実戦派', '初めて挑戦するときは練習する', '２回目の選択', '行き先はhttps://x',
                 '初めて 挑戦するときは練習する！', None, '審査前の言葉']
        rows = [dict(speech=speech, note=note) for note in notes]
        self.assertEqual(approved_notes(rows, list(range(7)), dict(notes=list(range(6)))), {0: notes[0]})
        for bad in (None, 'note', [True], [1], [-1]):
            self.assertEqual(approved_notes(rows, [0], dict(notes=bad)), {})

    def test_short_story_replays_reviewed_notes_from_bank_without_new_calls(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from test_japanese_news_bank import DRAFT, REVIEW, Bank, article, paragraphs
        draft = dict(lines=[dict(row, note=note) for row, note in
                            zip(DRAFT['lines'], ('運行開始の曜日', '通勤と買い物の違い'))])
        model = Mock(side_effect=[draft, dict(REVIEW, notes=[1])])
        with TemporaryDirectory() as tmp:
            bank = Bank(Path(tmp) / 'bank.sqlite3')
            for _ in range(2):
                lines = [line for chapter in paragraphs(article(), model, bank) for line in chapter]
                self.assertEqual([line.desk_note for line in lines], ['', '通勤と買い物の違い'])
                self.assertEqual([line.text for line in lines], [row['speech'] for row in draft['lines']])
        self.assertEqual(model.call_count, 2)

    def test_missing_and_duplicate_notes_clear_the_last_render(self):
        desk = Overlay(live=True, animated=True)
        topic = OnAirTopic('話題', '配信元', '', '', '', '', 'discussion', 1, 0, '', '',
                           section='question', desk_note='攻める派と守る派')
        stage = Stage('Ray', 'どっちが好き？', current_topic=topic, language='ja')
        self.assertEqual(desk._note(stage), ('レイの疑問','みんなへ','',topic.desk_note))
        desk.compose(stage)
        cached = desk._desk_key
        blank = replace(stage, current_topic=replace(topic, desk_note=''))
        self.assertIsNone(desk._note(blank))
        desk.compose(blank)
        self.assertNotEqual(cached, desk._desk_key)
        self.assertIsNone(desk._note(replace(stage, caption='攻める派と守る派？')))
        self.assertIsNone(desk._note(replace(stage, previous='攻める派と守る派。')))

    def test_glance_changes_gaze_without_faking_a_reply(self):
        stage = Stage('Ray', 'ニュース', language='ja')
        active = replace(stage, chat_glance=True)
        self.assertGreater(controls(active, None)[0]['look_x'], controls(stage, None)[0]['look_x'])
        self.assertFalse(active.replying)

    def test_mic_greeting_does_not_echo(self):
        self.assertEqual(host_greeting_reply('今日もよろしくね。', '今日もよろしくね！まずは一緒に。'),
                         'こちらこそ！まずは一緒に。')
        self.assertEqual(host_greeting_reply('今日もよろしくね', '今日もよろしくね。'), 'こちらこそ！')
        self.assertEqual(host_greeting_reply('「こんにちは」と言って', 'こんにちは！'), 'こんにちは！')
        self.assertEqual(host_greeting_reply('こんにちは。', 'こんにちはの意味は？'), 'こんにちはの意味は？')


class NewsHandoff(TestCase):
    def setUp(self):
        self.floor = SpeechPriority()
        self.fence = TurnFence()
        self.token = self.fence.begin('reply')
        self.events = []
        bridge = NS(cancel_event=threading.Event(), fence=self.fence, poll=lambda _: dict(events=self.events))
        self.pending = NS(prefix=None, bridge=bridge, discarded=False, token=self.token, comment=dict(receipt='r'))
        inbox = NS(playable=lambda r:r=='r', human_waiting=lambda:False)
        self.p = NS(what_if_board=None, token=dict(turn_id='news'), last_signal=(1, 2), prefix=None,
                    clip=Clip('Ray','ニュース',pcm=b'\x00\x40' * (len(SILENCE)*FPS)), prefetch=True,
                    _prefetch_viewer=Mock(), reading_beat=True, initiative_language='ja',
                    pipeline=NS(prepared=self.pending, inbox=inbox),
                    _host_interrupt=lambda:False, _quiet_for_followup=lambda **kwargs:True,
                    bridge=NS(cancel_event=threading.Event()))

    def test_waits_for_audio_then_fades_exactly_two_frames(self):
        self.assertFalse(self.floor.yield_initiative(self.p, True))
        self.p._prefetch_viewer.assert_called_once_with(sentence_end=True)
        clip = self.p.clip
        self.assertEqual(clip.playout_pcm, clip.pcm)
        self.events.append(dict(kind='audio',token=self.token))
        self.assertFalse(self.floor.yield_initiative(self.p, False))
        self.assertEqual(len(clip.playout_pcm), 2*len(SILENCE))
        self.assertEqual(clip.playout_pcm[:2], clip.pcm[:2])
        clip.take()
        self.assertFalse(self.floor.yield_initiative(self.p, False))
        self.assertEqual(clip.take()[1][-2:], b'\0\0')
        self.assertTrue(clip.done)
        self.p.clip = None
        self.assertTrue(self.floor.yield_initiative(self.p, False))

    def test_one_second_inclusive_is_never_cut(self):
        clip = self.p.clip
        clip.position = len(SILENCE)*FPS
        self.events.append(dict(kind='audio',token=self.token))
        self.assertFalse(self.floor.yield_initiative(self.p, True))
        self.assertEqual(clip.playout_pcm, clip.pcm)
        self.p.clip = None
        self.assertTrue(self.floor.yield_initiative(self.p, False))

    def test_no_next_chunk_even_if_reply_is_still_being_synthesized(self):
        self.assertFalse(self.floor.yield_initiative(self.p, True))
        self.assertEqual(self.floor.waiting_turn, 'news')
        self.p.clip = None
        self.assertTrue(self.floor.yield_initiative(self.p, False))

    def test_stale_or_deleted_reply_cannot_force_fade(self):
        self.events.append(dict(kind='audio',token=dict(self.token, generation=0)))
        self.assertFalse(self.floor.yield_initiative(self.p, True))
        self.assertIsNone(self.floor.fading_turn)
        self.pending.discarded = True
        self.events.append(dict(kind='audio',token=self.token))
        self.assertFalse(self.floor.yield_initiative(self.p, False))
        self.assertEqual(self.p.clip.pcm, self.p.clip.playout_pcm)
        self.p.clip = None
        self.assertFalse(self.floor.yield_initiative(self.p, False))

    def test_stale_and_duplicate_audio_cannot_claim_same_index(self):
        bridge = ConversationBridge.__new__(ConversationBridge)
        bridge._init_playout(self.fence, threading.RLock())
        bridge.controller = NS(store=Mock())
        bridge.token = self.token
        bridge.events.append(dict(kind='audio', token=dict(self.token, generation=0), index=0))
        self.assertFalse(bridge.claim(self.token, 0))
        bridge.events.append(dict(kind='audio', token=self.token, index=0))
        p = NS(bridge=bridge, cursor=0, token=self.token, audio=deque(), viewer_receipt=None,
               playout_generation=4)
        LiveProgram._events(p)
        self.assertEqual([event['playout_generation'] for event in p.audio], [4])
        self.assertTrue(bridge.claim(self.token, 0))
        self.assertFalse(bridge.claim(self.token, 0))
        bridge.controller.store.chunk_claimed.assert_called_once_with('reply',0)

    def test_resume_skips_acknowledged_chunks_and_keeps_story_context(self):
        beat = SeriesOpening('learning', lines=('練習した。','試合に出た。'), clips=('a','b'),
                             article_url='story', article_index=0, article_citation={'check':'ja-news/report/1'})
        series = NS(lock=threading.Condition(), active=beat, ready=deque(), read_index=0,
                    reading=NS(article=NS(edition=NS(url='story'))), reading_current=lambda _:True)
        ConversationSeries.interrupt(series, keep_reading=True, completed_chunks=1)
        rest = series.ready.popleft()
        self.assertEqual((rest.lines, rest.clips), (('試合に出た。',), ('b',)))
        thread = OnAirThread()
        thread.article(rest, 123)
        self.assertEqual(thread.lines[-1][-1], '練習した。試合に出た。')
