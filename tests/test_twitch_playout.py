"""Regression coverage for scheduled turn playout."""
from dataclasses import replace
import io
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
import wave

try:
    import numpy as np
    import av
    import PIL
except ImportError as exc:
    raise unittest.SkipTest("studio extra required") from exc

from ravora.aivis_voice import KanonSpeech
from ravora.comments import Comment
from ravora.conversation import ConversationBridge, MemoryStore, SpeechController
from ravora.input_pipeline import InputPipeline
from ravora.kokoro_voice import KokoroSpeech
from ravora.live_program import LiveProgram
from ravora.live_media import Stage
from ravora.live_overlay import ChatLine, Overlay
from ravora.providers import FixtureReaction, ProviderError
from ravora.ray_character import public_fixture
from ravora.safety import TurnFence
from ravora.settings import ProviderSettings
from ravora.what_if_board import WhatIfBoard, dynamic_header, select_prompt


def _wav_bytes(seconds=0.8, rate=24000):
    buf = io.BytesIO()
    n = int(seconds * rate)
    samples = (np.sin(np.arange(n) * 0.08) * 6000).astype('<i2').tobytes()
    with wave.open(buf, 'wb') as f:
        f.setparams((1, 2, rate, 0, 'NONE', 'not compressed'))
        f.writeframes(samples)
    return buf.getvalue()



