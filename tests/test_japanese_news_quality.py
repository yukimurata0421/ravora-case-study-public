from dataclasses import replace
from unittest import TestCase

from ravora.article_reading import EditionHeld, Line
from ravora.japanese_news_edit import varied_delivery
from ravora.japanese_news_quality import check_reports, conversational, finish_script, numbers, numeric_text
from test_japanese_news_bank import article, REPORT


def story(title, body, deep=False):
    base = article()
    return replace(base, edition=replace(base.edition, title=title), planned_minutes=10 if deep else 0,
                   source_sections=((title, body, REPORT, '放送局'),))


def line(text, check='report/0'):
    return Line('discussion', 0, text, REPORT, '試験', 'ja-news/'+check, 'a'*64, desk_note='元の表示')


class EditorialTests(TestCase):
    def test_same_conclusion_across_chapters_preserves_alternative_and_pair(self):
        article = story('試合', '試合をしたよ。')
        lead = line('最終ゲームで私ならこの競り合いでどう点をもぎ取るか悩んでしまうな。')
        repeated = line('接戦だから私なら終盤の数点をどう取るかで迷ってしまうな。','view/why-2')
        change = line('もしあと一点なら、私なら守りに回るよ。','view/why-3')
        question = line('どっちがいい？','question/choice-0')
        answer = line(repeated.text,'view/answer-1')
        self.assertEqual(finish_script(article,[(lead,),(repeated,change),(question,answer)]),
                         [(lead,),(change,),(question,answer)])

    def test_feature_register_and_japanese_spelling_keep_quotations(self):
        self.assertEqual(numeric_text('「家计」の表記と家计の話。',''),'「家计」の表記と家計の話。')
        self.assertEqual(conversational('手法が興味深い。'),'手法が気になるな。')
        self.assertEqual(conversational('そこは資料の範囲外だ。'),'そこは今の情報だけじゃ分からないね。')
        self.assertEqual(conversational('「手法が興味深い。」'),'「手法が興味深い。」')
    def test_multiplier_repair_needs_the_exact_cited_value(self):
        original = line('前年の一端四倍だよ。')
        for body in ['前年の11.4倍', '前年比1.6倍', '増えた']:
            with self.assertRaises(EditionHeld):
                finish_script(story('利用者数', body), [(original,)])
        revised = finish_script(story('利用者数', '前年比１．４倍'), [(original,)])[0][0]
        self.assertEqual((revised.text, revised.desk_note), ('前年の1.4倍だよ。', ''))
        self.assertEqual(original.text, '前年の一端四倍だよ。')

    def test_mixed_digits_and_typos_do_not_change_ordinals_or_decimal_precision(self):
        self.assertEqual(numeric_text('六二〇０億円、二七万件、二五万件、百二十名、950.40円。', ''),
                         '6200億円、27万件、25万件、百二十名、950.40円。')
        self.assertEqual(numeric_text('慣り親しんだ安心感がすごいて大きな反響に。', ''),
                         '慣れ親しんだ安心感がすごいって大きな反響に。')
        self.assertEqual(numbers('百六十一キロ、年四回、二十七万件、4,700勝'), '161キロ、年4回、27万件、4700勝')

    def test_scale_and_approximation_are_distinct(self):
        a = story('金額', '6,200億円、27万件、711億円、1528億1700万円')
        check_reports(a, [line('6200億円と27万件、約七百億円と約1528億円。')])
        for text in ('620億円。', '700億円。', '約800億円。', '27万円。'):
            with self.assertRaises(EditionHeld):
                check_reports(a, [line(text)])

    def test_single_goal_cannot_be_two_different_team_goals(self):
        a = story('試合', '前半に3点目、後半には4点目を決めた。')
        first = line('放送局によると、72分に3点目を決めたよ。')
        with self.assertRaises(EditionHeld):
            check_reports(a, [first, line('これでチームの勝利を決定づける4点目をもたらしたそうだよ。')])
        with self.assertRaises(EditionHeld):
            check_reports(a, [line('5点目を決めたよ。')])
        check_reports(a, [line('前半には3点目が入ったよ。'), line('後半には4点目が入ったよ。')])

    def test_milestone_survives_editing_and_time_cut(self):
        a = story('武豊、史上初JRA通算4,700勝', '武豊が通算4700勝を達成。', True)
        lead = line('放送局によると武豊騎手が通算4700勝を達成したよ。', 'report/what-0')
        recap = line('武豊騎手は通算4600勝を達成していたよ。', 'report/background-0')
        check_reports(a, [lead, recap])
        for lines in ([recap], [replace(lead, text='通算4700勝を達成したよ。')],
                      [replace(lead, text='武豊騎手が今回の節目を迎えたよ。'), recap]):
            with self.assertRaises(EditionHeld):
                check_reports(a, lines)

    def test_equivalent_honorific_and_attributed_short_name(self):
        check_reports(story('桑田真澄氏が登場', '桑田真澄氏が登場した。'), [line('桑田真澄さんが登場したよ。')])
        check_reports(story('ANAが発表', '全日本空輸（ANA）が発表した。'), [line('全日空から発表があったよ。')])

    def test_deep_voice_keeps_quotes_and_hearsay(self):
        self.assertEqual(conversational('「私は行きます」と伝えています。'), '「私は行きます」と伝えているよ。')
        self.assertEqual(conversational('「俺は行きます。」'), '「俺は行きます。」')
        self.assertEqual(conversational('選んだそうです。'), '選んだそうだよ。')
        self.assertEqual(conversational('出場停止も重なっていた。'), '出場停止も重なっていたんだ。')
        a = story('試合', '試合の予定')
        with self.assertRaises(EditionHeld):
            finish_script(a, [(line('試合があるよ。'), line('俺なら見に行くよ。', 'view/1'))])

    def test_repeated_amount_does_not_remove_new_evidence_or_question(self):
        a = story('抽選会', '先着100名、その後は20名が対象。', True)
        parts = [(line('抽選で100名に当たるそうです。', 'report/what-0'),),
                 (line('百名の枠があるんだ。', 'view/views-1'),
                  line('当選者は100名だね。', 'view/views-2'),
                  line('次は100名から20名に変わるよ。', 'view/views-3')),
                 (line('100名なら参加する？', 'question/choice-0'), line('私なら参加するよ。', 'view/choice-1'))]
        revised = finish_script(a, parts)
        self.assertEqual([len(c) for c in revised], [1, 2, 2])
        self.assertIn('20名', revised[1][-1].text)
        self.assertEqual(revised[-1], parts[-1])

    def test_google_frequency_is_bounded_without_losing_article(self):
        trend = line('日本のGoogleトレンドに入っていたよ。', 'report/trend')
        main = line('放送局によると、試験運行が始まるよ。')
        chapters = [(trend,), (main,)]
        self.assertEqual(list(varied_delivery(chapters, [trend.text]+['話題']*19)), [(main,)])
        self.assertEqual(list(varied_delivery(chapters, [trend.text]+['話題']*20)), chapters)
