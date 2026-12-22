"""Synthetic Japanese examples of unsafe assertions and the contrasts that should survive."""
from dataclasses import replace
from unittest import TestCase, skipUnless
from importlib.util import find_spec
from unittest.mock import Mock

from ravora.desk_catalog import board, catalog, SPECIALS
from ravora.desk_decision import DeskTurn
from ravora.desk_show import DeskShow
from ravora.desk_tier import unheard
from ravora.japanese_news_quality import finish_script, unsupported_premise, without_exchange
from ravora.japanese_news_radio import assemble, persona_ok, restates, speakable
from ravora.japanese_speech import invented_life, repeats, style_marks, vary_aside
from test_desk_show import CLEAN, rank_a
from test_japanese_news_quality import line, story


class VoiceTests(TestCase):
    def test_no_invented_habits_purchases_possessions_or_memories(self):
        for text in (
            '私は出かける時に小銭を持つのがマストだよ。',
            '私自身も普段は紙の切符しか買わないんだ。',
            '私は同じボタンを連打しがちなの。',
            '私の場合は間食を我慢するだけでも大変だよ。',
            '小さな照明を買っちゃった。', '私も前に一つ持ってた気がする。',
            '珍しいからかごに入れたけど、持ち帰るのは大変だったよ。',
            '新作をカゴに入れたの。', '切符を切る日々を思い出すよ。',
            '壁に掛けたとき、絵みたいで笑っちゃった。',
            '今回は誘惑に負けてしまった。', '私も久しぶりに水泳をしたいな。',
            '時刻表ばかり見てる私には難しいよ。',
            'あの風の匂いを思い出すな。',
            '私なら小さいほう。昨日も買ったよ。'):
            with self.subTest(text=text):
                self.assertTrue(invented_life(text))
                self.assertFalse(persona_ok(text))
                self.assertFalse(speakable(text, text))

    def test_actual_preferences_conditions_and_quotes_stay(self):
        for text in ('私は窓ぎわの席が好き。', '私なら買ったあとで置く場所に困りそう。', '私なら普段使いを優先するよ。',
                     '私自身はつい山の向こうの海を想像しがちなんだ。',
                     '私は水色から氷を連想しがちだな。',
                     'もし買ったら、先に使い道を決めたいな。', '私なら、毎日使うものだから実用性を優先するよ。',
                     '「私は普段は現金派」と答えた人も多いね。',
                     '音が鳴ったら、今の私ならびっくりしちゃうかも。'):
            self.assertTrue(persona_ok(text), text)

    def test_two_true_facts_do_not_establish_a_sightline(self):
        seats = '最前列の料金は二万円だよ。普通の席は一万六千円。厨房は一階にあって、客席は二階だよ。'
        text = '最前列からだと職人の手さばきが見えそうで楽しみだよ。'
        for ref in (seats, seats+'別の会場では職人さんの手さばきが見えるよ。',
                    seats+'最前列から職人さんの手さばきは見えないよ。'):
            self.assertFalse(speakable(text, ref))
            self.assertFalse(speakable('最前列から職人さんの手元が見えるなら、どっちがいい？', ref, question=True))
        self.assertTrue(speakable(text, seats+'最前列からは職人さんの手さばきが見えるよ。'))
        self.assertTrue(speakable('私なら値段を優先して普通の席を選ぶよ。', seats))
        self.assertTrue(unsupported_premise('指定席は優先入場の特典もあるよ。', '自由席に優先入場の特典があるよ。指定席は二千円。'))
        self.assertTrue(unsupported_premise('「最前列」なら手元が見えるよ。', '自由席なら手元が見える。'))
        self.assertTrue(unsupported_premise('最前列から舞台が見えないよ。', '最前列から舞台が見える。'))
        self.assertTrue(unsupported_premise('最前列から舞台が見えるよ。', '最前列ではなく通路側から舞台が見える。'))
        self.assertTrue(unsupported_premise('二階席から職人の実演が見られるよ。', '二階席から職人の実演が見られるかどうかは未定。'))
        self.assertFalse(unsupported_premise('二階席から舞台は見えないよ。', '二階席からは舞台が見えない。'))
        self.assertTrue(unsupported_premise('最前列なら特典もあるね。',seats))
        self.assertTrue(unsupported_premise('最前列は一万六千円、普通の席が二万円だよ。',seats))
        self.assertFalse(unsupported_premise('最前列の料金は20,000円、普通の席は16,000円だよ。',seats))

    def test_drop_both_parts_but_keep_independent_news_and_report(self):
        fact = line('最前列は二万円だよ。')
        a = story('観光船の料金', fact.text)
        view = line('私なら差額を別の楽しみに取っておくよ。', 'view/0')
        q = line('最前列と通常の席ならどっち？', 'question/hook-radio')
        bad = line('最前列は職人の手元が見えそうだね。', 'view/answer-radio')
        self.assertEqual(finish_script(a, [(fact,view,q,bad)]), [(fact,view)])
        self.assertEqual(finish_script(a, [(fact,view),(q,),(bad,)]), [(fact,view)])
        good = replace(bad, text='私は空いている方を選ぶよ。')
        self.assertEqual(finish_script(a, [(fact,view),(q,),(good,)]), [(fact,view),(q,),(good,)])
        decision = dict(keep=[0], hold=False, drop_reports=[], exchange=True)
        block = dict(point='乗り物と他の楽しみの配分',anchor='0',speech=[view.text])
        script = dict(blocks=[block],question=q.text,answer=bad.text)
        for edited in (script, dict(script, answer='私の家に持ち帰るよ。'),
                       dict(script, question='最前列なら手元が見えるけど、どっちがいい？', answer='私は前が好き。')):
            rows, notes = assemble(a,(fact,),edited,decision,[])
            self.assertEqual([l.text for c in rows for l in c], [fact.text,view.text])
            self.assertNotIn('question',notes[0])

    def test_a_bad_last_sentence_does_not_destroy_an_independent_view(self):
        a = story('観光船の運賃', '観光船には料金の異なる座席があります。')
        fact = line('座席によって料金が違うんだ。')
        first = '街歩きにも予算を残したいから、私なら安いほうがいいな。'
        bad = '私も先週この船に乗った時に驚いたよ。'
        def render(lines):
            block = dict(point='街と船の予算配分', anchor='0', speech=lines)
            rows, notes = assemble(a,(fact,),dict(blocks=[block]),dict(keep=[0],hold=False,drop_reports=[]),[])
            return [item.text for ch in rows for item in ch]
        self.assertEqual(render([first, bad]), [fact.text, first])
        self.assertEqual(render([first, bad, 'だからその時の風も覚えてるよ。']), [fact.text])
        self.assertEqual(render(['一つだけ気になるんだけど。', bad]), [fact.text])

    @skipUnless(find_spec('numpy'), 'Audio fixture requires numpy.')
    def test_removed_question_does_not_turn_299_seconds_into_a_feature(self):
        from ravora.article_reading import measure_feature
        from io import BytesIO
        import wave
        a = story('週末の試験運行', '週末に試験運行を行う。')
        report,view = line('週末に試験運行をするよ。'),line('買い物に便利そうだね。', 'view/2')
        q,answer = line('乗るならいつ？','question/3'),line('私は夕方がいいな。','view/answer-4')
        def voice(text):
            data = BytesIO()
            with wave.open(data, 'wb') as clip:
                clip.setparams((1, 2, 8000, 8000, 'NONE', ''))
                clip.writeframes(bytes([64, 0])*8000)
            return text, {'duration': 1}, data.getvalue(), b''
        r, audio = measure_feature(a,[(report,view),(q,),(answer,)],voice,8,elapsed=297,max_seconds=300)
        self.assertTrue(r.brief)
        self.assertEqual(r.lines,(report,view))
        self.assertEqual(set(audio), {report.text,view.text})

    def test_repeat_in_a_different_register_and_changed_information(self):
        self.assertFalse(repeats('曇ったら、緑の毛糸で帽子を編むよ。',
                                 ['曇りの一日になったら、予定を変えて緑の毛糸で帽子を編むよ。']))
        for old,new in (
            ('普段使わなくても作業部屋の中には照明が必要だと答える人が多い。',
             '普段は使わなくても作業部屋には照明が欲しいみたい。'),
            ('港町では先月の3日に5.0ミリ、4日に6.5ミリの降水量を測ったそうだよ。',
             'ちなみに港町の先月は、3日に5.0ミリで4日は6.5ミリの雨だったみたい。'),
            ('先月も連休の初日と翌日は島の大部分で濃い霧が観測されたという記録があるよ。',
             '先月の連休も島の大部分で濃い霧が観測されたんだって。')):
            self.assertTrue(restates(new,[old]), new)
        self.assertFalse(restates('3日に5.0ミリで4日は8.0ミリの雨だった。',
                                   ['3日に5.0ミリで4日は6.5ミリの雨だった。']))
        self.assertFalse(repeats('普段は使わなくても作業部屋に照明は必要ない。',
                                 ['普段は使わなくても作業部屋に照明は必要。']))
        self.assertFalse(repeats('一日ずっと雨なら、台所で温かいお茶をゆっくり飲みたい。',
                                 ['一日ずっと雪なら、台所で温かいお茶をゆっくり飲みたい。']))
        self.assertFalse(repeats('台所で温かいお茶をゆっくり飲むのは三日だね。',
                                 ['台所で温かいお茶をゆっくり飲むのは二日だね。']))

    def test_removing_choice_preserves_other_content(self):
        q, a = line('どっち？','question/choice-0'),line('赤が好き。','view/choice-1')
        why, fact = line('明るいから。','view/choice-2'),line('新作が出たよ。')
        self.assertEqual(list(without_exchange([(fact,q,a,why),(q,a)])),[(fact,)])

    def test_vary_repeated_phrases_without_rewriting_attribution(self):
        recent = style_marks('もし晴れなら散歩かな。夜は絵を描いちゃうかも。')
        self.assertEqual(vary_aside('もし曇ったら、お茶を飲んじゃうかも。',recent),'曇ったら、お茶を飲んじゃいそうだな。')
        self.assertEqual(vary_aside('私なら紅茶を選ぶかな。',recent),'私なら紅茶を選びたいな。')
        self.assertEqual(vary_aside('どちらにするか迷うかも。',recent),'どちらにするか迷いそうだな。')
        for text in ('「もしかしたら、雨かも。」って言っていたよ。','もしかしたら晴れるね。','……あれ、そうだっけ。'):
            self.assertEqual(vary_aside(text,recent),text)
        self.assertNotIn('もし',style_marks('少し急かもしれないね。'))


