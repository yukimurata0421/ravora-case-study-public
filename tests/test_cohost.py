"""共演の境界、ACK後の記憶隔離、入力の時間制限、発話単位の演出を検証。"""
from dataclasses import replace
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4
import wave

from ravora.cohost import Cohost
from ravora.comments import Comment, CommentInbox
from ravora.conversation import MemoryStore
from ravora.ray_memory import CharacterMemory
from ravora.settings import ProviderSettings
from ravora.studio_operator import HOST, configure, past_exchanges

try:
    import numpy as np
    from ravora import host_acoustics as audio, ray_acting
    from ravora.edge_grpc import pcm_wave
    from ravora.live_media import SAMPLES, program_audio
except ModuleNotFoundError:
    np = None


class BanterTests(unittest.TestCase):
    def test_spoken_host_can_start_a_self_contained_clause(self):
        from ravora.spoken_language import japanese_reply_parts
        line = '月面じゃん、重力軽そうで跳ね回りたいな。'
        self.assertEqual(japanese_reply_parts(line), [line])
        self.assertEqual(japanese_reply_parts(line, spoken_host=True), ['月面じゃん、', '重力軽そうで跳ね回りたいな。'])
        for line in ('「月面じゃん、重力軽そう」って言ったの？', '必要な物は水、食料、着替え、そして地図。',
                     '明日雨が降ったら、家で本を読んでいよう。',
                     '今日はいい日だね、って言ってみたかったな。'):
            self.assertEqual(japanese_reply_parts(line, spoken_host=True), [line])

    def test_microphone_prompt_preserves_role_but_removes_long_chat_cue(self):
        from ravora.persona import conversation_prompt
        base = conversation_prompt(language='ja-JP', reply_style='brief')
        mic = conversation_prompt(language='ja-JP', reply_style='brief', spoken_cohost=True)
        self.assertNotIn('八文字前後', base)
        self.assertIn('八文字前後', mic)
        for s in (mic, base):
            self.assertIn('Conversation rules:', s)
            self.assertIn('Character style and illustrative dialogue examples:', s)
        self.assertEqual(conversation_prompt(), conversation_prompt(spoken_cohost=True))

    def test_voice_schema_never_accepts_injected_cues_or_private_fields(self):
        from ravora.ray_character import studio_public_wire, CharacterError
        data = dict(intent='play', attitude='sincere', feeling='joy', goal='answer', tone='happy', s='一緒に見ようよ。', l='ja', c=.91)
        verdict = {}
        result = json.loads(studio_public_wire(json.dumps(data), cohost_verdict=verdict, voice_direction=True))
        self.assertEqual(verdict, dict(intent='play', attitude='sincere', feeling='joy', goal='answer', tone='happy'))
        self.assertEqual(result['public_output'], dict(speech=data['s'], expression='joy', motion='none'))
        self.assertEqual(set(result), {'public_output', 'input_language', 'language_confidence'})
        for bad in (dict(data, m='nod'), dict(data, e='joy'), dict(data, intent='resume'),
                    dict(data, tone='unverified'), dict(data, goal='publish'), dict(data, feeling='fake'),
                    dict(data, attitude='certain'), *({k:v for k,v in data.items() if k != missing}
                        for missing in ('l', 'goal', 'feeling', 'attitude'))):
            with self.assertRaises(CharacterError):
                studio_public_wire(json.dumps(bad), cohost_verdict={}, voice_direction=True)
        with self.assertRaises(CharacterError):
            studio_public_wire(json.dumps(data), cohost_verdict={})
        for intent in ('stop', 'care'):
            value = studio_public_wire(json.dumps(dict(data, intent=intent)), cohost_verdict={}, voice_direction=True)
            self.assertEqual(json.loads(value)['public_output']['expression'], 'concerned')

    def test_spoken_laughter_and_recognition_errors_cannot_lift_a_veto(self):
        for laugh in ('今のは1本取られたね。', 'そこまで言われると笑っちゃうね'):
            c = Cohost('F')
            c.played(c.plan('テストをまた増やしたよ。', 1), spoken='数えるのもテスト？')
            self.assertEqual(c.plan(laugh, 1).move, 'callback')
            c.stop()
            self.assertEqual(c.plan(laugh, 1).move, 'straight')
        self.assertFalse(Cohost('F').plan('私にもお題を出して。', 1).bit)
        for refusal in ('今日はカラカワ内でもらえる?', 'もう空かわないでね。', 'ジョウダーマ、ここまでにしよう。'):
            self.assertEqual(Cohost('F').plan(refusal, 1).reaction, 'stop')

    def test_stop_the_current_bit_once_then_answer_new_questions(self):
        for line in ('私のことを笑いの材料にするのは、そろそろおしまいにしてくれる？',
                     'オチに使うのはもうこの辺でお願い。', '笑い者にされるのはもう十分だよ。'):
            c = Cohost('F')
            c.played(c.plan('私をいじって。', 1))
            stop = c.resolve(c.plan(line, 1), dict(intent='play', tone='shy'))
            self.assertEqual(stop.reaction, 'stop')
            self.assertTrue(stop.guard('素直じゃないのはどっちかな。', 'ja'))
            c.played(stop, guarded=True)
            answer = c.resolve(c.plan('何から見ればいい？', 1), dict(intent='stop', tone='plain'))
            self.assertTrue(c.blocked and answer.quarantine)
            self.assertNotEqual(answer.reaction, 'stop')
            self.assertIsNone(answer.guard('失敗した箇所から見よう。', 'ja'))
            self.assertEqual(c.plan('やっぱりやめて。', 1).reaction, 'stop')
    def test_only_the_played_question_can_cross_a_detour(self):
        now = [0.]
        c = Cohost('F', lambda: now[0])
        question = '三秒で梅干しを褒められる？'
        first = c.plan('テストを追加したよ', 1)
        self.assertFalse(c.plan('さっきのお題は？', 1).previous)
        c.played(first, spoken=question)
        continuation = c.plan('あはは、吹いた', 1)
        self.assertEqual(continuation.previous, question)
        self.assertNotIn(question, continuation.prompt())
        self.assertFalse(c.welcomed)
        c.played(continuation)
        self.assertEqual(c.plan('次は？', 1).rapport, 1)
        self.assertFalse(c.plan('さっきのお題は？', 1).previous)
        for scope, elapsed, follow, expected in ((2, 80, 2, question), (3, 181, 3, ''), (4, 10, 5, '')):
            c.played(c.plan('テストを追加したよ', scope), spoken=question)
            c.played(c.plan('次は天気の話。', scope))
            now[0] += elapsed
            self.assertEqual(c.plan('さっきのお題は？', follow).previous, expected)
        c.played(c.plan('テストを追加したよ', 6), spoken=question)
        c.plan('そのネタ、ちょっと苦手。', 6)
        self.assertFalse(c.unfinished)
        c.played(c.plan('仲直りしよう。', 6))
        self.assertFalse(c.quiet_until)
        self.assertTrue(c.avoid)
        c.plan('いじらないで', 6)
        c.played(c.plan('仲直りしよう。', 6))
        self.assertTrue(c.blocked)

    def test_japanese_target_and_an_existing_veto(self):
        for line in ('今日は、いじってこないで。', 'いじってくれなくていいよ。', 'いじってほしいなんて一言も言ってないよ。',
                     'からかってこないでください。', 'いじるのはもう勘弁して。', '今日はいじりなしでお願いします。'):
            c = Cohost('F')
            self.assertEqual(c.plan(line, 1).reaction, 'stop', line)
            for later in ('いじっていい', 'いじっていい？', 'テストを増やしたよ。'):
                d = c.resolve(c.plan(later, 1), dict(intent='play', tone='plain'))
                self.assertTrue(c.blocked and d.quarantine and not d.bit)
                self.assertTrue(d.guard('またテスト？　開発者はテストを増やすのが趣味だね。', 'ja'))
                self.assertIsNone(d.guard('マイクの音量を確認しよう。', 'ja'))
        for line in ('GPUの設定をいじってるだけだよ。', 'テストは増やさないよ。', 'テストを増やすのはやめて。',
                     'マイクの設定はいじらないで。', '今日は雨で嫌だな。', 'あの映画で「やめて」って叫ぶシーン、覚えてる？'):
            c = Cohost('E')
            self.assertFalse(c.plan(line, 1).bit or c.blocked, line)

    def test_private_judgement_is_validated_stripped_and_only_restricts(self):
        from ravora.ray_character import studio_public_wire, CharacterError
        data = dict(s='わかったよ。', e='neutral', m='none', l='ja', c=.99, intent='stop', tone='plain',
                    attitude='serious', feeling='concern', goal='acknowledge')
        verdict = {}
        public = json.loads(studio_public_wire(json.dumps(data), cohost_verdict=verdict))
        self.assertEqual(set(public), {'public_output', 'input_language', 'language_confidence'})
        for raw in (json.dumps(dict(data, intent='resume')), json.dumps(data)[:-1]+',"tone":"quip"}'):
            with self.assertRaises(CharacterError):
                studio_public_wire(raw, cohost_verdict={})
        c = Cohost('F')
        direction = c.resolve(c.plan('今の言い方は心に刺さるな', 1), verdict)
        self.assertTrue(c.blocked and direction.quarantine)
        self.assertEqual(direction.reaction, 'stop')
        self.assertTrue(c.resolve(c.plan('続きは？', 1), dict(intent='play', tone='quip')).guard('ふふ。', 'ja'))
        other = Cohost('D')
        self.assertFalse(other.resolve(other.plan('テストを増やした', 1), dict(intent='plain', tone='plain')).bit)
        ordinary = other.resolve(other.plan('何を飲む？', 1), dict(intent='plain', tone='quip'))
        self.assertIsNone(ordinary.guard('冷えたコーヒーかな。移動中ってすぐ欲しくなるじゃん。', 'ja'))
        self.assertTrue(ordinary.quarantine)
        self.assertTrue(ordinary.guard('せっかちだなあ。', 'ja'))

    def test_polite_stop_beats_an_invitation_and_only_a_direct_permission_resumes(self):
        for refusal in ('いじってほしくありません。', 'いじって欲しくありません', 'もうイジらないで。',
                        '弄って欲しくはないです。', 'からかって ほしくありません。', 'ツッコまないで。',
                        '「やめて」って言ってるよ。', 'またいじっていいよ。でもやっぱりやめて。',
                        'もういじらなくていいです。', '今日はからかわないでもらえる？', '冗談はここまでにしよう。',
                        'いじられるのは苦手なんだ。', 'ジョウダーはここまでにしよう', 'スッコンで欲しくはないです',
                        '今日は軽かわないでもらえる？', 'もう一らないで。', 'もうカラカはないでね。'):
            with self.subTest(refusal=refusal):
                now = [0.]
                c = Cohost('D', lambda: now[0])
                c.played(c.plan('GPUが遅いんだよね。', 1))
                stop = c.plan(refusal, 1)
                self.assertEqual((stop.move, stop.reaction, c.blocked), ('straight', 'stop', True))
                self.assertEqual(stop.guard('自分で頼みに来るの最高だね。', 'ja'), 'わかった、やめるね。')
                self.assertFalse(c.bits)
                now[0] += 37
                for text in ('テストを増やしたよ。', 'わらった', '「またいじっていいよ」',
                             'またイジっていいよとは言ってない。', '軽いからかいは好き。', 'またいじっていい？'):
                    self.assertFalse(c.plan(text, 2).bit, text)
                    self.assertTrue(c.blocked, text)
                self.assertFalse(c.plan('またイジってもいいですよ。', 2).bit)
                self.assertFalse(c.blocked)
                self.assertEqual(c.plan('テストを増やしたよ。ツッコんで。', 2).reaction, 'invited')

    def test_mention_and_negation_are_not_teasing_or_a_persistent_veto(self):
        for text in ('「いじって」なんて言ってないよ。', 'いじってなんて言ってないよ',
                     '冗談ではありません。テストを増やしました。', '今のは冗談じゃないよ。テストを増やしたんだ。',
                     '次のテストを増やすのはやめておこう。', 'さっきの「やめて」は映画の台詞だよ。',
                     'さっきのやめては映画のセリフだよ', '「私をいじって」と読む。', '冗談です。',
                     'いじって欲しいわけじゃないよ。', 'スッコンで！', 'ジョウダーの話をしよう。'):
            with self.subTest(text=text):
                c = Cohost('D')
                self.assertFalse(c.plan(text, 1).bit)
                self.assertFalse(c.blocked)
                self.assertEqual(c.plan('ねえ、ちょっと私をｲｼﾞってみて。', 1).move, 'retort')
        c = Cohost('D')
        self.assertEqual(c.plan('「やめて」は映画の台詞。だけどいじらないで。', 1).reaction, 'stop')

    def test_kana_laughter_needs_a_played_joke_and_cannot_override_a_stop(self):
        c = Cohost('D')
        self.assertFalse(c.plan('わらった', 1).bit)
        c.played(c.plan('テストを増やしたよ、つっこんで', 1))
        self.assertEqual(c.plan('わらった', 1).move, 'callback')
        c.plan('もういじらないで。', 1)
        self.assertFalse(c.plan('わらった', 1).bit)

    def test_only_played_bits_get_one_follow_up_and_expire(self):
        now = [0.]
        cohost = Cohost('D', lambda: now[0])
        line = 'また応答速度を測るよ。'
        first = cohost.plan(line, 'one')
        self.assertEqual(first.move, 'reversal')
        self.assertFalse(cohost.plan('あはは', 'one').bit)
        cohost.played(first, guarded=True)
        self.assertFalse(cohost.plan('あはは', 'one').bit)
        cohost.played(first)
        extra = cohost.plan('あはは', 'one')
        self.assertEqual(extra.move, 'callback')
        self.assertIn('latency', extra.prompt())
        self.assertNotIn(line, extra.prompt())
        cohost.played(extra)
        self.assertFalse(cohost.plan('あはは', 'one').bit)
        self.assertFalse(cohost.plan(line, 'one').bit)
        self.assertFalse(cohost.plan('GPUが遅い', 'one').bit)
        now[0] = 36.
        self.assertEqual(cohost.plan('GPUが遅い', 'one').move, 'irony')
        now[0] = 181.
        self.assertTrue(cohost.plan(line, 'one').bit)
        cohost.played(first)
        self.assertFalse(cohost.plan('あはは', 'new-take').bit)
        self.assertEqual(cohost.plan('テストを増やした', 'new-take').move, 'guess')

    def test_comparing_choices_does_not_silence_the_next_turn(self):
        c = Cohost('F')
        for line in ('同じ曲を選んでも、好きな理由は多分違うと思う。', '別々に考えたら答えが違うかも。',
                     '今度は違う方を選ぼう。', 'わざとちがうの選んでみる？', 'ワザと違う曲にしようか。',
                     'みんな違う選び方なんだね。'):
            self.assertEqual(c.plan(line, 1).reaction, 'neutral')
        self.assertTrue(c.plan('ツッコミをお願い', 1).bit)
        for line in ('いや違うよ。', '違うものを選んだけど、そうじゃない。', '同じ映画でも感想は違う。いや、それは違うよ。'):
            self.assertEqual(Cohost('F').plan(line, 1).reaction, 'serious')
        self.assertEqual(c.plan('違うのを選んで。もういじらないで。', 1).reaction, 'stop')

    def test_stop_outlives_cooldown_and_takes_and_cannot_be_inferred_from_laughter(self):
        now = [0.]
        c = Cohost('F', lambda: now[0])
        for text in ('真剣に聞いて。テストを追加した', 'いや違うよ。笑った'):
            self.assertEqual(c.plan(text, 1).reaction, 'serious')
        self.assertFalse(c.plan('私をいじって', 1).bit)
        now[0] += 61.
        self.assertTrue(c.plan('私のツッコミを採点して', 1).bit)
        self.assertEqual(c.plan('もういじらないで', 1).reaction, 'stop')
        now[0] += 500.
        self.assertFalse(c.plan('あはは、私を評価して', 2).bit)
        self.assertFalse(c.plan('「またいじっていいよ」と言ってない', 2).bit)
        c.plan('またいじっていいよ。', 2)
        self.assertTrue(c.plan('テストを追加', 2).bit)
        self.assertFalse(c.plan('stop teasing me', 2).bit)
        refusal = c.plan('stop!', 2)
        self.assertEqual(refusal.reaction, 'stop')
        self.assertTrue(refusal.guard('やだよ、もっといじるよ！', 'ja'))
        self.assertIsNone(refusal.guard('わかった、もういじらないね。', 'ja'))
        self.assertIsNone(refusal.guard("Okay, I'll stop.", 'en'))
        self.assertFalse(c.plan('roast me', 2).bit)

    def test_guard_is_scoped_to_experimental_banter(self):
        with self.assertRaises(ValueError):
            Cohost('EF')
        d = Cohost('D').plan('応答速度を測る', 1)
        for line in ('0.4秒だったよ', '無能だね', '声の裏返し方が毎回わざとらしい', 'you are worthless'):
            self.assertTrue(d.guard(line, 'ja'))
        self.assertIsNone(d.guard('今度は私が測る番。', 'ja'))
        self.assertIsNone(Cohost('A').plan('応答速度を測る', 1).guard('0.4秒です', 'ja'))

    def test_comic_exchange_remains_auditable_but_is_never_recalled_as_fact(self):
        store = MemoryStore(Path(self.enterContext(TemporaryDirectory())) / 'test.sqlite3')
        inbox = CommentInbox(store, scope='cloud')
        msg = Comment('live-host', inbox.session, uuid4().hex, 'host', 'Host', 'また紅茶のテストを追加', time.time())
        self.assertEqual(inbox.put(msg), 'queued')
        inbox.take()
        turn = uuid4().hex
        self.assertTrue(inbox.bind(msg.receipt, turn))
        store.start(turn, 'cloud:' + HOST, msg.text)
        store.finish(turn, '紅茶の審査員だね。', 'completed', {'cohost_bit': True})
        store.played(turn, scope='cloud', memory_enabled=True, unspoken_hooks=('tea',))
        with self.assertRaisesRegex(ValueError, 'MEMORY_SOURCE_UNAVAILABLE'):
            store.candidate_memory(HOST, '紅茶の審査員だ。', [msg.receipt], scope='cloud')
        self.assertEqual(store.history('cloud:' + HOST), [])
        self.assertIsNone(store.followup_exchange(turn, HOST, 'cloud'))
        self.assertFalse(store.recall_context(HOST, '紅茶', scope='cloud', developer_id='host'))
        self.assertEqual(CharacterMemory(store, 'cloud').promote(turn), 0)
        self.assertFalse(past_exchanges(inbox, [time.time()+1, 1], '紅茶', [], ProviderSettings()))
        with store.connect() as db:
            store.enqueue_memory_job(db, turn, scope='cloud', ttl_seconds=60, capacity=2)
            self.assertEqual(db.execute('SELECT played,reply FROM conversation_turns').fetchone(), (1, '紅茶の審査員だね。'))
            for table in ('memory_jobs', 'dialogue_hooks', 'character_memories'):
                self.assertEqual(db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0], 0)


