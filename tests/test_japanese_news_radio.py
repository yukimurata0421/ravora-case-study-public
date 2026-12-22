from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from unittest import TestCase
from unittest.mock import Mock, patch

from ravora import japanese_news_radio as radio
from ravora.article_reading import EditionHeld, Line
from ravora.japanese_news_bank import Bank
from ravora.japanese_news_desk import grave, paragraphs
from ravora.japanese_news_edit import varied_delivery
from ravora.japanese_news_quality import numeric_text
from ravora.japanese_news_radio import (AirTime, assemble, candidates, complete_feature, excerpts, followup, include_previous,
                                        listener_choice, persona_ok, prepare_radio, propose, reports,
                                        restates, restrained, review_story, save, saved, speakable, unsupported_blame)
from test_japanese_news_bank import article, deep_article, DRAFT, REVIEW, SLOT, REPORT, PICKUP


class RadioTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.bank = Bank(Path(tmp.name)/'desk.sqlite3')
        self.a = replace(article(), retrieval=(('brief_slot', str(SLOT)),))
        self.fact = Line('discussion', 0, '市の交通局が週末の試験運行を始めたよ。', REPORT, '',
                         'ja-news/report/0', 'a'*64, self.a.expires)
        self.facts = (self.fact,)
        self.block = dict(anchor='0', point='平日に乗れない人の意見を優先', speech=['平日に乗れない人の意見を聞きたいな。'])
        self.story = dict(blocks=[self.block], question='朝と夕方ならどちらに乗ってみたい？',
                          answer='私は帰り道の選択肢が気になるな。')
        self.decision = dict(hold=False, drop_reports=[], keep=[0], exchange=True)

    def test_preparation_and_playout_use_identical_saved_decisions(self):
        self.bank.record(SLOT, PICKUP, SLOT-3000, 'ready', article())
        first = list(paragraphs(self.a, Mock(side_effect=[DRAFT, REVIEW]), self.bank))
        def model(purpose, *args):
            if purpose == 'ja_radio_write':
                return self.story
            if purpose == 'ja_radio_edit':
                return dict(self.story, blocks=[dict(self.block, index='0', report='')])
            if purpose == 'ja_radio_context':
                return dict(more=[], question='', answer='')
            self.assertEqual(purpose, 'ja_radio_review')
            return dict(risk='ordinary', exchange=True, **{b:b=='b0' for b in args[1]['blocks']})
        ask = Mock(side_effect=model)
        offline = Mock(side_effect=AssertionError('no generation during playback'))
        with patch('time.time', return_value=SLOT-600):
            self.assertEqual(prepare_radio(self.bank, SLOT, lambda a: ask, time.monotonic()+10), 1)
            self.assertEqual(prepare_radio(self.bank, SLOT, offline, time.monotonic()+10), 0)
        self.assertEqual(ask.call_count, 4)
        script = list(paragraphs(self.a, offline, self.bank))
        self.assertNotEqual(script, first)
        self.assertEqual(script, saved(self.bank, self.a, reports(self.a, first))[0])
        self.assertEqual([l.text for l in script[-1]], [self.story['question'], self.story['answer']])

    def test_repeated_point_stays_out_after_restart_and_cannot_leave_a_question(self):
        history = [dict(point=self.block['point'])]
        self.assertEqual(save(self.bank, self.a, self.facts, self.story, self.decision, history), 0)
        chapters, notes = saved(self.bank, self.a, self.facts)
        self.assertFalse(notes)
        self.assertEqual([l.check for c in chapters for l in c], ['ja-news/report/0/bulletin'])
        self.assertIsNone(saved(self.bank, self.a, (replace(self.fact, text='別の報道だよ。'),)))
        self.assertIsNone(saved(self.bank, replace(self.a, retrieval=(('brief_slot', str(SLOT+1)),)), self.facts))

    def test_repeated_question_does_not_erase_a_different_reason(self):
        chapters, notes = assemble(self.a, self.facts, self.story, self.decision,
                                   [dict(point='路線の距離と運賃の関係', question=self.story['question'])])
        self.assertEqual(notes, [dict(point=self.block['point'])])
        self.assertEqual(len(chapters), 2)

    def test_only_the_presenters_repetitive_delivery_is_shortened(self):
        words = '休日の混み方が気になるところだね。'
        report = replace(self.fact, text=words)
        view = replace(report, check='ja-news/view/radio-0-0')
        quote = replace(view, text='「試験運行」の結果が気になるところだね。')
        answer = replace(view, text='私なら夕方の便を選ぶよ。', check='ja-news/view/answer-radio')
        recent = ['私ならこの道を選ぶよ。', '運賃も気になるところ。']
        lines, = varied_delivery([(report,view,quote,answer)], recent)
        self.assertEqual([l.text for l in lines], [words,'休日の混み方が気になるな。',quote.text,'夕方の便を選ぶよ。'])
        self.assertEqual(list(varied_delivery([(view,answer)], [])), [(view,answer)])

    def test_report_echo_in_the_middle_drops_only_that_thought(self):
        facts = (replace(self.fact, text='交通局は試験運行を始める前に地域住民の意見を聞いたんだ。'),)
        echo = dict(self.block, point='住民の意見を聞くタイミング',
                    speech=['ここで気になったことがあるよ。', '試験運行を始める前に地域住民の意見を聞いたらしい。',
                            'それだけに次の一手が気になっちゃうな。'])
        original = dict(self.story, blocks=[echo, self.block])
        chapters, notes = assemble(self.a, facts, original, dict(self.decision,keep=[0,1]), [])
        self.assertEqual([n['point'] for n in notes], [self.block['point']])
        self.assertEqual(chapters[1][0].text, self.block['speech'][0])
        self.assertNotIn(echo['speech'][0], [l.text for ch in chapters for l in ch])

    def test_numeric_restatement_is_removed_without_losing_comparisons(self):
        report = 'ただ、一度出している企業の中では8割以上が続けるみたいで、続ける派とやめる派にはっきり分かれているんだよね。'
        echo = '面白いのは、出すと決めた企業の中では8割以上が続けることなんだよね。'
        self.assertTrue(restates(echo, [report]))
        self.assertFalse(restates(echo.replace('8割', '9割'), [report]))
        self.assertFalse(restates('一方で、出している企業の中では8割以上が続ける理由を聞きたいな。', [report]))
        self.assertFalse(restates('通常版のドレッシーな装いと、ちっこい版のメンバーカラーのニットは全然雰囲気が違うよね。',
                                  ['通常版のドレッシーな装いと、ちっこい版のメンバーカラーのニットが発表されたよ。']))
        facts = (replace(self.fact, text=report),)
        block = dict(self.block, speech=[echo, '一度やめてから再開するきっかけが気になるな。'])
        story = dict(self.story, blocks=[block])
        self.assertEqual(candidates(self.a, facts, story)['blocks'][0]['speech'], block['speech'][1:])
        chapters, notes = assemble(self.a, facts, story, self.decision, [])
        self.assertEqual([l.text for ch in chapters for l in ch], [report])
        self.assertFalse(notes)

    def test_unverified_blame_cannot_reenter_via_saved_script_or_answer(self):
        text = 'その場しのぎの補修だけで済ませたのかもしれないね。'
        self.assertTrue(unsupported_blame('整備が不十分だったんじゃないかな。', self.fact.text))
        self.assertFalse(unsupported_blame('点検不足が原因だったそうだよ。', '市は点検不足が原因だと発表した。'))
        self.assertFalse(unsupported_blame('前回の後でどんな対策をしたのか気になるな。', self.fact.text))
        story = dict(self.story, blocks=[dict(self.block, speech=[text])])
        self.assertEqual(save(self.bank, self.a, self.facts, story, self.decision, []), 0)
        chapters, notes = saved(self.bank, self.a, self.facts)
        self.assertEqual([l.text for ch in chapters for l in ch], [self.fact.text])
        self.assertFalse(notes)
        chapters, notes = assemble(self.a, self.facts, dict(self.story, answer=text), self.decision, [])
        self.assertNotIn('question', notes[0])
        self.assertEqual(len(chapters), 2)

    def test_multiple_previously_reported_percentages_are_not_a_new_observation(self):
        reports = ['年賀状を出さない企業は67.3%に達したよ。', '一度出した企業では8割以上が続けるみたいだね。']
        echo = '出さない企業が67.3%に達する一方で、出すと答えた中では8割以上が続けるっていうのが面白いよね。'
        self.assertTrue(restates(echo, reports))
        self.assertTrue(restates('八割が続けるのに、出さない企業は６７．３パーセントなんだね。', reports))
        self.assertFalse(restates(echo, reports[:1]))
        self.assertFalse(restates(echo.replace('8割', '9割'), reports))
        self.assertFalse(restates('67.3%と8割は調査対象が違うから単純に比べられないね。', reports))
        self.assertTrue(unsupported_blame('続ける側は固い意志で残そうとしているよ。', ''.join(reports)))
        facts = tuple(replace(self.fact, text=text, check=f'ja-news/report/{i}') for i, text in enumerate(reports))
        novel = '今回は見送った会社が、来年はどうするのかも気になるな。'
        block = dict(self.block, speech=[echo, novel])
        story = dict(self.story, blocks=[block])
        self.assertEqual(candidates(self.a, facts, story)['blocks'][0]['speech'], [novel])
        rejected = {}
        chapters, notes = assemble(self.a, facts, story, self.decision, [], rejected=rejected)
        self.assertEqual(rejected, {0: 'echo'})
        self.assertFalse(notes)
        self.assertEqual([l.text for ch in chapters for l in ch], reports)
        chapters, notes = assemble(self.a, facts, dict(self.story, answer=echo), self.decision, [])
        self.assertNotIn('question', notes[0])
        self.assertEqual(len(chapters), 2)

    def test_no_viewing_memories_or_quiz_with_a_ready_answer(self):
        self.assertFalse(persona_ok('試合を見たときに、あの迫力に驚いたよ。'))
        self.assertTrue(persona_ok('試合を見た人たちの反応も気になるね。'))
        quiz = dict(self.story, question='乗る前に見落としがちなことって何だと思う？')
        chapters, notes = assemble(self.a, self.facts, quiz, self.decision, [])
        self.assertNotIn('question', notes[0])
        self.assertEqual(len(chapters), 2)

    def test_emergency_never_becomes_a_personal_story(self):
        for title in ('転覆し男性が意識不明の重体', '船から救助された人が心肺停止'):
            with self.assertRaises(EditionHeld):
                list(paragraphs(deep_article(title=title), Mock(side_effect=AssertionError)))
        script, notes = assemble(deep_article(title='竜巻のおそれ'), self.facts, self.story, self.decision, [])
        self.assertFalse(notes)
        self.assertTrue(script[0][0].check.endswith('/bulletin'))

    def test_joking_self_description_does_not_silence_real_victim_reports(self):
        def story(text, title='お笑いのコンビがラジオで共演'):
            a = deep_article(title=title)
            return replace(a, source_sections=((title, text, REPORT, '放送局'),))
        joke = '二人は自分たちが被害者同盟だと冗談交じりに語っていたよ。'
        self.assertFalse(grave(story(joke)))
        self.assertTrue(restrained(story(joke)))
        self.assertFalse(speakable('イジメられたのがきっかけなんだ。', 'よくイジられたと話したよ。'))
        self.assertFalse(persona_ok('映像で見てもかなり痺れるよね。'))
        self.assertTrue(grave(story(joke+'別の被害者も証言した。')))
        self.assertTrue(grave(story(joke+'警察が経緯を調べている。')))
        self.assertTrue(grave(story(joke, '被害者の人たちがお笑い番組の問題を訴えた')))
        self.assertTrue(grave(story('被害者が冗談として扱われたと語った。')))
        self.assertTrue(grave(story(joke+'搬送された人は意識不明の重体。')))

    def test_separate_source_keys_and_atomic_context(self):
        source = excerpts(self.a, self.facts)['0'][2]
        point = dict(ref='0', evidence=source, report=source, point='週末だけの調査の限界',
                     speech=['通勤時間の混み具合が気になるな。'])
        story = dict(self.story, blocks=[point])
        cue = '市は利用者の声を聞いてから、本格運行を決めるそうだよ。'
        def ask(purpose, prompt, data, schema, *args):
            self.assertEqual(purpose, 'ja_radio_context')
            self.assertEqual(data['context'], {'source0': source})
            self.assertEqual(schema['properties']['cue']['required'], ['source0'])
            return dict(cue=dict(source0=cue), more=[], question='', answer='')
        revised = followup(self.a, self.facts, story, ask)
        checked = candidates(self.a, self.facts, revised)
        chapters, notes = assemble(self.a, self.facts, checked, self.decision, [])
        self.assertTrue(notes)
        self.assertEqual([l.text for l in chapters[1]], [cue, *point['speech']])
        self.assertEqual(chapters[1][0].evidence_sha256, chapters[1][1].evidence_sha256)
        for bad in ['', source, '別の試合が始まったんだ。', '運行は1234人で始めるんだって。']:
            raw = dict(cue=dict(source0=bad), more=[], question='', answer='')
            edited = followup(self.a, self.facts, story, Mock(return_value=raw))
            self.assertFalse(edited['blocks'])
        with self.assertRaises(LookupError):
            followup(self.a, self.facts, story, Mock(return_value=dict(raw, cue={'0':cue})))

    def test_replay_does_not_allow_unheard_information_even_if_a_block_was_approved(self):
        source = excerpts(self.a, self.facts)['0'][2]
        for ref in ('0','mistaken-source'):
            attempt = dict(self.block, evidence=source, ref=ref, report='')
            story = dict(self.story, blocks=[attempt])
            self.assertFalse(candidates(self.a, self.facts, story)['blocks'])
            script, notes = assemble(self.a, self.facts, story, self.decision, [])
            self.assertFalse(notes)
            self.assertTrue(script[0][0].check.endswith('/bulletin'))

    def test_a_thousand_characters_is_not_a_five_minute_feature(self):
        a = replace(self.a, planned_minutes=10)
        data = dict(blocks=[])
        body = replace(self.fact, text='異なる事実。'*200)
        self.assertTrue(radio.feature_sources(a,self.facts,data,[(body,)]))
        self.assertFalse(radio.feature_sources(a,self.facts,data,[(body,)*3]))
        self.assertFalse(radio.feature_sources(self.a,self.facts,data,[(body,)]))
        pair = replace(body,check='ja-news/view/answer-radio')
        self.assertTrue(radio.feature_sources(a,self.facts,data,[(body,pair,pair)]))

    def test_feature_addition_must_pass_its_own_review_and_cannot_restore_the_question(self):
        feature = replace(self.a, planned_minutes=10)
        facts = (replace(self.fact, check='ja-news/report/what-0'),)
        block = dict(ref='0', report='市は利用者の声を聞いてから、本格運行を決めるそうだよ。',
                     point='本格運行とアンケートの関係', speech=['朝の便と夕方の便で違いがありそうだね。'])
        decision = dict(self.decision, keep=[])
        for admitted in (True, False):
            ask = Mock(side_effect=[dict(blocks=[block]), dict(risk='ordinary', exchange=True, b0=admitted)])
            s, v = complete_feature(feature, facts, self.story, decision, [], ask)
            chapters, notes = assemble(feature, facts, s, v, [])
            self.assertEqual(len(notes), int(admitted))
            self.assertFalse(v['exchange'])
            self.assertEqual(len(chapters), 1 + int(admitted))
            self.assertEqual([c.args[0] for c in ask.call_args_list], ['ja_radio_feature','ja_radio_review'])
        for ask in (Mock(side_effect=LookupError), Mock(return_value=dict(blocks=[dict(block, ref='999')]))):
            self.assertEqual(complete_feature(feature, facts, self.story, decision, [], ask), (self.story, decision))
        used = dict(self.story, blocks=[block])
        ask = Mock(side_effect=AssertionError)
        self.assertEqual(complete_feature(feature, facts, used, decision, [], ask), (used, decision))
        self.assertEqual(complete_feature(self.a, self.facts, self.story, decision, [], ask), (self.story, decision))

    def test_individual_review_has_no_feature_flag_or_free_report_indices(self):
        def reviewer(purpose, prompt, data, schema, *args):
            self.assertEqual(purpose, 'ja_radio_review')
            self.assertNotIn('feature', data)
            self.assertEqual(set(schema['required']), {'risk','exchange','b0'})
            return dict(risk='ordinary', exchange=True, b0=True)
        v = review_story(replace(self.a, planned_minutes=10), self.facts, self.story, [], reviewer)
        self.assertEqual((v['hold'], v['keep'], v['drop_reports']), (False, [0], []))
        for risk in ('emergency', 'victim'):
            ask = Mock(return_value=dict(risk=risk, exchange=True, b0=True))
            held = review_story(self.a, self.facts, self.story, [], ask)
            self.assertEqual((held['hold'], held['keep'], held['exchange']), (True, [], False))
        for extra in (dict(drop_reports=[0]), dict(b1=False), dict(risk='unknown'), dict(b0=1)):
            ask = Mock(return_value={**dict(risk='ordinary', exchange=True, b0=True), **extra})
            with self.assertRaises(LookupError):
                review_story(self.a, self.facts, self.story, [], ask)

    def test_existing_questions_are_candidates_and_quizzes_are_not(self):
        self.assertFalse(listener_choice('試合の勝因はどこにあると思う？'))
        self.assertFalse(listener_choice('一番の理由はなんだと思う？'))
        self.assertTrue(listener_choice('乗るなら朝と夜のどっちがいい？'))
        lines = tuple(replace(self.fact, text=t, check='ja-news/'+role) for t,role in (
            ('乗るなら朝と夜のどっちがいい？','question/hook-0'),
            ('私は朝の乗り継ぎが気になるな。','view/answer-1'),
            ('もし私が準備を任されたら必ず確認するよ。','view/prepare-0')))
        story = dict(self.story, question='今後の課題は？', answer='費用だよ。')
        revised = include_previous(self.a, self.facts, story, [lines])
        self.assertEqual((revised['question'],revised['answer']), (lines[0].text,lines[1].text))
        self.assertEqual(revised['blocks'], self.story['blocks'])
        result, _ = assemble(self.a, self.facts, revised, dict(self.decision,exchange=False), [])
        self.assertFalse(any('/question/' in l.check for c in result for l in c))

    def test_no_human_biography_or_generic_management_templates(self):
        for text in ['私の仕事では後輩にも伝える。', '私の家計も気になるな。', 'もし私が準備を任されたら確認するよ。',
                     '私はテスト勉強の合間に聴いていたよ。', '「頑張れ」よりも焦らなくていいと言いたい。']:
            self.assertFalse(persona_ok(text))
        self.assertTrue(persona_ok('「私の家計」という見出しは面白いね。'))
        self.assertEqual(numeric_text('家计と勝負の行を見守る.', ''), '家計と勝負の行方を見守る。')

    def test_heading_and_repeated_lead_are_not_spoken(self):
        lead = replace(self.fact, text='週末の運行の背景について。')
        recap = replace(self.fact, check='ja-news/report/views-recap', text='試験運行のことだよ。')
        self.assertEqual(reports(self.a, [(self.fact, lead, recap, self.fact)]), self.facts)
        row = dict(self.block, speech=[self.fact.text] + self.block['speech'])
        result = candidates(self.a, self.facts, dict(self.story, blocks=[row]))
        self.assertEqual(result['blocks'][0]['speech'], self.block['speech'])

    def test_a_reordered_recap_does_not_displace_a_distinct_view(self):
        facts = (replace(self.fact, text='前半42分にヘディングで同点ゴールを決めたよ。'),)
        speech = ['前半42分の同点ゴールはすごかったよね。', '次に警戒したいのは逆サイドの空き方かな。']
        story = dict(self.story, blocks=[dict(self.block, speech=speech)], answer='私なら迷わず最後まで守る方を選ぶよ。')
        result = candidates(self.a, facts, story)
        self.assertEqual(result['blocks'][0]['speech'], speech[1:])
        self.assertEqual(result['answer'], '最後まで守る方を選ぶよ。')
        self.assertFalse(persona_ok('カウンターで形勢を逆転したシーンは本当に鳥肌が立ったよ。'))
        self.assertTrue(persona_ok('あの場面はマークを外す動きに注目したいな。'))

    def test_invalid_supplement_does_not_pass_as_a_valid_exchange(self):
        for field in ('question', 'answer'):
            raw = dict(more=[], question='', answer='')
            raw[field] = ['不正な形式']
            with self.assertRaises(LookupError):
                followup(self.a, self.facts, self.story, Mock(return_value=raw))

    def test_an_unknown_source_or_invented_amount_cannot_be_read(self):
        self.assertTrue(excerpts(deep_article(), self.facts))
        for block in (dict(self.block, anchor='999'), dict(self.block, speech=['料金は4500円だよ。'])):
            _, notes = assemble(self.a, self.facts, dict(self.story, blocks=[block]), self.decision, [])
            self.assertFalse(notes)

    def test_incomplete_structured_responses_do_not_count_as_approval(self):
        with self.assertRaises(LookupError):
            propose(self.a, self.facts, Mock(return_value=dict(blocks=[None])))
        with self.assertRaises(LookupError):
            review_story(self.a, self.facts, self.story, [], Mock(return_value=dict(article0=dict(b0=True))))
        with self.assertRaises(EditionHeld):
            save(self.bank, self.a, self.facts, self.story, dict(self.decision, hold=True), [])
        with self.assertRaises(EditionHeld):
            saved(self.bank, self.a, self.facts)

    def test_editor_stops_before_airtime(self):
        with patch('time.time', return_value=SLOT-239):
            self.assertEqual(prepare_radio(self.bank, SLOT, Mock(side_effect=AssertionError), time.monotonic()+1), 0)

    def test_sport_order_uses_played_time_and_preserves_inventory(self):
        mix = AirTime()
        sport = deep_article(title='野球の試合')
        other = replace(self.a, edition=replace(self.a.edition, url=REPORT+'2'))
        mix.add(sport, 0)
        self.assertEqual(mix.order((sport, other)), (sport, other))
        mix.add(sport, 25)
        self.assertEqual(mix.order((sport, other)), (other, sport))
        self.assertEqual(mix.order((sport,)), (sport,))
        mix.add(other, 75)
        self.assertEqual(mix.order((other, sport)), (sport, other))
