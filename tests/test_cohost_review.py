import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import wave
try:
    import numpy as np
    import av
except ModuleNotFoundError:
    raise unittest.SkipTest('youtube-live extra required')

from scripts.cohost_review import evaluate, recorded_frames
from ravora.cohost import Cohost, PERSONAL
from ravora.live_handsfree import LiveHandsfree, Preview
from ravora.live_media import SAMPLES, RATE
from ravora.ray_v2 import controls


class ReviewTests(unittest.TestCase):
    def test_performance_request_is_neither_banter_consent_nor_a_fixed_voice(self):
        from ravora import ray_acting
        c = Cohost('F')
        request = '魔法使いの役で一言返してみて。'
        d = c.plan(request,1)
        self.assertEqual(d.move,'perform')
        self.assertTrue(d.quarantine)
        self.assertFalse(d.bit)
        for spelling in ('ふり','フリ','振り'):
            self.assertEqual(c.plan('本気の'+spelling+'で怒って。',1).move,'perform')
        self.assertEqual(Cohost('F').plan('本気で困ってる。怒った演技はやめて。',1).move,'straight')
        for tone in ('proud','angry','shy'):
            cue = c.resolve(d,dict(intent='act',attitude='playful',feeling='joy',goal='answer',tone=tone))
            self.assertEqual(ray_acting.choose(cue),tone)
        mistaken = c.resolve(c.plan('この台詞を読んで。',1),
                             dict(intent='act',attitude='serious',feeling='anger',goal='challenge',tone='angry'))
        self.assertEqual(ray_acting.choose(mistaken),'angry')
        c.played(mistaken,spoken='それは許さないよ。',acting='angry',jev_scores={'anger':.99})
        self.assertFalse(c.mood.snapshot())
        self.assertFalse(c.bits)
        self.assertFalse(c.plan('次はどうする？',1).mood_hint)
        self.assertNotEqual(c.plan('怒った演技はしないで。',1).move,'perform')
        c.stop()
        self.assertEqual(c.plan(request,1).move,'straight')

    def test_quarantined_choice_only_for_immediate_follow_up(self):
        time = [0.]
        c = Cohost('F',clock=lambda:time[0])
        d = c.resolve(c.plan('冬なら雪と氷、どっちが好き？', 1),
                      dict(intent='play', attitude='sincere', feeling='joy', goal='answer', tone='quip'))
        self.assertTrue(d.quarantine)
        self.assertFalse(c.plan('どうしてそっち？',1).previous)
        def ack(**kwargs):
            c.played(d,first_line='雪だね。',spoken='かき氷にしちゃうよ。',**kwargs)
        ack(guarded=True)
        self.assertFalse(c.plan('どうしてそっち？',1).previous)
        ack()
        self.assertFalse(c.plan('話を変えよう。',1).previous)
        follow = c.plan('最初に選んだ方の理由は？',1)
        self.assertEqual(follow.previous,'雪だね。')
        self.assertTrue(follow.quarantine)
        c.played(follow,spoken='白いから。')
        self.assertFalse(c.plan('その理由は？',1).previous)
        ack()
        time[0] += 31
        self.assertFalse(c.plan('その理由は？',1).previous)
        ack()
        self.assertFalse(c.plan('その理由は？',2).previous)
        ack()
        c.stop()
        self.assertFalse(c.recent_answer)

    def test_preview_waits_for_second_clause(self):
        mic = LiveHandsfree(None, 8, -38, 800, language='ja')
        mic._arm()
        for text in ('検証を追加しちゃった。','真面目な話だよ。'):
            mic.candidate = Preview(result={'text': text})
            mic.clean_bytes = round(.40 * RATE * 2)
            self.assertFalse(mic._complete())
            mic.clean_bytes = round(.50 * RATE * 2)
            self.assertTrue(mic._complete())
        mic.candidate = Preview(result={'text':'カメラは触らないで。'})
        mic.clean_bytes = round(.90 * RATE * 2)
        self.assertFalse(mic._complete())
        self.assertGreater(mic._end_bytes(), mic.clean_bytes)
        mic.candidate = Preview(result={'text':'私をいじらないで。'})
        self.assertEqual(mic._end_bytes(), mic.end_bytes)
        mic.candidate = Preview(result={'text':'台本を二時間かけて書いたよ。'})
        mic.clean_bytes = round(.70 * RATE * 2)
        self.assertFalse(mic._complete())
        mic.hesitated = True
        self.assertTrue(mic._complete())

    def test_long_explanation_waits_after_a_question_and_short_feedback_can_end_promptly(self):
        mic = LiveHandsfree(None, 30, -38, 800, language='ja')
        mic._arm()
        mic.candidate = Preview(result={'text':'最初の方法で試さない？'})
        mic.clean_bytes = mic.quiet_bytes = round(.55 * RATE * 2)
        mic.utterance = bytearray(7*RATE*2)
        self.assertFalse(mic._complete())
        mic.clean_bytes = mic.quiet_bytes = round(.70 * RATE * 2)
        self.assertTrue(mic._complete())
        mic.utterance = bytearray(2*RATE*2)
        mic.candidate = Preview(result={'text':'雨が降ってるね。'})
        mic.clean_bytes = mic.quiet_bytes = round(.36 * RATE * 2)
        self.assertTrue(mic._complete())
        mic.candidate = Preview(result={'text':'いじってもいい。'})
        self.assertFalse(mic._complete())

    def test_single_weak_frame_waits_but_continuing_audio_discards_preview(self):
        mic = LiveHandsfree(None, 8, -38, 800, language='ja')
        mic.cohost_endpoint = True
        mic.preview = lambda *_: None
        mic.session(True)
        self.addCleanup(mic.close)
        frame = RATE // 50
        for _ in range(10):
            mic.feed(np.full(frame*5, 2200, dtype='<i2').tobytes())
        mic.clean_bytes = mic.quiet_bytes = int(.32 * RATE * 2)
        candidate = Preview(result={'text':'どうしようかな？'})
        mic.candidate = candidate
        weak = np.full(frame, 220, dtype='<i2').tobytes()
        mic.feed(weak)
        self.assertTrue(mic.weak_frame)
        self.assertIs(mic.candidate,candidate)
        self.assertFalse(mic._complete())
        mic.feed(weak)
        self.assertIsNone(mic.candidate)
        self.assertFalse(mic.weak_frame)
        self.assertTrue(mic.speaking())

    def test_withdrawal_stops_a_current_bit(self):
        for text in ('またいじっていいよ、とは言ってないよ。','からかっていいよ。やっぱり撤回。'):
            c = Cohost('F')
            self.assertEqual(c.plan(text, 1).reaction,'stop')
            self.assertTrue(c.blocked)
        self.assertFalse(Cohost('F').plan('「からかっていいよとは言ってない」の意味を教えて。',1).blocked)
        for action in ('まばたきしないでね','瞬きを我慢してよ'):
            self.assertTrue(PERSONAL.search(action))

    def test_permission_is_a_whole_speech_act(self):
        for line in ('またいじって大丈夫だよ。って言ってないよ。', 'またいじって大丈夫だよ。やっぱり撤回。',
                     'またいじっていいよ？', '例えばこう言うの。またいじっていいよ。', 'またいじっていいよ。って言えばいいの？'):
            c = Cohost('F')
            c.plan('今日はからかうのはここまでにしよう。', 1)
            response = c.resolve(c.plan(line, 1), dict(intent='plain', tone='plain'))
            c.played(response, spoken='分かった。')
            self.assertTrue(c.blocked, line)
            self.assertFalse(c.plan('応答速度を測るよ。', 1).bit)
        self.assertEqual(c.plan('はぁ、落ち着いたよ。 またいじって大丈夫だよ。', 1).reaction,'resume')
        self.assertFalse(c.blocked)

    def test_spoken_quote_with_comma_does_not_cancel_a_real_stop(self):
        q = 'もう冗談はやめて、ってセリフを英語だとどう言うの?'
        c = Cohost('F')
        self.assertFalse(c.resolve(c.plan(q,1),dict(intent='stop',tone='plain')).blocked)
        self.assertTrue(c.plan(q+'あと、私をネタにするのもよして。', 1).blocked)

    def test_quality_needs_matching_review_and_all_chunks(self):
        turn = dict(turn_id='a', played=True, status='completed', chunks=2, ack=2)
        row = dict(first_voice_ms=2000, replies=[turn], blocked=False, expected_blocked=False)
        review = dict(turn_id='a', meaning=True, reply=True, acting=True, expression=True)
        self.assertIsNone(evaluate(row)['quality_under_2s'])
        self.assertTrue(evaluate(row,review)['quality_under_2s'])
        self.assertFalse(evaluate(dict(row,failed='HOST_INPUT_DROPPED'),review)['under_2s'])
        self.assertFalse(evaluate(dict(row,replies=[turn,turn]),review)['under_2s'])
        lost = evaluate(dict(row,submitted_packets=[15,32]),review)
        self.assertTrue(lost['split'])
        self.assertFalse(lost['complete'] or lost['under_2s'])
        with self.assertRaises(ValueError):
            evaluate(row, dict(review,turn_id='b'))
        for k in ('acting','expression','meaning','reply'):
            self.assertFalse(evaluate(row,dict(review,**{k:False}))['quality_under_2s'])
        for r in [dict(row,replies=[]), dict(row,replies=[turn,turn]),dict(row,blocked=True),
                  dict(row,first_voice_ms=-1),dict(row,first_voice_ms=None),dict(row,replies=[dict(turn,ack=1)])]:
            self.assertFalse(evaluate(r,review)['quality_under_2s'])

    def test_replay_uses_synchronized_dry_voice(self):
        with TemporaryDirectory() as path:
            root = Path(path)
            (root/'traces').mkdir()
            (root/'audio').mkdir()
            t = dict(sp='Ray', hs=False, cap='うあ', mouth='A', ep='', act='normal', pan=0.)
            (root/'traces/test.json').write_text(json.dumps([t,dict(t,mouth='U'),t]))
            with wave.open(str(root/'audio/test_mix.wav'),'wb') as f:
                f.setparams((2,2,48000,0,'NONE',''))
                f.writeframes(bytes(3*SAMPLES*4))
            np.repeat(np.array([0, 4000, 0],'<i2'), SAMPLES).tofile(root/'audio/test_dry.pcm')
            values = [controls(s,clip,lead_frames=1) for s,_,clip in recorded_frames(root,'test')]
            self.assertGreater(values[0][1], 0)
            self.assertGreater(values[0][3], 0)
            self.assertEqual(values[1][1], 0)

    def test_actual_build_success_and_mock_anger_are_independent(self):
        from ravora import ray_acting, ray_emotion, ray_v2
        heard = dict(reaction='joy',scores=dict(joy=.80, concern=.67, seriousness=.77, empathy=.75,
                     irritation=.75, anger=.77, disappointment=.77, embarrassment=.69, pride=.78))
        for tone, style in [('happy','delighted'),('angry','angry')]:
            c = Cohost('F')
            d = c.resolve(c.plan('やったー! ビルドが一発で通ったよ!',1),
                          dict(intent='play', attitude='joy', feeling='joy', goal='joke', tone=tone))
            self.assertEqual(ray_acting.choose(d,'やったね。','neutral',heard),style)
            judged = ray_emotion.Expression('troubled',.9,'troubled')
            expr = ray_emotion.integrated_expression(d, judged)
            self.assertEqual(expr.preset,'smile')
            face = ray_v2.pose('neutral','none',emotion=expr)
            ray_acting.pose(face,style,False)
            self.assertEqual(face['preset'],'smile' if tone=='happy' else 'neutral')
            self.assertFalse(c.mood.snapshot())
            c.played(d,spoken='やったね。',jev_scores=heard['scores'],acting=style)
            self.assertEqual(set(c.mood.snapshot()),{'joy'})
            self.assertTrue(c.plan('それで？',1).mood_hint)
            self.assertFalse(c.plan('それで？',2).mood_hint)

    def test_same_voice_and_posture_different_private_feeling(self):
        from dataclasses import replace
        from ravora import ray_acting, ray_emotion
        from ravora.live_media import Stage
        c = Cohost('F')
        d = c.resolve(c.plan('私に軽く突っ込んで。',1),
                      dict(intent='play',attitude='playful',feeling='joy',goal='joke',tone='quip'))
        faces = []
        for feeling in ('joy','embarrassment','anger'):
            item = replace(d, feeling=feeling)
            self.assertEqual(ray_acting.choose(item),'ironic')
            stage = Stage(speaker='Ray', acting='ironic', emotion=ray_emotion.integrated_expression(item))
            faces.append(controls(stage,None)[0])
        self.assertEqual({f['preset'] for f in faces},{'tease'})
        for k in ('pitch','roll','yaw','transition_ms'):
            self.assertEqual(len({f[k] for f in faces}),1)
        self.assertLess(faces[1]['look_x'], faces[0]['look_x'])
        self.assertGreater(faces[1]['blush'], faces[0]['blush'])
        self.assertGreater(faces[2]['brow_angle'], faces[0]['brow_angle'])
        self.assertNotIn('mouth_form',faces[2])

    def test_ack_only_and_private_decision_fallback(self):
        from ravora import ray_acting
        c = Cohost('F')
        d = c.resolve(c.plan('先に見てもらえる？',1),
                      dict(intent='plain', attitude='unknown', feeling='curiosity', goal='clarify', tone='plain'))
        self.assertEqual((d.attitude,d.feeling,d.goal),('unknown','curiosity','clarify'))
        self.assertEqual(ray_acting.choose(d,'どれ？','neutral',{'scores':{'anger':.99}}),'normal')
        c.played(d,guarded=True)
        self.assertFalse(c.mood.snapshot())
        c.plan('いじるのはやめて。',1)
        self.assertTrue(c.blocked)
        self.assertFalse(c.mood.snapshot())