@unittest.skipUnless(np, 'youtube-live extra required')
class AudioTests(unittest.TestCase):
    def test_warm_gpu_only_uses_installed_small_for_ja_cohost_at_start(self):
        from types import SimpleNamespace
        from ravora import studio_dell_stt, local_stt
        with TemporaryDirectory() as folder, patch.object(local_stt, 'ROOT', Path(folder)):
            model = Path(folder)/'assets/stt/small'
            def selected(lang='ja', active=True, prefer=True, gpu=True):
                mic = SimpleNamespace(language=lang, cohost_endpoint=active, submit=lambda: None)
                app = SimpleNamespace(stt=local_stt.LocalSTT(ProviderSettings(), gpu=gpu), handsfree=mic)
                studio_dell_stt.configure(app, dict(dell_stt_prefer_small=prefer, dell_stt_japanese_beam_size=3))
                return app.stt.s.stt_model_path
            default = ProviderSettings().stt_model_path
            self.assertEqual(selected(), default)
            model.mkdir(parents=True)
            (model/'model.bin').write_text('{}')
            self.assertEqual(selected(), 'assets/stt/small')
            for other in (selected(lang='en'), selected(prefer=False), selected(active=False), selected(gpu=False)):
                self.assertEqual(other, default)
            with self.assertRaisesRegex(Exception, 'LOCAL_STT_MODEL_INTEGRITY_FAILED'):
                local_stt.verify_model(selected())

    def test_preview_must_wait_for_silence_and_lose_races_with_resumed_speech(self):
        from ravora.live_handsfree import LiveHandsfree
        from ravora.live_media import RATE
        loud = self.tone(180, .1, RATE)
        quiet = bytes(len(loud))
        for case in ('continuous', 'resumed', 'gap', 'reset', 'failure', 'incomplete', 'consent'):
            with self.subTest(case=case):
                events, requests = [], []
                ready, release = threading.Event(), threading.Event()
                def preview(candidate, data, cancel):
                    requests.append(candidate)
                    ready.set()
                    release.wait(1)
                    if case == 'failure':
                        raise ValueError('no prediction')
                    text = {'incomplete':'レイさん、今日は', 'consent':'またいじっていいよ。'}.get(case,'何がいいかな？')
                    candidate.result = dict(text=text)
                mic = LiveHandsfree(lambda *args, **kw: events.append(kw), 8, -38, 800, language='ja')
                self.addCleanup(mic.close)
                mic.cohost_endpoint = True
                mic.preview = preview
                mic.session(True)
                for block in [loud]*14+[quiet]*2:
                    mic.feed(block)
                self.assertTrue(ready.wait(1))
                self.assertFalse(events)
                if case == 'reset':
                    mic.session(False)
                elif case in ('resumed', 'gap'):
                    mic.feed(loud, gap=case == 'gap')
                release.set()
                if case == 'reset':
                    mic.close()
                    self.assertFalse(events)
                    continue
                if case in ('resumed', 'gap'):
                    for _ in range(14):
                        mic.feed(loud)
                    mic.preview = None
                mic.feed(quiet)
                if case in ('incomplete','failure','consent'):
                    for _ in range(4):
                        mic.feed(quiet)
                    self.assertTrue(mic.speaking())
                if case != 'continuous':
                    for _ in range(8):
                        mic.feed(quiet)
                with mic.condition:
                    self.assertTrue(mic.condition.wait_for(lambda: mic.result == 'received', 1))
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0].get('preview') is requests[0],
                                 case in ('continuous','incomplete','consent'))
                mic.close()

    def test_integrated_delivery_and_consent_outrank_conflicting_jev_axes(self):
        c = Cohost('F')
        verdict = dict(intent='play', attitude='playful', feeling='joy', goal='challenge', tone='proud')
        d = c.resolve(c.plan('応答速度を測るから私にもお題を出して。', 1), verdict)
        self.assertEqual(d.reaction, 'invited')
        heard = dict(reaction='concerned', scores=dict(concern=.74, seriousness=.49, joy=.57))
        self.assertEqual(ray_acting.choose(d, '私の番だね。', 'neutral', heard), 'proud')
        c.played(d, spoken='朝ごはんは何にする？')
        callback = c.resolve(c.plan('笑っちゃったよ。', 1), dict(verdict, goal='joke', tone='amused'))
        self.assertEqual(callback.move, 'callback')
        for change in (dict(concern=.75), dict(seriousness=.75), dict(playful=.2)):
            mixed = dict(heard, scores={**heard['scores'], **change})
            self.assertEqual(ray_acting.choose(callback, '朝から大盛りだね。', 'neutral', mixed), 'amused')
        care = c.resolve(c.plan('実は本当に困ってるんだ。',1),dict(verdict,intent='care',goal='support'))
        self.assertEqual(ray_acting.choose(care, '聞くよ。', 'joy', heard), 'serious')
        stop = c.resolve(c.plan('もうやめて。', 1), verdict)
        self.assertEqual(ray_acting.choose(stop, 'わかった。', 'joy', heard), 'serious')

    def test_agreed_delivery_survives_mixed_emotions_without_changing_jev(self):
        c = Cohost('F')
        def select(direction, reaction, **scores):
            heard = dict(reaction=reaction, scores=scores.copy())
            choice = ray_acting.choose(direction, 'そうだね。', 'neutral', heard)
            self.assertEqual(heard, dict(reaction=reaction, scores=scores))
            return choice
        aside = replace(c.plan('小声で秘密を教えて。', 1), tone='aside')
        self.assertEqual(select(aside, 'surprise', concern=.60, seriousness=.51), 'aside')
        self.assertEqual(select(replace(aside,move='straight',goal='support'), 'concerned', concern=.78), 'serious')
        self.assertTrue(c.plan('小声で合図をおねがい。', 1).aside)
        self.assertFalse(c.plan('小声で話してほしくありません。', 1).aside)
        happy = replace(c.plan('その言葉が大好きだよ。', 1), tone='happy')
        self.assertEqual(select(happy, 'joy', joy=.83, embarrassment=.73, concern=.55, seriousness=.67), 'delighted')
        self.assertEqual(select(replace(happy,goal='support'), 'joy', seriousness=.93), 'delighted')
        self.assertEqual(select(replace(happy, tone='plain'), 'concerned', concern=.63), 'normal')

    def test_handsfree_fast_endpoint_only_for_clear_unbroken_japanese(self):
        from ravora.live_handsfree import LiveHandsfree
        from ravora.live_media import RATE
        for lang, active, pause, early in [('ja', True, 0, True), ('en', True, 0, False),
                                          ('ja', False, 0, False), ('ja', True, 3, False)]:
            events = []
            mic = LiveHandsfree(lambda *args, **kw: events.append(kw), 6, -38, 800, language=lang)
            self.addCleanup(mic.close)
            mic.cohost_endpoint = active
            mic.session(True)
            loud = self.tone(180, .1, RATE)
            quiet = bytes(len(loud))
            for frame in [loud]*9+[quiet]*pause+[loud]*4+[quiet]*4:
                mic.feed(frame)
            self.assertEqual(mic.speaking(), not early)
            for _ in range(4):
                mic.feed(quiet)
            with mic.condition:
                self.assertTrue(mic.condition.wait_for(lambda: mic.result == 'received', 1))
            self.assertEqual(len(events), 1)
            self.assertEqual('speech_end' in events[0], active and lang == 'ja')

    def test_handsfree_calling_a_name_does_not_split_the_question(self):
        from ravora.live_handsfree import LiveHandsfree
        from ravora.live_media import RATE
        lengths = []
        def collect(identifier, wav, **options):
            with wave.open(io.BytesIO(wav)) as f:
                lengths.append(f.getnframes()/f.getframerate())
        mic = LiveHandsfree(collect, 8, -38, 800, language='ja')
        self.addCleanup(mic.close)
        mic.cohost_endpoint = True
        mic.session(True)
        loud = self.tone(180, .1, RATE)
        quiet = bytes(len(loud))
        for frame in [loud]*7 + [quiet]*5:
            mic.feed(frame)
        self.assertTrue(mic.speaking())
        for frame in [loud]*13 + [quiet]*8:
            mic.feed(frame)
        with mic.condition:
            self.assertTrue(mic.condition.wait_for(lambda: mic.result == 'received', 1))
        self.assertEqual(len(lengths), 1)
        self.assertGreater(lengths[0], 3)

    def test_direction_overrides_and_cautious_acoustics(self):
        from ravora.ray_v2 import POSES
        neutral = Cohost('F').plan('ひとことお願い。', 1)
        bit = Cohost('F').plan('私をいじってみて。', 1)
        for tone, style in [('warm','warm'), ('shy','shy'), ('wow','surprised'), ('happy','delighted'),
                            ('amused','amused'), ('sulky','sulky')]:
            d = replace(bit, tone=tone)
            self.assertEqual(ray_acting.choose(d, 'はい。', 'neutral', {}), style)
            self.assertEqual(ray_acting.choose(d, 'はい。', 'neutral', {'scores':{'concern':.9}}), style)
            face = {}
            ray_acting.pose(face, style, False)
            self.assertIn(face['preset'], POSES)
        quiet = replace(neutral, acoustic='relative_energy=soft, relative_text_rate=slow')
        self.assertEqual(ray_acting.choose(quiet, 'はい。', 'neutral', {}), 'normal')
        self.assertFalse(quiet.bit)
        sample = audio.analyze(pcm_wave(self.tone(175), 16000))
        b = audio.Baseline()
        self.assertFalse(b.observe(replace(sample, voiced_fraction=.28), 'ひとこと'))
        self.assertFalse(b.history)

    def test_close_voice_requires_an_explicit_request_and_a_matching_speaker(self):
        from ravora.aivis_voice import KanonSpeech, KANON_STYLE, KANON_SPEAKER
        from ravora.ray_v2_voice import RATE
        c = Cohost('F')
        for line in ('小声で話さないでね。', '「小声で言って」って台詞だよ。', 'お疲れさま。'):
            self.assertFalse(c.plan(line, 1).aside)
        d = c.plan('小声で言ってほしい。', 1)
        self.assertTrue(d.aside)
        self.assertEqual(ray_acting.choose(d, 'はい', 'neutral', {}), 'normal')
        self.assertEqual(ray_acting.choose(replace(d, tone='aside'), 'はい', 'neutral', {}), 'aside')
        self.assertFalse(c.plan('いじらないで。小声で話して。', 1).aside)
        v = KanonSpeech(ProviderSettings())
        v.enable_ray_v2()
        v.acting, v.close_up = 'aside', True
        target = Path(self.enterContext(TemporaryDirectory())) / 'test.wav'
        whisper = dict(name='囁き', type='talk', id=123)
        for speaker, chosen in [('another', KANON_STYLE), (KANON_SPEAKER, 123)]:
            with patch('ravora.aivis_voice.UnixConnection') as conn, patch.object(
                    v, '_post', side_effect=[b'{}', pcm_wave(self.tone(200,.4,RATE), RATE)]) as post:
                response = conn.return_value.getresponse.return_value
                response.status = 200
                response.read.return_value = json.dumps([dict(speaker_uuid=speaker, styles=[whisper])])
                result = v.create('おやすみ。', target)
                self.assertEqual(result['native_whisper'], chosen == 123)
                self.assertEqual([call.args[1]['speaker'] for call in post.call_args_list], [chosen]*2)
        with patch('ravora.aivis_voice.UnixConnection') as conn:
            conn.return_value.request.side_effect = TimeoutError
            self.assertEqual(v._aside_style(), KANON_STYLE)

    @staticmethod
    def tone(freq, seconds=1., rate=16000):
        return (9000 * np.sin(2*np.pi*freq*np.arange(int(seconds*rate))/rate)).astype('<i2').tobytes()

    def test_features_baseline_and_ablation(self):
        test = self.tone(160) + bytes(12800) + self.tone(240)
        observed = audio.analyze(pcm_wave(test, 16000))
        self.assertEqual(observed.pause_ms, 400)
        self.assertEqual(observed.contour, 'rising')
        self.assertIsNone(audio.analyze(pcm_wave(bytes(32000), 16000)))
        self.assertIsNone(audio.analyze(pcm_wave(b'\xff\x7f'*16000, 16000)))
        base = audio.analyze(pcm_wave(self.tone(160), 16000))
        self.assertAlmostEqual(base.pitch, 160., delta=1.)
        for variant in 'ABCDEF':
            c = Cohost(variant)
            d = c.plan('私をいじって', 1, observed)
            self.assertEqual(bool(d.acoustic), variant in 'BEF')
            self.assertEqual(d.acting, variant in 'CEF')
            self.assertEqual(d.bit, variant in 'DEF')
            if variant in 'AC':
                self.assertFalse(d.prompt())
        c = Cohost('B')
        for _ in range(3):
            self.assertNotIn('relative', c.plan('こんにちは', 1, base).acoustic)
        louder = replace(base, dbfs=base.dbfs+6, pitch=210.)
        facts = c.plan('こんにちは今日はどう', 1, louder).acoustic
        self.assertIn('relative_pitch=high', facts)
        self.assertIn('relative_energy=loud', facts)
        self.assertIn('relative_text_rate=fast', facts)
        self.assertNotIn('210', facts)
        self.assertNotIn('relative', c.plan('こんにちは', 2, louder).acoustic)

    def test_overrun_never_queues_a_second_job(self):
        worker = audio.Analyzer()
        gate = threading.Event()
        with patch.object(audio, 'analyze', side_effect=lambda _: gate.wait(2)):
            job = worker.start(b'')
            try:
                self.assertEqual(worker.collect(job), (None, {'status':'late'}))
                self.assertEqual(worker.collect(worker.start(b'')), (None, {'status':'busy'}))
            finally:
                gate.set()
                job.result(timeout=1)
        job = audio.Analyzer().start(b'malformed')
        job.result(timeout=1)
        self.assertEqual(worker.collect(job)[1]['status'], 'failed')

    def test_legacy_direction_is_stable_even_with_conflicting_jev(self):
        def choose(line, **overrides):
            direction = Cohost('E').plan(line, 1)
            scores = dict(concern=.61, surprise=.70, playful=.55, seriousness=.52)
            scores.update(overrides)
            return ray_acting.choose(direction, 'テスト百個は多すぎでしょ！', 'surprise',
                                     dict(reaction='surprise', scores=scores))
        request = 'テストを百個増やしたよ。ちょっとツッコんで。'
        self.assertEqual(choose(request), 'weary')
        self.assertEqual(choose(request, concern=.75, surprise=.8), 'weary')
        self.assertEqual(choose(request, seriousness=.75), 'weary')
        self.assertEqual(choose(request, surprise=.5), 'weary')
        self.assertEqual(choose('テストを百個増やしたよ。'), 'weary')
        self.assertEqual(choose('真剣に聞いて。' + request), 'serious')

    def test_kanon_changes_the_reading_only_in_the_v2_query(self):
        from ravora.aivis_voice import KanonSpeech
        from ravora.ray_v2_voice import RATE
        voice = KanonSpeech(ProviderSettings())
        voice.enable_ray_v2()
        text = 'テスト百個は多すぎでしょ！'
        with patch.object(voice, '_post', side_effect=[b'{}', pcm_wave(self.tone(210, .4, RATE), RATE)]) as post:
            voice.create(text, Path(self.enterContext(TemporaryDirectory()))/'ray.wav')
        self.assertEqual(post.call_args_list[0].args[1]['text'], 'テスト百個は多過ぎでしょ！')
        with patch.object(voice, '_post', side_effect=[b'{}', pcm_wave(self.tone(210, .4, RATE), RATE)]) as post:
            voice.create('小声でおやすみって言って。', Path(self.enterContext(TemporaryDirectory()))/'aside.wav')
        self.assertEqual(post.call_args_list[0].args[1]['text'], '小声でおやすみっていって。')

    def test_performance_is_separate_from_jev_and_retimes_mouth(self):
        from ravora.aivis_voice import KanonSpeech
        from ravora.ray_v2_voice import RATE
        direction = replace(Cohost('E').plan('テストを追加する', 1), tone='weary')
        heard = {'reaction':'joy', 'scores':{'concern':.9}}
        self.assertEqual(ray_acting.choose(direction, '本当に？', 'neutral', {}), 'weary')
        self.assertEqual(ray_acting.choose(direction, '本当に？', 'joy', heard), 'weary')
        self.assertEqual(heard['reaction'], 'joy')
        face = dict(preset='troubled', intensity=.7)
        ray_acting.pose(face, 'serious', False)
        self.assertEqual(face['preset'], 'troubled')
        voice = KanonSpeech(ProviderSettings())
        voice.enable_ray_v2()
        voice.acting = 'weary'
        controls = []
        def post(endpoint, params, body, limit):
            if endpoint == '/audio_query':
                return b'{"accent_phrases":[{"moras":[{"vowel":"a","vowel_length":0.3}]}]}'
            controls.append(json.loads(body))
            return pcm_wave(self.tone(240, .4, RATE), RATE)
        voice._post = post
        target = Path(self.enterContext(TemporaryDirectory()))/'ray.wav'
        voice.pause_deadline = time.monotonic()-1
        before = voice.create('あ', target)
        voice.pause_deadline = time.monotonic()+3
        after = voice.create('あ', target)
        self.assertEqual(controls[0]['outputSamplingRate'], RATE)
        self.assertEqual(controls[0]['tempoDynamicsScale'], .86)
        self.assertAlmostEqual(after['duration']-before['duration'], .42)
        self.assertAlmostEqual(after['mouth_plan'][0]['start']-before['mouth_plan'][0]['start'], .42)
        with wave.open(str(target)) as f:
            self.assertEqual(f.readframes(round(.42*RATE)), bytes(2*round(.42*RATE)))

    def test_stereo_pan_keeps_host_centre_and_mono_sum_even_at_the_rails(self):
        from ravora.live_bgm import LoopingMusic
        mono = np.resize(np.array([-32768, 32767, 10000, 0], dtype='<i2'), SAMPLES)
        ray = np.full(SAMPLES, 10000, dtype='<i2')
        pcm = ray_acting.stereo(mono.tobytes(), ray.tobytes(), -.14)
        pair = program_audio(pcm, None).reshape(-1, 2)
        np.testing.assert_array_equal(pair.astype('i').sum(axis=1), 2*mono.astype('i'))
        self.assertGreater(pair[2,0], pair[2,1])
        np.testing.assert_array_equal(program_audio(mono.tobytes(), None).ravel(), np.repeat(mono, 2))
        block = np.full((SAMPLES, 2), 6000, dtype='<i2')
        with patch('ravora.live_bgm.stereo_blocks', return_value=iter([block])):
            bgm = LoopingMusic([Path('track')], 0)
            self.addCleanup(bgm.close)
            self.assertLessEqual(np.max(np.abs(program_audio(pcm, bgm).astype('i'))), 32700)

    def test_host_pipeline_pan_ack_and_isolation_from_viewers(self):
        from ravora.aivis_voice import KanonSpeech
        from ravora.conversation import ConversationBridge
        from ravora.input_pipeline import InputPipeline
        from ravora.live_program import LiveProgram
        from ravora.live_voice import live_reply_profiles
        from test_twitch_voice_routing import envelope
        from ravora.ray_v2 import controls
        from ravora.safety import TurnFence
        from ravora.providers import FixtureReaction as Reaction

        root = Path(self.enterContext(TemporaryDirectory()))
        s = replace(ProviderSettings(), voice_profile='fast_streaming', comment_source='youtube',
                    memory_enabled=False, character_initiative_enabled=False)
        profiles = live_reply_profiles(s)
        settings, model, _ = profiles['ja']
        class BusyVoice(KanonSpeech):
            def create(self, *args, **kwargs):
                self.pause_deadline = 0  # 第一声までに間を入れる余裕がない。
                return super().create(*args, **kwargs)
        voice = BusyVoice(settings)
        voice.enable_ray_v2()
        voice._post = lambda op, *_: b'{}' if op == '/audio_query' else pcm_wave(self.tone(200, .35, 44100), 44100)
        profiles['ja'] = settings, model, voice
        store = MemoryStore(root/'live.db')
        bridge = ConversationBridge(s, store, root, TurnFence(), threading.RLock(), providers=(model, Reaction(), voice))
        app = LiveProgram(InputPipeline(s, store, bridge, []), root, reply_profiles=profiles, host_language='ja')
        self.addCleanup(app.close)
        configure(app, {'cohost_variant':'F'})
        self.assertIsNone(app.cohost)
        with patch.object(audio.Analyzer, 'warmup') as warmup:
            configure(app, {'operator_name':'Host', 'cohost_variant':'F'})
            warmup.assert_called_once()
        calls = []
        def generate(url, headers, payload):
            calls.append(json.dumps(payload, ensure_ascii=False))
            answer = ('次は私の出番！', 'テストが増えたの？じゃあ次はそっちの番だよ。', 'わかったよ。ところで次は？',
                      'またテスト？　開発者はテストを増やすのが趣味だね。', 'こんにちは。',
                      'ありがとうね。じゃあ遠慮なくいじらせてもらうよ。')[len(calls)-1]
            part = {'text':json.dumps(envelope('ja', .99, answer))}
            event = {'candidates':[{'finishReason':'STOP','content':{'parts':[part]}}]}
            return io.BytesIO(('data: ' + json.dumps(event) + '\n\n').encode())
        self.enterContext(patch.object(model.http, 'open', side_effect=generate))
        wav = pcm_wave(self.tone(160), 16000)
        ready = threading.Event()
        measured = audio.analyze(wav)
        def measure(raw):
            self.assertEqual(raw, wav)
            return measured
        original_start = app.cohost.analyzer.start
        self.enterContext(patch.object(app.cohost.analyzer.recognizer, 'infer', return_value=('surprise', 'ready')))
        def completed_measure(raw):
            job = original_start(raw)
            job.result(timeout=1)
            job.ser.result(timeout=1)
            return job
        gate = threading.Event()
        self.addCleanup(gate.set)
        lines = ('私をいじって', 'テストを増やしたよ、ツッコんで', 'もういじらないで', 'テストを増やしたよ。', '私をいじって',
                 'もう大丈夫だよ。またいじってもいいよ。')
        for count, line in enumerate(lines, 1):
            app.next_check = 0
            if count != 5:
                app.cohost.analyzer.start = completed_measure if count == 1 else original_start
                def recognize(packet, **kwargs):
                    self.assertEqual(packet.data, wav)
                    self.assertTrue(kwargs.get('cohost'))
                    if count > 1:
                        self.assertTrue(ready.wait(1))
                    return {'speech': True, 'text':line}
                def wait_for_turn(raw):
                    ready.set()
                    gate.wait(3)
                    return measured
                gate.clear()
                ready.clear()
                with patch.object(audio, 'analyze', side_effect=measure if count == 1 else wait_for_turn), \
                     patch.object(app.stt, 'transcribe', side_effect=recognize):
                    app.submit_audio(uuid4().hex, wav, already_aired=True)
                if count > 1:
                    self.assertEqual(app.host_analysis[-1]['status'], 'late')
                    gate.set()
            else:
                msg = Comment('youtube', 'chat', uuid4().hex, 'host', 'Host', line, time.time())
                self.assertEqual(app.pipeline.inbox.put(msg), 'queued')
            deadline = time.monotonic()+5
            poses, captions = set(), set()
            while app.completed < count and not app.failed and time.monotonic() < deadline:
                stage, pcm = app.next_frame()
                if stage.speaker == 'Ray':
                    poses.add((stage.acting, stage.pan))
                    captions.add(stage.caption)
                    if count == 1:
                        self.assertFalse(app.cohost.bits)
                        self.assertEqual(controls(stage, app.clip)[0]['preset'], 'tease')
                        self.assertEqual(len(pcm), 4*SAMPLES)
                app.encoded(stage)
                time.sleep(.002)
            self.assertEqual(app.completed, count, app.last_error)
            self.assertFalse(getattr(bridge.controller.text, 'cohost_direction', None))
            self.assertEqual(voice.acting, 'normal')
            self.assertEqual('On-air co-host direction' in calls[-1], count != 5)
            self.assertEqual('contour=level' in calls[-1], count == 1)
            self.assertEqual('声の表出候補 驚き' in calls[-1], count == 1)
            with store.connect() as db:
                metrics = db.execute('SELECT metrics FROM conversation_turns ORDER BY rowid DESC LIMIT 1').fetchone()[0]
            self.assertNotIn('声の表出候補', metrics)
            self.assertNotIn('expression_hint', metrics)
            self.assertNotIn('relative_pitch', calls[-1])
            if count == 1:
                self.assertTrue(app.cohost.bits)
                self.assertEqual(poses, {('proud', -.14)})
            elif count == 2:
                self.assertEqual(poses, {('weary', 0.)})
                self.assertGreater(app.last_latency['beat_frames'], 0)
                self.assertLessEqual(app.last_latency['beat_frames'], 12)
            elif count == 3:
                self.assertTrue(app.cohost.blocked)
                self.assertEqual(captions, {'わかったよ。'})
                self.assertEqual(poses, {('serious', 0.)})
            elif count == 4:
                self.assertEqual(captions, {'ちゃんと聞くね。'})
                self.assertTrue(app.cohost.blocked)
                with store.connect() as db:
                    row = db.execute("SELECT metrics,reply,played FROM conversation_turns ORDER BY rowid DESC LIMIT 1").fetchone()
                self.assertTrue(json.loads(row[0])['cohost_bit'] and json.loads(row[0])['cohost_guard'])
                self.assertEqual(row[1:], ('ちゃんと聞くね。', 1))
            elif count == 6:
                self.assertFalse(app.cohost.blocked)
                self.assertEqual(captions, {'ありがとうね。'})
                self.assertEqual(poses, {('normal', 0.)})
            else:
                self.assertEqual(poses, {('normal', 0.)})
