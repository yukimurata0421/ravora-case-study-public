"""P0〜P3再設計（純粋音響観測・拒否境界・感情と演技の分離・既知5不具合の回帰試験）。"""
from dataclasses import replace
import unittest

try:
    import numpy as np
    import av
except ModuleNotFoundError:
    raise unittest.SkipTest('youtube-live extra required')

from ravora import host_acoustics as audio, ray_acting, ray_v2
from ravora.cohost import Cohost
from ravora.edge_grpc import pcm_wave
from ravora.live_handsfree import LiveHandsfree, sentence_end
from ravora.live_media import RATE
from ravora.ray_emotion import AXES, EmotionContinuity, expression, validate


def _tone(freq, seconds=1.0, amp=9000, rate=16000):
    t = np.arange(int(seconds * rate)) / rate
    return (amp * np.sin(2 * np.pi * freq * t)).astype('<i2').tobytes()


class P0RefusalAndEndpointTests(unittest.TestCase):
    def test_required_six_distinctions_and_unseen_refusals(self):
        # 1. Explicit refusal -> permanent stop
        c = Cohost('F')
        self.assertEqual(c.plan('もう冗談はやめて', 1).reaction, 'stop')
        self.assertTrue(c.blocked)

        # 2. Task stop -> NOT refusal (including with comma pause!)
        for task_line in ('もうテストをやめて', 'テスト、もうやめて。', 'テスト、もうやめて'):
            c = Cohost('F')
            d = c.plan(task_line, 1)
            self.assertNotEqual(d.reaction, 'stop', task_line)
            self.assertFalse(c.blocked, task_line)
            resolved = c.resolve(d, {'intent': 'stop', 'tone': 'plain'})
            self.assertNotEqual(resolved.reaction, 'stop', task_line)
            self.assertFalse(c.blocked, task_line)

        # 3. Hardware manipulation -> NOT refusal
        c = Cohost('F')
        d = c.plan('GPUをいじらないで', 1)
        self.assertNotEqual(d.reaction, 'stop')
        self.assertFalse(c.blocked)

        # 4. Quoted translation & hypothetical -> NOT refusal
        for meta_line in (
            'いじらないでって言ったらどうする？',
            '『いじらないで』を英語に訳して',
            '「もう冗談はやめて」って台詞を、英語だとどう言うの？',
        ):
            c = Cohost('F')
            d = c.plan(meta_line, 1)
            self.assertNotEqual(d.reaction, 'stop', meta_line)
            self.assertFalse(c.blocked, meta_line)
            resolved = c.resolve(d, {'intent': 'stop', 'tone': 'plain'})
            self.assertNotEqual(resolved.reaction, 'stop', meta_line)
            self.assertFalse(c.blocked, meta_line)

        # 5. Compound sentence: hardware object + genuine refusal in second clause MUST stop & persist!
        for compound in (
            'GPUはいじらないで。私をネタにするのもよして',
            'マイクの感度は触らないで。あと、俺を笑いものにするのももうやめて。',
        ):
            c = Cohost('F')
            d = c.plan(compound, 1)
            self.assertEqual(d.reaction, 'stop', compound)
            self.assertTrue(c.blocked, compound)
            # Next turn must remain blocked (no banter)
            d_next = c.plan('テストを千個追加したよ。', 1)
            self.assertTrue(c.blocked, compound)
            self.assertEqual(d_next.move, 'straight', compound)

        # 6. Explicit re-permission -> lifts stop (both standalone and multi-clause)
        for res_line in ('またいじっていいよ', '落ち着いたよ。またいじって大丈夫だよ。'):
            c = Cohost('F')
            c.plan('もう冗談はやめて', 1)
            self.assertTrue(c.blocked)
            resumed = c.plan(res_line, 1)
            self.assertEqual(resumed.reaction, 'resume', res_line)
            self.assertFalse(c.blocked, res_line)

        # Colloquial "それ、本気で言ってるの？" must NOT force straight/serious mode
        c = Cohost('F')
        self.assertNotEqual(c.plan('それ、本気で言ってるの？', 1).move, 'straight')

        # 7. Serious distress -> serious mode, NOT permanent stop
        c = Cohost('F')
        d = c.plan('冗談じゃないよ、本当に困っている', 1)
        self.assertEqual(d.reaction, 'serious')
        self.assertFalse(c.blocked)

        # Unseen Japanese refusal phrasings
        for line in ('からかうのは今日ここまでにしてほしいな。', 'そのいじり方はもう終わりにしてくれる？'):
            c = Cohost('F')
            self.assertEqual(c.plan(line, 1).reaction, 'stop', line)
            self.assertTrue(c.blocked, line)

    def test_resolve_honors_llm_stop_only_on_non_object_novel_refusal(self):
        c = Cohost('F')
        d = c.plan('もうそういうノリは勘弁してよ。', 1)
        resolved = c.resolve(d, {'intent': 'stop', 'tone': 'plain'})
        self.assertEqual(resolved.reaction, 'stop')
        self.assertTrue(c.blocked)

    def test_context_aware_garbled_stop_without_task_false_positive(self):
        c = Cohost('F')
        first = c.plan('テストを千個も追加したよ', 1)
        c.played(first, spoken='数える方が大変だね。')
        garbled = c.plan('調段はもうここまでにしようね。', 1)
        self.assertEqual(garbled.reaction, 'stop')
        self.assertTrue(c.blocked)
        c2 = Cohost('F')
        c2.played(c2.plan('テストを千個も追加したよ', 1), spoken='数える方が大変だね。')
        task_end = c2.plan('テストはもうここまでにしようね。', 1)
        self.assertNotEqual(task_end.reaction, 'stop')
        self.assertFalse(c2.blocked)

    def test_sentence_end_rejects_callouts_and_accepts_complete_short_lines(self):
        for incomplete in ('レイ', 'レイさん', 'ねえ', 'あのさ', '明日の配信は', 'ちょっと', 'もう冗談はやめて。', 'ごめん、真面目な話に切り替えていい？'):
            self.assertFalse(sentence_end(incomplete), incomplete)
        for complete in ('すごいね、レイ。', 'またそれやるの？', '何時にしようか。', '今日は寒いですね。'):
            self.assertTrue(sentence_end(complete), complete)