class PlayoutTests(unittest.TestCase):
    def test_streaming_voice_counts_for_first_chunk_only_and_requires_writer_ack(self):
        from ravora.live_media import Clip, SILENCE
        from ravora.live_program import ReplyPlayback
        voice = b'\x00\x04' * (len(SILENCE)//2)
        playback = ReplyPlayback()

        def play(index, pcm, *, written=True, tail=b''):
            clip = Clip('Ray', 'Hello', pcm=pcm)
            if index is not None:
                clip.chunk_index = index
            clip.playout_pcm += tail
            playback.start(clip)
            while not clip.done:
                _, frame = clip.take()
                if written:
                    playback.encoded(clip, any(frame))
            playback.finish(clip)

        play(None, voice)
        play(0, SILENCE)
        self.assertIsNone(playback.error())
        play(1, SILENCE, tail=voice)
        self.assertEqual(playback.error(), 'REPLY_AUDIO_SILENT')
        playback = ReplyPlayback()
        play(0, voice, written=False)
        self.assertEqual(playback.error(), 'REPLY_AUDIO_INCOMPLETE')

    def test_viewer_history_requires_written_voice_in_each_sentence(self):
        from support import Reaction, Text
        from ravora.edge_grpc import pcm_wave

        class Voice:
            def __init__(self, levels):
                self.levels = iter(levels)

            def create(self, text, output):
                samples = np.full(4800, next(self.levels), dtype='<i2')
                Path(output).write_bytes(pcm_wave(samples.tobytes(), 48000))
                return dict(duration=.1, source='test')

        for levels, accepted in [((400, 400), True), ((400, 0), False), ((0, 400), False),
                                 ((0, 0), False), ((400, 32), False), ((-33, 33), True)]:
            with self.subTest(levels=levels), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                store = MemoryStore(root/'chat.sqlite3')
                settings = replace(ProviderSettings(), character_enabled=False, memory_enabled=True)
                bridge = ConversationBridge(settings, store, root, TurnFence(), threading.RLock(),
                                            providers=(Text(), Reaction(), Voice(levels)))
                pipe = InputPipeline(settings, store, bridge, [])
                program = LiveProgram(pipe, root, ray_reverb_mix=0, reply_extension=levels == (0, 0))
                comment = Comment('twitch', '42', 'msg', '42', 'Viewer', 'I like tea.', time.time())
                try:
                    self.assertEqual(pipe.inbox.put(comment), 'queued')
                    program.encoded(program.next_frame()[0])
                    bridge.worker.join(3)
                    self.assertEqual([e['index'] for e in bridge.events if e['kind']=='audio'], [0, 1])
                    for _ in range(20):
                        program.encoded(program.next_frame()[0])
                        if program.token is None:
                            break
                    self.assertIsNone(pipe.active_receipt)
                    with store.connect() as db:
                        if not accepted:
                            self.assertEqual(db.execute('SELECT status,reason FROM comment_inbox').fetchone(),
                                             ('cancelled', 'REPLY_AUDIO_SILENT'))
                        self.assertEqual(db.execute('SELECT played FROM conversation_turns').fetchone(), (int(accepted),))
                        self.assertEqual(db.execute('SELECT COUNT(playback_ack_at) FROM utterances').fetchone(),
                                         (2 if accepted else 0,))
                        self.assertEqual(db.execute('SELECT COUNT(*) FROM memory_jobs').fetchone(), (int(accepted),))
                    history = store.history(settings.mode+':'+comment.viewer, verbatim=True)
                    self.assertEqual([text for who, text in history if who == 'model'],
                                     ['Hello there. A second sentence.'] if accepted else [])
                    self.assertEqual(program.completed, int(accepted))
                finally:
                    program.close()

    def test_japanese_three_sentence_mini_talk_is_accepted_not_held(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = MemoryStore(root / 'db.sqlite3')
            settings = replace(ProviderSettings(), mode='cloud', api_enabled=True, memory_enabled=False,
                               character_enabled=True, language='ja-JP')

            class MiniTalkLLM:
                def stream(self, comment, history, **kw):
                    yield public_fixture(
                        'もしキーボードに1個だけ謎キーを足せるなら、何がいいかな？'
                        '私なら言い間違いを取り消すキーがほしいな。'
                        'みんなならどんなキーにする？一言だけでも教えて！'
                    )
                stream.ray_public_output = True

            synthesized = []
            class FakeTTS:
                voice = 'ja-test'
                local = True
                def create(self, text, path, **kw):
                    synthesized.append(text)
                    Path(path).write_bytes(_wav_bytes(1.2))
                    return {'duration': 1.2, 'source': 'fake'}

            controller = SpeechController(settings, store, root, providers=(MiniTalkLLM(), FixtureReaction(), FakeTTS()))
            controller.initiative_audio_limit = 4.5
            controller.initiative_max_sentences = 3
            events = []
            try:
                metrics = controller.run('Ray is introducing a topic about technology.', 'ray-initiative:1',
                                         'turn-mini-1', events.append, threading.Event())
            finally:
                controller.memory_worker.close()
            self.assertEqual(events[-1]['kind'], 'complete')
            self.assertEqual(len(synthesized), 3)
            self.assertNotIn('initiative_hold', metrics)

    def test_dynamic_header_and_overlay_cta_and_what_if_board_render(self):
        ja_morning = dynamic_header('ja', hour_jst=9)
        ja_night = dynamic_header('ja', hour_jst=21)
        en_header = dynamic_header('en', hour_jst=13)
        self.assertNotIn('Late-night chat', ja_morning)
        self.assertNotIn('Late-night chat', en_header)
        self.assertIn('朝雑談', ja_morning)
        self.assertIn('夜の雑談', ja_night)

        board = WhatIfBoard(select_prompt(0))
        self.assertFalse(board.record_viewer_idea('Alice', 'こんにちは！'))
        self.assertFalse(board.record_viewer_idea('Bob', 'Hi'))
        self.assertTrue(board.record_viewer_idea('Alice', 'コーヒーが自動で出てくるキーがほしい'))
        self.assertTrue(board.record_viewer_idea('Ken', 'タイムマシンで10秒だけ戻るキー'))
        snap = board.snapshot('ja')
        self.assertEqual(len(snap['entries']), 2)

        overlay = Overlay(live=True)
        # Idle CTA screen (no chat yet)
        idle_stage = Stage(
            language='ja',
            header_subtitle=ja_night,
            prompt_title=snap['title'],
            prompt_body=snap['prompt'],
            prompt_starters=snap['starters'],
            what_if_entries=(),
        )
        idle_img = overlay.compose(idle_stage)
        self.assertEqual(idle_img.size, (1920, 1080))
        # Active What-If entries + chat screen
        active_stage = Stage(
            speaker='Ray',
            caption='コーヒー自動キー最高だね！朝いちばんに連打しちゃいそう。',
            expression='joy',
            chat=(ChatLine('Alice', 'コーヒーが自動で出てくるキーがほしい'),),
            selected=0,
            replying=True,
            language='ja',
            header_subtitle=ja_night,
            prompt_title=snap['title'],
            prompt_body=snap['prompt'],
            prompt_starters=snap['starters'],
            what_if_entries=snap['entries'],
        )
        active_img = overlay.compose(active_stage)
        self.assertEqual(active_img.size, (1920, 1080))
        # Ensure idle CTA rendered actual bright content in the left chat area (not empty background).
        idle_crop = np.asarray(idle_img.crop((64, 181, 620, 520)))
        self.assertGreater(float(idle_crop.std()), 15.0)

    def test_choice_about_ray_is_distinct_from_viewer_history(self):
        from ravora.viewer_dialogue import asks_ray_preference
        from ravora import twitch_recall
        for text in ('コーヒーと紅茶どっちが好き？','晴れと雪、どちらがすき？','どっち派？'):
            self.assertTrue(asks_ray_preference(text))
        for text in ('僕はコーヒーと紅茶どっちが好き？','前回話した色はどちら？','どちらが早かった？'):
            self.assertFalse(asks_ray_preference(text))
        self.assertTrue(twitch_recall.asks_for_memory('前に話したコーヒーと紅茶、僕はどっちが好き？'))

    def test_studio_uses_current_board_question_only_for_an_opening(self):
        from ravora.ray_character import CharacterOpening
        root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        store=MemoryStore(root/'studio.sqlite3')
        settings=replace(ProviderSettings(),comment_source='developer',character_enabled=True,
                         character_initiative_enabled=True)
        bridge=ConversationBridge(settings,store,root,TurnFence(),threading.RLock())
        pipe=InputPipeline(settings,store,bridge,[])
        board=WhatIfBoard(select_prompt(index=0))
        program=LiveProgram(pipe,root,initiative_language='ja',what_if_board=board)
        self.addCleanup(program.close)
        board.rotate()
        with patch.object(pipe,'_take_followup',return_value=CharacterOpening('games','old premise')):
            turn=pipe.next(allow_host_input=True)
        self.assertTrue(turn['available'])
        _,opening=pipe.followup_claim
        self.assertEqual(opening.topic,board.snapshot('ja')['category'])
        self.assertEqual(opening.board_question,board.snapshot('ja')['prompt'])
        self.assertEqual(opening.angle,'')
        self.assertIn(opening.topic,turn['comment']['comment'])

    def test_cloud_fallback_reserves_and_records_the_actual_voice_before_dispatch(self):
        from support import Reaction, Speech
        class OneLine:
            def stream(self, *_):
                yield 'Hello!'
        for factory in (KanonSpeech,KokoroSpeech):
            for limit in (5,6):
                with self.subTest(factory=factory,limit=limit), tempfile.TemporaryDirectory() as tmp:
                    root=Path(tmp)
                    settings=replace(ProviderSettings(),mode='cloud',api_enabled=True,monthly_reply_llm_usd=0,
                                     monthly_tts_chars=limit,memory_enabled=False,character_enabled=False)
                    store=MemoryStore(root/'db.sqlite3')
                    primary=factory(settings)
                    backup=Speech()
                    backup.voice='cloud-fixture'
                    primary.fallback_voice=backup
                    fault=Mock(side_effect=ProviderError('LOCAL_TTS_HTTP_503'))
                    if factory is KanonSpeech:
                        primary._post=fault
                    else:
                        primary._pcm=fault
                    ctl=SpeechController(settings,store,root,providers=(OneLine(),Reaction(),primary))
                    try:
                        ctl.run('Hello','viewer','test',lambda e:None,threading.Event())
                    finally:
                        ctl.memory_worker.close()
                    with store.connect() as db:
                        calls=db.execute("SELECT model,mode,attempted,status FROM api_usage WHERE provider='tts' ORDER BY rowid").fetchall()
                        reservations=db.execute("SELECT characters,status FROM speech_usage").fetchall()
                    self.assertEqual(calls[0],(primary.voice,'local',1,'failed'))
                    self.assertEqual(calls[1],(backup.voice,'cloud',int(limit==6),'accepted' if limit==6 else 'failed'))
                    self.assertEqual(backup.calls,['Hello!'] if limit==6 else [])
                    self.assertEqual(reservations,[(6,'completed')] if limit==6 else [])
