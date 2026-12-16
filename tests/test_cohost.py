"""Host dialogue, consent and memory isolation after playback."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from uuid import uuid4

from ravora.cohost import Cohost
from ravora.comments import Comment, CommentInbox
from ravora.conversation import MemoryStore
from ravora.ray_memory import CharacterMemory
from ravora.settings import ProviderSettings
from ravora.studio_operator import HOST, configure, past_exchanges


class BanterTests(unittest.TestCase):
    def test_studio_dialogue_requires_a_configured_operator_and_explicit_opt_in(self):
        studio = SimpleNamespace(reply_profiles={})
        for config in ({}, {'cohost_variant': 'D'}, {'operator_name': 'Alex'}):
            configure(studio, config)
            self.assertIsNone(studio.cohost)
        with self.assertRaisesRegex(ValueError, 'INVALID_COHOST_VARIANT'):
            configure(studio, {'operator_name': 'Alex', 'cohost_variant': 'F'})
        configure(studio, {'operator_name': 'Alex', 'cohost_variant': 'D'})
        self.assertEqual(studio.cohost.variant, 'D')
        self.assertIsNone(studio.cohost.analyzer)
        configure(studio, {})
        self.assertIsNone(studio.cohost)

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
        data = dict(intent='play', tone='happy', s='一緒に見ようよ。', l='ja', c=.91)
        verdict = {}
        result = json.loads(studio_public_wire(json.dumps(data), cohost_verdict=verdict, voice_direction=True))
        self.assertEqual(verdict, {'intent':'play', 'tone':'happy'})
        self.assertEqual(result['public_output'], dict(speech=data['s'], expression='joy', motion='none'))
        self.assertEqual(set(result), {'public_output', 'input_language', 'language_confidence'})
        for bad in (dict(data, m='nod'), dict(data, e='joy'), dict(data, intent='resume'),
                    dict(data, tone='unverified'), {k:v for k,v in data.items() if k != 'l'}):
            with self.assertRaises(CharacterError):
                studio_public_wire(json.dumps(bad), cohost_verdict={}, voice_direction=True)
        with self.assertRaises(CharacterError):
            studio_public_wire(json.dumps(data), cohost_verdict={})
        for intent in ('stop', 'care'):
            value = studio_public_wire(json.dumps(dict(data, intent=intent)), cohost_verdict={}, voice_direction=True)
            self.assertEqual(json.loads(value)['public_output']['expression'], 'concerned')

    def test_spoken_laughter_and_recognition_errors_cannot_lift_a_veto(self):
        for laugh in ('今のは1本取られたね。', 'そこまで言われると笑っちゃうね'):
            c = Cohost('D')
            c.played(c.plan('テストをまた増やしたよ。', 1), spoken='数えるのもテスト？')
            self.assertEqual(c.plan(laugh, 1).move, 'callback')
            c.stop()
            self.assertEqual(c.plan(laugh, 1).move, 'straight')
        self.assertFalse(Cohost('D').plan('私にもお題を出して。', 1).bit)
        for refusal in ('今日はカラカワ内でもらえる?', 'もう空かわないでね。', 'ジョウダーマ、ここまでにしよう。'):
            self.assertEqual(Cohost('D').plan(refusal, 1).reaction, 'stop')

    def test_stop_the_current_bit_once_then_answer_new_questions(self):
        for line in ('私のことを笑いの材料にするのは、そろそろおしまいにしてくれる？',
                     'オチに使うのはもうこの辺でお願い。', '笑い者にされるのはもう十分だよ。'):
            c = Cohost('D')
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
        c = Cohost('D', lambda: now[0])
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
            c = Cohost('D')
            self.assertEqual(c.plan(line, 1).reaction, 'stop', line)
            for later in ('いじっていい', 'いじっていい？', 'テストを増やしたよ。'):
                d = c.resolve(c.plan(later, 1), dict(intent='play', tone='plain'))
                self.assertTrue(c.blocked and d.quarantine and not d.bit)
                self.assertTrue(d.guard('またテスト？　開発者はテストを増やすのが趣味だね。', 'ja'))
                self.assertIsNone(d.guard('マイクの音量を確認しよう。', 'ja'))
        for line in ('GPUの設定をいじってるだけだよ。', 'テストは増やさないよ。', 'テストを増やすのはやめて。',
                     'マイクの設定はいじらないで。', '今日は雨で嫌だな。', 'あの映画で「やめて」って叫ぶシーン、覚えてる？'):
            c = Cohost('D')
            self.assertFalse(c.plan(line, 1).bit or c.blocked, line)

    def test_private_judgement_is_validated_stripped_and_only_restricts(self):
        from ravora.ray_character import studio_public_wire, CharacterError
        data = dict(s='わかったよ。', e='neutral', m='none', l='ja', c=.99, intent='stop', tone='plain')
        verdict = {}
        public = json.loads(studio_public_wire(json.dumps(data), cohost_verdict=verdict))
        self.assertEqual(set(public), {'public_output', 'input_language', 'language_confidence'})
        for raw in (json.dumps(dict(data, intent='resume')), json.dumps(data)[:-1]+',"tone":"quip"}'):
            with self.assertRaises(CharacterError):
                studio_public_wire(raw, cohost_verdict={})
        c = Cohost('D')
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

    def test_stop_outlives_cooldown_and_takes_and_cannot_be_inferred_from_laughter(self):
        now = [0.]
        c = Cohost('D', lambda: now[0])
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