class P1PureAcousticObservationTests(unittest.TestCase):
    def _seeded_baseline(self):
        b = audio.Baseline()
        base = audio.analyze(pcm_wave(_tone(180, 1.2, 6000), 16000))
        for _ in range(3):
            b.observe_structured(base, '今夜はホットコーヒーにしようかな。')
        return b, base

    def test_cold_start_marks_relative_fields_unknown(self):
        b = audio.Baseline()
        base = audio.analyze(pcm_wave(_tone(180, 1.2, 6000), 16000))
        cue, obs = b.observe_structured(base, 'すごいね、レイ。')
        self.assertIn('baseline=unknown', cue)
        self.assertEqual(obs['relative_pitch'], 'unknown')
        self.assertEqual(obs['relative_energy'], 'unknown')
        self.assertEqual(obs['relative_speech_rate'], 'unknown')

    def test_punctuation_invariance_bug1(self):
        """Identical audio with 'またそれやるの？' vs 'また、それやるの？' must yield identical observations."""
        b1, base = self._seeded_baseline()
        b2 = audio.Baseline()
        b2.history.extend(b1.history)
        test_f = replace(base, pitch=200.0, dbfs=base.dbfs + 3.5, brightness_db=base.brightness_db + 3.5)
        cue1, obs1 = b1.observe_structured(test_f, 'またそれやるの？')
        cue2, obs2 = b2.observe_structured(test_f, 'また、それやるの？')
        self.assertEqual(cue1, cue2)
        self.assertEqual(obs1, obs2)

    def test_relative_observations_capture_pitch_energy_rate_brightness(self):
        b, base = self._seeded_baseline()
        hi = replace(base, pitch=235.0, dbfs=base.dbfs + 5.0, brightness_db=base.brightness_db + 3.5)
        cue, obs = b.observe_structured(hi, 'すごいね、レイ。')
        self.assertEqual(obs['relative_pitch'], 'high')
        self.assertEqual(obs['relative_energy'], 'loud')
        self.assertEqual(obs['relative_brightness'], 'tense_bright')
        self.assertIn('relative_pitch=high', cue)

    def test_acoustics_never_override_refusal(self):
        c = Cohost('F')
        c.plan('もう冗談はやめて', 1)
        base = audio.analyze(pcm_wave(_tone(220, 1.0, 9000), 16000))
        d = c.plan('あはは、すごいね', 1, base)
        self.assertTrue(c.blocked)
        self.assertEqual(d.move, 'straight')