class DeskSpeechTests(TestCase):
    def setUp(self):
        self.now=3000
        self.desk=DeskShow('news_tier',0,7200,clock=lambda:self.now)

    def select(self,title,item):
        self.desk.theme,self.desk.rule,entries=next(t.data for t in (board(SPECIALS[0][1]), *catalog())
                                                  if t.kind=='tier' and t.title==title)
        self.desk.items={name:(rank,detail) for name,rank,detail in entries}
        return self.desk._tier(item)

    def say(self,cue,draft,review=CLEAN):
        turn=DeskTurn(cue)
        report={}
        spoken=[o.speech for o in turn.outputs(Mock(side_effect=[draft,review]),report)]
        self.assertEqual(turn.chunks,len(spoken))
        self.assertEqual(spoken[turn.stamp_index],cue.announcement(turn.decision.value))
        return turn,report,''.join(spoken)

    def test_reject_inverse_assessments_even_when_the_review_would_pass(self):
        for title,item,bad_rank,why in [('三日坊主に優しい趣味','ギター','S','ケースを開ければ片付けの手間が消えるよ。'),
                                       ('未来から届く家電','昨日の天気予報機','A','明日の雨まで正確に予測できるね。')]:
            cue=self.select(title,item)
            self.assertNotIn(bad_rank,cue.allowed)
            turn,report,words=self.say(cue,dict(rank=bad_rank,before=why,after='道具はそのまま残っちゃう。',question='どれがいい？'))
            self.assertEqual(report['reason'],'TIER_RANK')
            self.assertNotIn(why,words)
            self.assertIn(turn.decision.value,('C','F'))

    def test_editor_rejects_inconsistent_fit_and_local_check_survives_an_unsafe_patch(self):
        cue=self.select('コンビニのホットスナック','からあげ')
        for verdict, draft in ((False,rank_a()), ('true',rank_a()), (True,rank_a()|dict(after='この条件を全く満たさないよ。'))):
            _,report,words=self.say(cue,draft,CLEAN|dict(fit=verdict))
            self.assertEqual(report['reason'],'TIER_CONTRADICTION')
            self.assertNotIn(draft['before'],words)
        _,report,words=self.say(cue,rank_a(),CLEAN|dict(extra='私も普段はこれを買ってるよ。'))
        self.assertNotIn('普段',words)

    def test_only_announced_board_names_can_follow_a_past_reference(self):
        cue=self.select('値引きに負けた買い物','謎の十点セット')
        draft=rank_a()|dict(rank='F',before='さっきの置き物より保管場所が必要だよ。')
        _,report,words=self.say(cue,draft)
        self.assertEqual(report['reason'],'TIER_UNHEARD')
        self.assertNotIn('置き物',words)
        placed=replace(cue,board=(('保存容器','A'),))
        self.assertFalse(unheard(placed,'さっきの保存容器より使い道がない。'))
        self.assertFalse(unheard(placed,'先ほど紹介した「保存容器」も小さいよ。'))
        self.assertTrue(unheard(placed,'さっきの保存容器棚より便利だよ。'))
        self.assertTrue(unheard(placed,'予備の鞄と比べてどっちがいい？'))
        self.assertTrue(unheard(placed,'さっきの置き物も保存容器も使い道がない。'))
        self.assertTrue(unheard(placed,'前回の保存場所ってどこだっけ。'))
        self.assertTrue(unheard(placed,'さっきの予備の鞄ならまだ使えるね。'))

    def test_similar_condition_is_cut_and_different_choice_survives(self):
        cue=self.select('三日坊主に優しい趣味','読書')
        first='曇り空のままだったら、私は予定を変えて緑の毛糸で帽子を編むよ。'
        draft=rank_a()|dict(after=first)
        _,report,words=self.say(cue,draft,CLEAN|dict(extra='曇ったら、緑の毛糸で帽子を編むよ。晴れなら海岸の絵を描くよ。'))
        self.assertEqual(report['source'],'model')
        self.assertEqual(words.count('緑の毛糸'),1)
        self.assertIn('晴れなら海岸の絵を描くよ。',words)
        self.assertFalse(repeats('もし晴れたら、緑の毛糸で帽子を編むよ。',[first]))

    def test_dont_restore_an_unheard_comparison_or_experience_for_length(self):
        cue=self.select('コンビニのホットスナック','からあげ')
        for before in ('我が家で食べたよ。好きだったな。','さっきの置き物よりいいね。少しお腹がすいた。',
                       'この条件には全く合わないよ。二度と選びたくないな。'):
            new='一口分ずつ分けるなら好きだな。'
            patch=CLEAN|dict(edits=[dict(field='before',old=before,new=new)])
            _,report,words=self.say(cue,rank_a()|dict(before=before),patch)
            self.assertEqual(report['source'],'model')
            self.assertIn(new,words)
            self.assertNotIn(before,words)

    def test_silent_interval_suppresses_model_and_stock_question_and_the_card(self):
        self.desk.question_played()
        self.now+=30
        cue=self.select('コンビニのホットスナック','からあげ')
        self.assertFalse(cue.ask_listener)
        self.assertFalse(cue.request()[1]['ask_listener'])
        for turn in (DeskTurn(cue,local=True),DeskTurn(cue)):
            report={}
            words=''.join(o.speech for o in turn.outputs(Mock(side_effect=[rank_a(),CLEAN]),report))
            self.assertNotIn('？',words)
            self.assertFalse(report['asked'])
        self.assertEqual(report['source'],'model')
        self.desk.begin(turn)
        self.desk.announce(turn,'audible')
        self.desk.finish(turn,True)
        self.assertEqual(self.desk.wait_until,self.now+3)
        self.assertFalse(self.desk.snapshot().question)
        self.now+=90
        self.assertTrue(self.desk.offer().desk_turn.cue.ask_listener)

    def test_participation_is_recent_and_short_wait_does_not_discard_a_response(self):
        self.assertEqual(self.desk.question_played(),6)
        self.now+=61
        self.assertFalse(self.desk.wants_question(news=True))
        self.desk.last_reply=self.now
        self.assertTrue(self.desk.wants_question(news=True))
        self.assertEqual(self.desk.question_played(),15)
        self.now+=46
        self.assertTrue(self.desk.wants_question())
        self.assertFalse(self.desk.wants_question(news=True))
        self.now+=134
        self.assertFalse(self.desk.participating)
        turn=self.desk.offer().desk_turn
        self.desk.begin(turn)
        list(turn.outputs(None,{}))
        self.desk.announce(turn,'rank')
        before=self.desk.last_question
        self.desk.finish(turn,False)
        self.assertEqual(self.desk.last_question,before)
        self.assertFalse(self.desk.snapshot().question)

    def test_timing_cannot_use_a_whole_paragraph_summary_to_shorten_an_ordinary_item(self):
        cue=self.select('三日坊主に優しい趣味','ギター')
        cue=replace(cue,board=(('写真','A'),),lead='次は、ギター！',ask_listener=False)
        before='押し入れの奥で眠る姿が目に浮かぶよ。ケースごと場所をとるから、辞めた後も部屋に残り続けるの。なんだかちょっと場所ふさぎだね。'
        after='写真の機材と同じように形が残るけれど、こっちはかさばり方がちょっと違う。レンズよりずっと大きくて隅に置けないよ。持ち運びやすさを優先するなら絶対に選ばないな。部屋の広さに余裕がないときは諦めたほうがいいよね。'
        draft=dict(rank='F',before=before,after=after,question='')
        review=CLEAN|dict(edits=[dict(field='after',old=after,new='写真よりずっとかさばるよ。置き場に困るね。')],
                          extra='借りて試すだけなら、部屋を空ける手間まで考えなくて済むね。')
        turn,report,words=self.say(cue,draft,review)
        self.assertEqual(report['source'],'model')
        self.assertIn('レンズ',words)
        self.assertTrue(30<=report['estimated_seconds']<=40)
        self.assertLessEqual(turn.chunks,8)