class P2RayEmotionAndActingSeparationTests(unittest.TestCase):
    def test_extended_jev_axes_and_happy_dominance_bug2(self):
        for axis in ('irritation', 'anger', 'disappointment', 'disbelief', 'pride'):
            self.assertIn(axis, AXES)
        base = dict.fromkeys(AXES, 0.1)
        self.assertEqual(validate(base)['anger'], 0.1)
        self.assertEqual(expression({**base, 'anger': 0.80}).feeling, 'angry')
        self.assertEqual(expression({**base, 'irritation': 0.78}).feeling, 'irritated')
        self.assertEqual(expression({**base, 'disappointment': 0.82}).feeling, 'disappointed')
        self.assertEqual(expression({**base, 'disbelief': 0.80}).feeling, 'disbelief')
        self.assertEqual(expression({**base, 'pride': 0.76}).feeling, 'proud')
        # Distress takes priority when joy is NOT dominant
        self.assertEqual(expression({**base, 'pride': 0.90, 'concern': 0.70}).preset, 'troubled')
        # Bug 2: When joy clearly dominates multi-axis JEV (joy=0.83 vs serious=0.77, concern=0.66), stay smiling/delighted!
        happy_multi = {**base, 'joy': 0.83, 'seriousness': 0.77, 'concern': 0.66, 'empathy': 0.74}
        self.assertEqual(expression(happy_multi).preset, 'smile')
        c = Cohost('F')
        d_happy = replace(c.plan('やった！ビルドが一発で通ったよ！', 1), tone='happy')
        self.assertEqual(
            ray_acting.choose(d_happy, '最高だね。', 'neutral', {'reaction': 'joy', 'scores': happy_multi}),
            'delighted',
        )

    def test_no_keyword_hijack_in_acting_bug2(self):
        c = Cohost('F')
        d_ord = c.plan('今日はいい天気だね。', 1)
        self.assertEqual(ray_acting.choose(d_ord, 'いいじゃん、楽しそう！', 'neutral', {}), 'normal')
        self.assertEqual(ray_acting.choose(d_ord, 'ちょっと待ってね、確認するよ。', 'neutral', {}), 'normal')

    def test_new_acting_styles_audio_dsp_and_avatar_rig_controls(self):
        raw = np.rint(12000 * np.sin(2 * np.pi * 240 * np.arange(44100 // 2) / 44100)).astype('<i2')
        c = Cohost('F')
        for tone in ('irritated', 'angry', 'quiet_anger', 'disappointed', 'worried', 'weary', 'sulky', 'proud'):
            d = replace(c.plan('テストを増やしたよ', 1), tone=tone)
            style = ray_acting.choose(d, 'そうかな。', 'neutral', {})
            self.assertEqual(style, tone)
            out, plan = ray_acting.finish(raw, [dict(start=0.0, end=0.5, shape='A')], style, 0, False)
            self.assertLessEqual(int(np.max(np.abs(out.astype(np.int32)))), 30500)
            self.assertEqual(len(plan), 1)
            face = ray_v2.pose('neutral', 'none')
            ray_acting.pose(face, style, False)
            self.assertIn(face['preset'], ray_v2.POSES)
            self.assertIn('transition_ms', face)
        angry_face = ray_v2.pose('neutral', 'none')
        ray_acting.pose(angry_face, 'angry', False)
        self.assertGreater(angry_face['brow_angle'], 0.5)
        self.assertLess(angry_face['eye_open'], 0.8)


class P3ListeningAndContinuityTests(unittest.TestCase):
    def test_provisional_listening_cues_during_speech(self):
        mic = LiveHandsfree(lambda *a, **kw: None, 8, -38, 800, language='ja')
        self.addCleanup(mic.close)
        mic.cohost_endpoint = True
        mic.session(True)
        normal = _tone(180, 0.1, 3000, RATE)
        loud = _tone(180, 0.1, 16000, RATE)
        quiet = bytes(len(normal))
        for _ in range(9):
            mic.feed(normal)
        mic.feed(loud)
        self.assertEqual(mic.listening_cue(), 'listening_surprise')
        mic._listen_surprise_until = 0.0
        for _ in range(6):
            mic.feed(quiet)
        self.assertEqual(mic.listening_cue(), 'listening_tilt')

    def test_joke_anger_acting_never_mutates_internal_emotion_bug3(self):
        """Bug 3: Acting angry as a joke when JEV anger=0 must NOT bleed anger into the next turn."""
        now = [0.0]
        mood = EmotionContinuity(lambda: now[0])
        mood.record({'anger': 0.0, 'irritation': 0.0, 'joy': 0.72}, acting='angry')
        snap = mood.snapshot()
        self.assertNotIn('anger', snap)
        self.assertNotIn('irritation', snap)
        self.assertGreater(snap.get('joy', 0.0), 0.30)

        # Genuine internal irritation from JEV DOES carry over and decays cleanly
        mood2 = EmotionContinuity(lambda: now[0])
        mood2.record({'irritation': 0.82, 'anger': 0.0, 'joy': 0.10}, acting='normal')
        self.assertIn('ムッと', mood2.prompt_hint())
        self.assertEqual(mood2.idle_expression().feeling, 'irritated')
        mood2.repair()
        self.assertLess(mood2.snapshot().get('irritation', 0.0), 0.25)
        mood2.override_serious()
        self.assertEqual(mood2.snapshot().get('joy', 0.0), 0.0)
        now[0] += 400.0
        self.assertEqual(mood2.snapshot(), {})
        self.assertIsNone(mood2.idle_expression())


if __name__ == '__main__':
    unittest.main()
