"""放送枠を指定した日本語の特集。外部接続なしで原文と見解の対応を検査する。"""
from dataclasses import replace
import json
from hashlib import sha256
from unittest import TestCase
from unittest.mock import Mock, patch

from ravora.article_reading import EditionHeld, Line
from ravora.japanese_news_desk import deep_chapters
from ravora.japanese_news_edit import distinct_chapters, newsroom_ask
from ravora.japanese_news_evidence import planned_feature
from ravora.luna_brief import feature_writer, finish_feature, _review, _sequence
from ravora.luna_news import _validate, delivery, encode
from ravora.news_followup import S, shape
from test_japanese_news_bank import article, SLOT


OPENING = '図書館は駅前に返却ポストを増やすと発表しました。'
BASIS = '図書館の返却ポストは閉館後も利用でき、職員は「いつでもご利用ください」と話しています。'
DETAIL = '図書館の閉館時刻は午後7時のままです。'
VIEW = '私は、駅前の返却ポストにひかれます。'
WHY = '図書館の閉館時刻を過ぎても、駅前の返却ポストで本を返せるからです。'


def feature():
    sample = article()
    sections = (('図書館', OPENING+DETAIL+BASIS, sample.edition.url, '放送局'),)
    return planned_feature(replace(sample, source_sections=sections, planned_minutes=10), slot=SLOT)


def line(text, role, span=BASIS):
    url = feature().edition.url
    return Line('discussion', 0, text, url, '図書館', 'ja-news/'+role,
                sha256((url+'\n'+span).encode()).hexdigest(), SLOT+7200)


def ask_view(ask, *, sources=None):
    docs = sources if sources is not None else [dict(id='7', excerpts={'7-1': BASIS, '7-2': '」と話す。'})]
    data = dict(topic='図書館', chapter='ray', earlier=[], sources=docs, broadcast_jst='2026-12-24T19:00+09:00')
    return feature_writer(ask)('ja_deep_write', '元の指示', data, {}, 2400, .6)


def opinion(speech=VIEW+WHY, left='返却ポスト', right='閉館後'):
    return dict(idea=dict(left=left, right=right, speech=speech))


class SourceChoice(TestCase):
    def plan(self, **changes):
        original = dict(what=['0-1'], background=['0-1', '0-2'], impact=['0-3'], views=['0-4'],
                        ray=['0-1', '0-2', '0-3', '0-4'], extra=[], omit=['0-3'], conflicts=['0-4'])
        original.update(changes)
        data = dict(broadcast_jst='at', sources=[dict(id='0', excerpts={f'0-{i}': BASIS for i in range(1, 5)})])
        schema = shape(**{k: dict(type='array', items=S) for k in original})
        def reply(stage, prompt, material, form, tokens, temp):
            self.assertEqual(form['properties']['ray']['items']['pattern'], '^[0-9]+-[0-9]+$')
            _validate(form, original)
            return original
        return feature_writer(reply)('ja_deep_plan', '', data, schema, 1500, 0), original

    def test_protect_opening_and_free_one_specific_scene(self):
        result, original = self.plan()
        self.assertEqual(result['background'], ['0-1'])
        self.assertEqual(original['background'], ['0-1','0-2'])
        self.assertEqual(result['ray'][0], '0-2')
        for k in ('what', 'impact', 'views', 'conflicts', 'omit'):
            self.assertEqual(original[k], result[k])

    def test_plan_with_free_text_is_not_a_reference(self):
        self.assertIsNone(self.plan(what=['0-1：本文'])[0])

    def test_no_candidate_is_not_a_reason_to_restore_an_exclusion(self):
        result, original = self.plan(ray=['0-1','0-3','0-4'], conflicts=['0-2','0-4'])
        self.assertEqual(result, original)

    def test_unplanned_briefs_and_editorial_checks_unchanged(self):
        for stage in ('ja_news_write','ja_deep_review','ja_deep_sequence','ja_radio_write','ja_deep_write'):
            with self.subTest(stage=stage):
                data = {'chapter':'ray'} if stage == 'ja_deep_write' else {'broadcast_jst':'at'}
                args = (stage,'original',data,{},800,.1)
                ask = Mock()
                self.assertIs(feature_writer(ask)(*args), ask.return_value)
                ask.assert_called_once_with(*args)

    def test_only_one_standalone_source_and_provider_schema(self):
        ask = Mock(return_value=opinion())
        result = ask_view(ask)
        data, schema = ask.call_args.args[2:4]
        self.assertEqual(data['sources'][0]['excerpts'], {'7-1': BASIS})
        _validate(schema, ask.return_value)
        self.assertEqual(len(result['lines']), 12)
        rows = [x for x in result['lines'] if x]
        self.assertEqual([v['speech'] for v in rows], [VIEW, WHY])
        self.assertTrue(all(v['anchor']=='7-1' and v['source']=='7' and v['kind']=='view' for v in rows))
        self.assertEqual(ask.call_count, 1)

    def test_multiple_sources_remain_bound_to_original_id(self):
        docs = [dict(id='7',excerpts={'7-1':OPENING}), dict(id='2',excerpts={'2-0':BASIS})]
        ask = Mock(return_value=opinion())
        result = ask_view(ask,sources=docs)
        self.assertEqual(ask.call_args.args[2]['sources'], [docs[1]])
        self.assertEqual(result['lines'][1]['source'],'2')

    def test_quotes_do_not_split_or_relabel_the_statement(self):
        text = '「いつでも。そう言えるの？」という疑問が浮かびます。'
        result = ask_view(Mock(return_value=opinion(text+WHY)))
        self.assertEqual([r['speech'] for r in result['lines'] if r], [text, WHY])

    def test_incomplete_unsafe_and_unbound_opinions_are_held(self):
        for reply in (None, {'idea': None}, opinion(left='未記載'), opinion(right='返却'),
                      opinion(left=''), opinion(right='返却ポスト')):
            self.assertIsNone(ask_view(Mock(return_value=reply)))
        for speech in (VIEW, VIEW+'続き', '「未完。'+WHY, VIEW*17, '映像を見て思いました。'+WHY):
            self.assertIsNone(ask_view(Mock(return_value=opinion(speech))))
        ask = Mock()
        self.assertIsNone(ask_view(ask,sources=[]))
        self.assertIsNone(ask_view(ask,sources=[dict(id='1',excerpts={'1-3':'」と話した。'})]))
        self.assertIsNone(ask_view(ask,sources=[dict(id='7',excerpts={'7-1':BASIS})]*2))
        ask.assert_not_called()

    def test_different_speakers_do_not_share_the_writing_prompt(self):
        statement = '司書は「来月に備えて準備を始めます」と話し、館長は「最初に営業時間を延ばして、利用者の声を聞いてから場所を決めます」と説明しました。'
        chapter = '館長は'+statement.split('館長は')[1]
        ask = Mock(return_value=opinion(left='営業時間', right='利用者の声'))
        result = ask_view(ask, sources=[dict(id='1', excerpts={'1-7': statement})])
        self.assertEqual(ask.call_args.args[2]['sources'][0]['excerpts'], {'1-7': chapter})
        self.assertEqual(result['lines'][0]['anchor'], '1-7')
        ask.return_value = opinion(left='来月', right='利用者の声')
        self.assertIsNone(ask_view(ask, sources=[dict(id='1', excerpts={'1-7': statement})]))

    def test_unsupported_figure_and_quotation_never_reach_review(self):
        data = dict(chapter='what', broadcast_jst='at',
                    sources=[dict(id='1', excerpts={'1-2': DETAIL})])
        good = '閉館は午後7時です。'
        samples = (good, '閉館は午後8時です。', '「休業」と明かしました。')
        ask = Mock(return_value={'facts': [dict(anchor='1-2', speech=x) for x in samples]})
        result = feature_writer(ask)('ja_deep_write', '', data, {}, 1600, .1)
        self.assertEqual([r['speech'] for r in result['lines'] if r], [good])

    def test_transport_errors_are_not_retried(self):
        ask = Mock(side_effect=TimeoutError)
        with self.assertRaises(TimeoutError):
            ask_view(ask)
        ask.assert_called_once()


class CheckedView(TestCase):
    def setUp(self):
        self.article = feature()
        self.report = line(OPENING, 'report/what-0',OPENING)
        self.opinion = line(VIEW, 'view/ray-0')
        self.reason = line(WHY, 'view/ray-1')
        self.rows = [(self.report,), (self.opinion,self.reason)]

    def test_noun_overlap_cannot_split_a_reviewed_pair(self):
        self.assertLess(sum(len(ch) for ch in distinct_chapters(self.rows)), 3)
        out = finish_feature(self.article, self.rows)
        self.assertEqual([row.check for row in out[-1]], [self.opinion.check, self.reason.check])

    def test_polite_ending_does_not_restore_other_changes(self):
        original = '私は、この時間に返せる便利さで選びます。'
        lines = [(self.report,), (replace(self.opinion, text=original), self.reason)]
        result = finish_feature(self.article, lines)
        self.assertEqual(result[-1][0].text, original)
        corrected = replace(self.opinion, text='私は、返す場所で選ぶよ。')
        with patch('ravora.japanese_news_quality.finish_script',
                   return_value=[(self.report,), (corrected, self.reason)]):
            self.assertEqual(finish_feature(self.article, lines)[-1][0].text, corrected.text)

    def test_reviewed_polite_report_is_retained(self):
        report = replace(self.report, text='図書館は駅前に返却ポストを増やすと発表しました。')
        out = finish_feature(self.article, [(report,), self.rows[1]])
        self.assertEqual(out[0][0].text, report.text)

    def test_opening_must_survive_as_well_as_the_reason(self):
        secondary = line(DETAIL, 'report/what-1', DETAIL)
        with self.assertRaises(EditionHeld):
            finish_feature(self.article, [(secondary,), self.rows[1]])
        with patch('ravora.japanese_news_quality.finish_script',
                   return_value=[(secondary,), self.rows[1]]), self.assertRaises(EditionHeld):
            finish_feature(self.article, [(self.report,secondary), self.rows[1]])

    def test_no_dangling_reason_after_last_filter(self):
        with patch('ravora.japanese_news_quality.finish_script', return_value=[(self.report,),(self.reason,)]):
            with self.assertRaises(EditionHeld):
                finish_feature(self.article,self.rows)

    def test_real_duplicates_do_not_make_a_pair(self):
        for speech in (VIEW,VIEW.replace('ひかれます','ひかれますね'),OPENING):
            with self.subTest(text=speech), self.assertRaises(EditionHeld):
                finish_feature(self.article,[(self.report,), (self.opinion,replace(self.reason,text=speech))])

    def test_same_subject_with_different_evidence_is_not_a_pair(self):
        other = line(WHY, 'view/ray-1', OPENING)
        with self.assertRaises(EditionHeld):
            finish_feature(self.article, [(self.report,), (self.opinion,other)])

    def test_question_alone_does_not_supply_a_judgment(self):
        question = line('駅にあると便利かしら？', 'question/ray-0')
        with self.assertRaises(EditionHeld):
            finish_feature(self.article, [(self.report,), (question,self.reason)])

    def test_duration_is_distinct_from_time_of_day(self):
        for text in ('閉館までは7時間もあります。', '閉館までは７時間もあります。'):
            item = line(text, 'report/what-0', DETAIL)
            with self.subTest(text=text), self.assertRaises(EditionHeld):
                finish_feature(self.article,[(item,),self.rows[1]])

    def test_missing_source_or_unreported_quantity_is_not_read(self):
        for bad in (replace(self.reason,evidence_sha256='0'*64),replace(self.reason,source=''),
                    replace(self.reason,text='閉館後も9時まで本を返せるからです。'),
                    replace(self.reason,text='駅には7件の返却場所があります。')):
            with self.subTest(text=bad.text), self.assertRaises(EditionHeld):
                finish_feature(self.article,[(self.report,),(self.opinion,bad)])

    def test_quote_and_paraphrase_differ(self):
        def report(text):
            item = line(text,'report/what-0')
            return finish_feature(self.article,[(item,),self.rows[1]])[0][0].text
        self.assertIn('「いつでもご利用ください」',report('職員は「いつでもご利用ください」と話しています。'))
        self.assertNotIn('「',report('職員は「閉館後の利用」と説明しています。'))
        for wrong in ('職員は「無料で配達します」と約束しました。', '職員は「閉館後の禁止」と発表しました。',
                      '職員は「利用できない」と発表しました。', '職員は「閉館後の利用」を勧めました。'):
            with self.subTest(text=wrong), self.assertRaises(EditionHeld):
                report(wrong)

    def test_new_ending_does_not_change_the_quote(self):
        closing = line('職員は「いつでもご利用ください」と話しているよ。','report/what-0')
        item = finish_feature(self.article, [(closing,), self.rows[1]])[0][0]
        self.assertEqual(item.text, '職員は「いつでもご利用ください」と話しています。')
        self.assertEqual(item.evidence_sha256,closing.evidence_sha256)


class EditorialDecisions(TestCase):
    def test_cannot_pass_by_omitting_a_concrete_reason(self):
        data = dict(lines=[dict(kind='view', speech=s) for s in (VIEW, WHY)])
        for a, b, coherent in [('仮定','理由',True), ('判断','判断',True), ('判断','仮定',True),
                               ('判断','捏造',True), ('判断','理由',False)]:
            with self.subTest(a=a, b=b, coherent=coherent):
                result = dict(verdict=dict(id0=a, id1=b), coherent=coherent, reason_index=1)
                self.assertIsNone(_review(Mock(return_value=result), data, 900, .1))

    def test_bad_reports_cannot_enter_despite_chapter_verdict(self):
        data = dict(lines=[dict(kind='report') for _ in range(4)])
        tags = dict(id0='新事実', id1='事実誤り', id2='新事実', id3='重複')
        ask = Mock(return_value=dict(verdict=tags, coherent=True))
        self.assertEqual(_review(ask, data, 900, .1)['accepted'], [0, 2])
        ask.return_value['coherent'] = False
        self.assertIsNone(_review(ask, data, 900, .1))
        self.assertNotIn('id', data['lines'][0])

    def test_omissions_from_both_sources_are_binding(self):
        data = dict(lines=[dict(id=i) for i in range(3)])
        audit = dict(id0='新しい報道', id1='主体や数値違い', id2='根拠不足')
        response = dict(audit=audit, omit=[0, 1])
        schema = shape(omit=dict(type='array', items=dict(type='integer')))
        result = _sequence(Mock(return_value=response), '', data, schema, 600, 0.)
        self.assertEqual(result, dict(omit=[0, 1, 2]))
        self.assertEqual(response['omit'], [0, 1])
        self.assertIsNone(_sequence(Mock(return_value=None), '', data, schema, 600, 0.))

    def test_sequence_can_check_publisher_and_title_but_not_resurrect_a_lost_opening(self):
        material = [dict(title='図書館に返却ポスト', publisher='放送局', excerpts={'0-0': OPENING, '0-1': DETAIL})]
        schema = shape(omit=dict(type='array', items=dict(type='integer')))
        data = dict(lines=[dict(id=0, part='what-0', anchor=OPENING), dict(id=1, part='what-1', anchor=DETAIL)])
        for lead, label, drop, good in [(True, '新しい報道', [], True), (False, '新しい報道', [], False),
                                        (True, '根拠不足', [], False), (True, '新しい報道', [0], False)]:
            ask = Mock(return_value=dict(lead_ok=lead, audit=dict(id0=label,id1='新しい報道'), omit=drop))
            result = _sequence(ask,'',data,schema,600,0.,material)
            self.assertEqual(result == dict(omit=[]), good)
            query,form = ask.call_args.args[2:4]
            _validate(form, ask.return_value)
            self.assertEqual(query['headline'], material[0]['title'])
            self.assertEqual(query['lines'][0]['publishers'], ['放送局'])
            self.assertNotIn('publishers', data['lines'][0])
            self.assertNotIn('headline', data)

    def test_missing_and_duplicate_anchor_are_held(self):
        d = dict(chapter='background', broadcast_jst='at',
                 sources=[dict(id='3', excerpts={'3-0': OPENING})]*2)
        ask = Mock()
        self.assertIsNone(feature_writer(ask)('ja_deep_write', '', d, {}, 1600, .1))
        d['sources'] = []
        self.assertIsNone(feature_writer(ask)('ja_deep_write', '', d, {}, 1600, .1))
        ask.assert_not_called()


class IndependentReview(TestCase):
    """見立ての作成を変えても、独立審査・通し読み・最終編集を省略しない。"""

    def produce(self, reason_index=1, omit_reason=False):
        source = feature()
        self.stages = []

        def answer(purpose, prompt, data, schema, tokens, temperature):
            self.stages.append(purpose)
            if purpose == 'ja_deep_plan':
                result = dict(what=['0-0','0-1'], background=['0-2'], impact=[], views=[],
                              ray=['0-2'], extra=[], conflicts=[], omit=[])
            elif purpose == 'ja_deep_write' and data['chapter'] == 'what':
                texts = ('図書館が駅前に本を返せるポストを追加します。', '閉館時刻は今まで通り午後7時です。')
                result = dict(facts=[dict(anchor=f'0-{i}', speech=text) for i, text in enumerate(texts)])
            elif purpose == 'ja_deep_write':
                self.assertEqual(data['chapter'], 'ray')
                self.assertEqual(data['sources'][0]['excerpts'], {'0-2':BASIS})
                result = opinion()
            elif purpose == 'ja_deep_review':
                rows = data['lines']
                view = rows[0]['kind']=='view'
                if view:
                    self.assertEqual([row['anchor'] for row in rows], [BASIS,BASIS])
                    self.assertEqual([row['speech'] for row in rows], [VIEW,WHY])
                self.assertEqual([row['id'] for row in rows], [0, 1])
                if view:
                    result = dict(verdict=dict(id0='判断', id1='理由'), coherent=True, reason_index=reason_index)
                else:
                    result = dict(verdict=dict(id0='新事実', id1='新事実'), coherent=True)
            else:
                self.assertEqual(purpose,'ja_deep_sequence')
                omit = [row['id'] for row in data['lines'] if row['speech']==WHY and omit_reason]
                audit = {f'id{i}': label for i, label in enumerate(
                    ('新しい報道','新しい報道','本人の判断','判断の理由')[:len(data['lines'])])}
                result = dict(omit=omit, audit=audit, lead_ok=True)
            encode(purpose, prompt, data, schema, tokens)
            _validate(schema, result)
            return result

        ask = newsroom_ask(source, feature_writer(answer), None)
        chapters = finish_feature(source, deep_chapters(source, ask))
        return list(delivery(source, chapters))

    def test_real_chapter_pipeline(self):
        result = self.produce()
        self.assertEqual([row.text for row in result[-1]], [VIEW,WHY])
        self.assertEqual(self.stages, ['ja_deep_plan', 'ja_deep_write', 'ja_deep_review',
                                       'ja_deep_write', 'ja_deep_review', 'ja_deep_sequence'])

    def test_independent_review_must_select_a_valid_reason(self):
        for index in (-1,0,2):
            with self.subTest(index=index), self.assertRaises(EditionHeld):
                self.produce(reason_index=index)

    def test_omitted_reason_in_final_pass_holds_the_whole_feature(self):
        with self.assertRaises(EditionHeld):
            self.produce(omit_reason=True)
        self.assertEqual(self.stages[-1],'ja_deep_sequence')


class HeadlineResult(TestCase):
    def test_only_results_with_one_common_source_are_binding(self):
        from ravora.luna_brief import _headline_results
        title = '2024年と2025年、A校は2位でB校は4位に'
        full = '2024年と2025年、A校は2位、B校は4位という成績を収めた。'
        self.assertEqual(_headline_results(title, [full]), {'2位', '4位'})
        self.assertFalse(_headline_results(title, ['A校は2位。', 'B校は4位。']))
        self.assertFalse(_headline_results('2024年と2025年の成績と4位の意見', [full]))

    def test_a_view_or_a_summary_cannot_replace_the_missing_results(self):
        from ravora.luna_brief import _delivery
        source = feature()
        title = '順位決定、A校2位、B校4位'
        span = '学校別の順位が決まり、A校が2位、B校が4位でした。'
        source = replace(source, source_sections=((title,span+DETAIL+BASIS, source.edition.url,'放送局'),))
        row = line('学校別の順位が決まりました。', 'report/what-0', span)
        other = line('A校は2位でした。', 'report/what-0', span)
        view = line('B校の4位にひかれます。', 'view/ray-0', span)
        for lines in ((row,), (other,), (other,view)):
            with self.assertRaises(EditionHeld):
                _delivery(source, [lines])
        line2 = replace(row, text='学校別ではA校が2位で、B校は4位です。')
        self.assertEqual(_delivery(source, [(line2,)]), [(line2,)])


class SourceOutcome(TestCase):
    def test_the_person_acting_with_a_partner_may_not_change(self):
        from ravora.luna_brief import _delivery, _changed_actor
        span = '中村は佐藤館長とともに登場し、図書館の開館記念でテープを切った。'
        sample = feature()
        sample = replace(sample, source_sections=(('図書館の開館', span, sample.edition.url, '放送局'),))
        ok = line('中村さんは、佐藤館長と一緒にテープを切りました。', 'report/what-0', span)
        self.assertEqual(_delivery(sample, [(ok,)]), [(ok,)])
        for text in ('別の人です。松本は佐藤館長と共にテープを切りました。',
                     'マスコットは開館式で佐藤館長とともにテープを切りました。'):
            with self.subTest(text=text), self.assertRaises(EditionHeld):
                _delivery(sample, [(replace(ok, text=text),)])
        self.assertFalse(_changed_actor(span, '中村太郎さんは佐藤館長と共に登場しました。'))
        self.assertFalse(_changed_actor(span, '松本は会場に到着しました。'))
        self.assertFalse(_changed_actor('中村は佐藤とともに登場し、松本は鈴木と共に出席した。',
                                        '鈴木は佐藤とともに出席しました。'))

    def test_a_report_must_support_the_event_attributed_to_a_person(self):
        from ravora.luna_brief import _delivery
        sample = feature()
        first = '館長は海外研修を経験したと話しました。'
        other = '館長は本を通じて、子どもたちに学ぶ楽しさを伝えたいそうです。'
        sections = (('図書館の活動', first+other, sample.edition.url, '放送局'),)
        sample = replace(sample, source_sections=sections)
        head = line('海外研修を経験した館長が話しました。', 'report/what-0', first)
        ok = line('館長は子どもたちに学ぶ楽しさを伝えたいそうです。', 'report/what-1', other)
        self.assertEqual(_delivery(sample, [(head, ok)]), [(head, ok)])
        for text in ('海外研修を経験した子どもたちに伝えたいそうです。',
                     '海外研修に参加している子どもたちに伝えたいそうです。',
                     '大会で表彰された学生に伝えたいそうです。'):
            with self.subTest(text=text), self.assertRaises(EditionHeld):
                _delivery(sample, [(head, replace(ok, text=text))])

    def test_a_hypothetical_scene_is_not_a_new_reported_fact(self):
        from ravora.luna_brief import _delivery
        what = line('図書館が返却ポストを増やします。', 'report/what-0', OPENING)
        view = line('もし私が研修に参加した学生なら、駅で本を返したいです。', 'view/ray-0')
        self.assertEqual(_delivery(feature(), [(what, view)]), [(what, view)])

    def test_event_cannot_be_inverted_even_in_a_relative_clause(self):
        from ravora.luna_brief import _reversed_event
        for span, claim in (
            ('手紙が届かず、受付を終了した。', '手紙が届いていました。'),
            ('代表には選ばれず、大会を終えた。', '代表に選ばれたそうです。'),
            ('資料が届かなかった。', '届いた資料が印象的です。'),
            ('通知は届きませんでした。', 'もう通知が届きました。'),
            ('選考結果が届いていない。', '選考結果が届いています。'),
            ('開催は決まらなかった。', '開催が決まったそうです。'),
            ('代表には選ばれなかった。', '代表に選ばれました。'),
            ('交渉は成立しなかった。', '交渉が成立しました。'),
            ('移転は実施されていない。', '移転が実施された。'),
        ):
            with self.subTest(span=span):
                self.assertTrue(_reversed_event(span, claim))
                self.assertFalse(_reversed_event(span, span))
                self.assertFalse(_reversed_event(span, '二つを比べて、私は先に日付を確かめます。'))
        self.assertFalse(_reversed_event('資料は届かなかったが、案内は届いた。', '案内は届いたのですね。'))

    def test_same_verb_in_another_excerpt_is_not_support(self):
        from ravora.luna_brief import _delivery
        sample = feature()
        first = '市内の図書館には新しい会報が届いた。'
        other = '一方で、学校の図書室には、開館日までに案内が届かなかった。'
        sections = (('図書館の会報', first+other, sample.edition.url, '放送局'),)
        sample = replace(sample, source_sections=sections)
        head = line('会報は図書館に届きました。', 'report/what-0', first)
        ok = line('案内は届かなかったのですね。', 'view/ray-0', other)
        self.assertEqual(_delivery(sample, [(head, ok)]), [(head, ok)])
        for part in ('report/what-1', 'view/ray-0'):
            for text in ('届いた案内を待つ姿が印象的です。', '学校の図書室には案内が届きました。'):
                with self.subTest(part=part, text=text), self.assertRaises(EditionHeld):
                    _delivery(sample, [(head, line(text, part, other))])

    def test_hint_can_prioritize_a_result_but_cannot_override_a_rejection(self):
        title = '成績発表、A校2位、B校4位'
        span = '【成績一覧】参加校ごとの発表があり、A校は2位、B校は4位となりました。'
        sources = [dict(id='0', title=title, excerpts={'0-1': span, '0-2': BASIS, '0-3': OPENING})]
        data = dict(topic=title, sources=sources, broadcast_jst='at')
        raw = dict(what=['0-3'], background=[], views=[], impact=[], ray=['0-2'], extra=[], conflicts=[], omit=['0-1'])
        schema = shape(**{k: dict(type='array', items=S) for k in raw})
        ask = Mock(return_value=raw)
        writer = feature_writer(ask)
        result = writer('ja_deep_plan', '', data, schema, 1500, 0)
        self.assertIn('0-1は見出し', ask.call_args.args[1])
        self.assertEqual(result['omit'], ['0-1'])
        self.assertNotIn('0-1', result['what'])
        ask.return_value = dict(facts=[])
        writer('ja_deep_write', '', dict(data, chapter='what'), {}, 1500, 0)
        self.assertIn('0-1は見出し', ask.call_args.args[1])
        writer('ja_deep_write', '', dict(data, chapter='views'), {}, 1500, 0)
        self.assertNotIn('0-1は見出し', ask.call_args.args[1])


class FeatureBank(TestCase):
    def test_raw_answer_is_verified_before_adaptation(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from ravora.conversation import MemoryStore
        from ravora.japanese_news_desk import paragraphs
        from ravora.luna_budget import Limits
        from ravora.luna_news import LunaBank, NewsModel
        from ravora.settings import ProviderSettings
        from ravora.twitch_schedule import Slot
        from test_japanese_news_bank import prep
        from test_luna_migration import Local

        source = feature()
        self.enterContext(patch('time.time', return_value=SLOT-900))
        root = Path(self.enterContext(TemporaryDirectory()))
        store = MemoryStore(root/'test.sqlite3')
        store.luna_only = store.scheduled_budget = True
        bank = LunaBank(store, Slot(SLOT, 'ja-19'))
        socket = Local()
        model = self.enterContext(NewsModel(store, SLOT, Limits(800_000), socket, allow_article_text=True))
        settings = ProviderSettings(mode='cloud', api_enabled=True, language='ja-JP',
                                    monthly_reply_llm_usd=32, comment_source='twitch')
        writer = prep.news_writer(store, settings, model, SLOT)(source)
        raw = [
            dict(what=['0-0','0-1'], background=['0-2'], impact=[], views=[],
                 ray=['0-2'], extra=[], conflicts=[], omit=[]),
            dict(facts=[dict(anchor='0-0', speech='図書館が駅前に本を返せるポストを追加します。'),
                        dict(anchor='0-1', speech='閉館時刻は今まで通り午後7時です。')]),
            dict(verdict=dict(id0='新事実', id1='新事実'), coherent=True),
            opinion(),
            dict(verdict=dict(id0='判断', id1='理由'), coherent=True, reason_index=1),
            dict(audit=dict(id0='新しい報道', id1='新しい報道', id2='本人の判断', id3='判断の理由'), lead_ok=True, omit=[]),
        ]
        socket.answer = Mock(side_effect=raw)
        lines = list(paragraphs(source, writer, bank))
        self.assertEqual([row.text for row in lines[-1]], [VIEW, WHY])
        self.assertEqual(len(socket.bodies), 6)
        self.assertTrue(all('previous_response_id' not in body for body in socket.bodies))
        with bank.connect() as db:
            saved = [json.loads(value) for value, in db.execute('SELECT value FROM responses ORDER BY rowid')]
        self.assertEqual(saved, raw)
        with store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM provider_calls WHERE state='accepted'").fetchone()[0], 6)


class OpinionVariety(TestCase):
    def test_selector_is_stable_on_reopen_and_varies_with_this_script(self):
        from ravora.luna_brief import _choice, _scene

        choices = set()
        anchors = {
            '0-1': ({}, '出張所では返却ポストを設けたり、利用者の要望を調べたりして、受付の仕組みを変える。'),
            '0-2': ({}, '予約の多い本に対して、一定の時間を決めてから期間を短くする方がよいとした。'),
            '0-3': ({}, '」書きかけの文では判断できない。'),
        }
        raw = json.dumps(anchors, ensure_ascii=False)
        for i in range(72):
            data = dict(earlier=[dict(chapter='what', speech=f'対象は市内の{i+1}校です。')])
            angle, voice, speaker, scene = _choice(data)
            pair = angle % 6, _scene(anchors, scene)
            # 読み直しでキーが変わると同じ原稿を使えない。
            clone = json.loads(json.dumps(data))
            self.assertEqual(_choice(clone), bytes((angle, voice, speaker, scene)))
            choices.add(pair)
        self.assertGreaterEqual(len({x for x, _ in choices}), 4)
        self.assertEqual({k for _, k in choices}, {'0-1', '0-2'})
        self.assertEqual(json.dumps(anchors, ensure_ascii=False), raw)

    def test_no_opinion_may_claim_the_interviewees_childhood(self):
        for phrase in ('私は子どもの頃から図書館が好きです。', '私も小学生の頃に借りました。'):
            self.assertIsNone(ask_view(Mock(return_value=opinion(phrase+WHY))))
        good = '子どもの頃から本を読んでいたという話に、私は関心があります。'
        self.assertIsNotNone(ask_view(Mock(return_value=opinion(good+WHY))))

    def test_reread_is_still_an_independent_verdict(self):
        rows = [dict(id=0, part='what-0', anchor=OPENING),
                dict(id=1, part='ray-0', anchor=BASIS), dict(id=2, part='ray-1', anchor=BASIS)]
        docs = [dict(title='図書館の開館', publisher='広報', excerpts={'0-0':OPENING, '0-1':BASIS})]
        answer = dict(audit=dict(id0='新しい報道', id1='本人の判断', id2='根拠不足'), omit=[], lead_ok=True)
        ask = Mock(return_value=answer)
        schema = shape(omit=dict(type='array', items=dict(type='integer')))
        self.assertEqual(_sequence(ask, '', dict(lines=rows), schema, 600, 0., docs), dict(omit=[2]))
        data, form = ask.call_args.args[2:4]
        _validate(form, answer)
        self.assertNotIn('section', rows[0])
        self.assertNotEqual(data['lines'][0]['section'], data['lines'][1]['section'])
        for i in range(3):
            options = form['properties']['audit']['properties'][f'id{i}']['enum']
            self.assertIn('主体や数値違い', options)
            self.assertIn('根拠不足', options)
            self.assertEqual('新しい報道' in options, i == 0)


    def test_direct_quotes_cannot_cross_a_change_of_speaker(self):
        from ravora.luna_brief import _speaker

        first = '「夕方の方が便利」と話していた中村館長は、「利用者の声を聞いてから開館時間を変えたい」'
        second = '田中館長は「時間を延ばすよりも先に移動図書館を増やす方がよい」と話した。'
        whole = first + 'と話し、' + second
        self.assertEqual(_speaker(whole, first=True), first)
        self.assertEqual(_speaker(whole), second)
        # 二つの引用の話し手が同じかどうかが分からない。
        mixed = '鈴木は「年末です」と話し、中村は「もっと本を増やします」と語り、' + second
        self.assertEqual(_speaker(mixed, first=True), second)
        self.assertIn(_speaker(mixed, first=True), mixed)

    def test_alternate_clauses_keep_original_document_key_and_full_proof(self):
        first = '「夕方の方が便利」と話していた中村館長は、「利用者の声を聞いてから開館時間を変えたい」'
        second = '田中館長は「時間を延ばすよりも先に移動図書館を増やす方がよい」と話した。'
        whole = first + 'と述べ、' + second
        docs = [dict(id='7', excerpts={'7-8': whole})]
        with patch('ravora.luna_brief._choice', return_value=bytes([1, 1, 1, 1])):
            ask = Mock(return_value=opinion(left='夕方', right='開館時間'))
            result = ask_view(ask, sources=docs)
            self.assertEqual(ask.call_args.args[2]['sources'][0]['excerpts'], {'7-8':first})
            self.assertEqual(result['lines'][0]['anchor'], '7-8')
            self.assertEqual(docs[0]['excerpts']['7-8'], whole)
            ask.return_value = opinion(left='夕方', right='移動図書館')
            self.assertIsNone(ask_view(ask, sources=docs))


class ShortResultPlan(TestCase):
    title = '決勝の組み合わせ、南校は2組1番、北校は3組2番'
    entries = {
        '0-0': '12月2日に市立公園で予定されている決勝の組み合わせが、公開の会場で決まった。',
        '0-1': '南校は2組1番、北校は3組2番に決まった。',
        '0-2': '第1試合は13時50分から。',
        '1-1': '小林委員は山本委員と一緒に登壇し、会場で最初のくじを引いた。',
        '2-1': '会場では、佐藤委員が封筒を次々に開けて結果を発表した。',
        '2-2': 'イベントでは雨に備えて臨時の観客席を室内に移した。',
        '3-1': '中村委員は「雨の具合を見てから決める方がよい」と話し、直前の判断を大切にした。',
        '4-1': '別の記事によると、会場にはおよそ600人が集まった。',
    }

    def plan(self, omit=()):
        from ravora.luna_brief import _result_plan
        raw = dict(what=['0-1'], background=['0-0'], views=['1-1'], impact=['2-1'],
                   ray=['3-1'], extra=[], omit=['2-2', *omit], conflicts=['4-1'])
        before = json.dumps(raw)
        result = _result_plan(self.title, {k: ({}, v) for k,v in self.entries.items()}, raw, ['3-1','1-1'])
        self.assertEqual(json.dumps(raw), before)
        return result

    def test_group_without_inventing_news_or_reactivating_a_rejected_line(self):
        plan = self.plan()
        self.assertEqual(plan['what'], ['0-1', '0-0', '0-2'])
        self.assertEqual(plan['background'], ['1-1', '2-1'])
        self.assertEqual(plan['ray'], ['3-1'])
        self.assertEqual(plan['conflicts'], ['4-1'])
        self.assertEqual(plan['omit'], ['2-2'])
        self.assertCountEqual([k for group in plan.values() for k in group], self.entries.keys())

    def test_no_supplement_without_independent_evidence(self):
        for key in ('0-0', '0-1', '1-1', '2-1'):
            with self.subTest(key=key):
                self.assertIsNone(self.plan([key]))
        self.assertNotIn('0-2', self.plan(['0-2'])['what'])


class Attribution(TestCase):
    """正しい文を通しつつ、同じ人名や数字が残っていても、実際の行為者の入れ替わりは止める。"""

    pairs = (
        ('佐藤さんが海外研修を経験し、帰国後に高橋さんへ説明した。',
         '佐藤さんが海外研修を経験しました。',
         '高橋さんが海外研修を経験しました。'),
        ('クロネコは❶枠②番、シロネコは❼枠⑬番に決まった。',
         'クロネコは2番、シロネコは13番です。',
         'シロネコは2番、クロネコは13番です。'),
        ('中村太郎は山本監督とともに登壇し、抽選に臨んだ。',
         '中村さんは山本監督と一緒に抽選に臨みました。',
         '中村健さんは山本監督と一緒に抽選に臨みました。'),
        ('本田騎手は田中調教師とともに登場して、くじを引いた。',
         '本田騎手は、田中調教師とともにくじを引きました。',
         '本田調教師は、田中調教師とともにくじを引きました。'),
        ('中村さんは石井さんと一緒に体験教室に参加した。',
         '中村さんが石井さんと共に体験教室に参加しました。',
         '高橋さんが石井さんと共に体験教室に参加しました。'),
        ('田中は井上館長とともに舞台に立ち、テープを切った。',
         '田中さんは、井上館長と一緒にテープを切りました。',
         'マスコットは、井上館長と一緒にテープを切りました。'),
        ('佐藤さんが海外研修を経験し、子どもたちに技術を伝えた。',
         '海外研修を経験した佐藤さんが子どもたちに技術を伝えました。',
         '佐藤さんが海外研修を経験した子どもたちに技術を伝えました。'),
        ('小林選手は大震災を経験し、生徒に話をした。',
         '大震災を経験した小林選手が生徒に話をしました。',
         '小林選手が大震災を経験した生徒に話をしました。'),
        ('松本さんが発表し、中村さんが受賞した。',
         '中村さんが受賞しました。',
         '松本さんが受賞しました。'),
        ('佐々木監督が登場し、前田さんが演じた。',
         '前田さんが演じました。',
         '佐々木監督が演じました。'),
        ('第一チームは小林選手が引いて、開始順が決まった。',
         '小林さんがくじを引きました。',
         '第一チームがくじを引きました。'),
        ('高橋さんが発表し、山田さんが実演した。',
         '高橋さんが発表しました。',
         '山田さんが発表しました。'),
        ('地区予選では、南高校が1位、北高校が3位になった。',
         '南高校が1位、北高校が3位でした。',
         '北高校が1位、南高校が3位でした。'),
        ('クロネコ（牡3）は1枠3番、シロネコ（牝6）は4枠10番に決まった。',
         'クロネコは1枠3番、シロネコは4枠10番です。',
         'クロネコは1枠10番、シロネコは4枠3番です。'),
        ('早川選手は抽選で山下監督と一緒に登場した。',
         '早川さんは山下監督と一緒に登場しました。',
         '山下監督は山下監督と一緒に登場しました。'),
        ('青木選手が赤いくじを引き、読み上げた。',
         '青木さんはくじを引きました。',
         '赤坂さんはくじを引きました。'),
        ('司会の山口さんが登壇し、藤田監督が受賞した。',
         '藤田監督が受賞しました。',
         '山口さんが受賞しました。'),
        ('春川一郎選手が紅白戦に出場し、篠原選手は欠場した。',
         '春川選手は紅白戦に出場しました。',
         '篠原選手は紅白戦に出場しました。'),
        ('大山監督は川島選手と一緒に表彰台へ上がった。',
         '大山監督が川島選手と一緒に表彰台に上がりました。',
         '佐野選手が川島選手と一緒に表彰台に上がりました。'),
        ('西川主将が見守る中、小川選手が組み合わせを引いた。',
         '小川選手が組み合わせを引きました。',
         '西川主将が組み合わせを引きました。'),
        ('黒田さんは語学留学を経験し、村上さんに勉強法を伝えた。',
         '語学留学を経験した黒田さんが勉強法を伝えました。',
         '語学留学を経験した村上さんが勉強法を伝えました。'),
        ('船員実習を体験した望月さんが、永田さんに話を聞かせた。',
         '望月さんは船員実習を体験しました。',
         '永田さんは船員実習を体験しました。'),
        ('優勝争いは高橋選手が１位、田中選手が２位で終了した。',
         '高橋選手が1位、田中選手が2位です。',
         '高橋選手が2位、田中選手が1位です。'),
        ('今回は北陵高校が2位、西陵高校が3位に入った。',
         '北陵高校が2位、西陵高校が3位でした。',
         '西陵高校が2位、北陵高校が3位でした。'),
        ('石井さんは堀田さんと一緒に学校を訪れた。',
         '堀田さんは石井さんと一緒に学校を訪れました。',
         '新田さんは石井さんと一緒に学校を訪れました。'),
        ('山本さんは「前半が重要」と言い、渡辺さんは「後半が重要」と答えた。',
         '山本さんは前半が重要だと話しました。',
         '渡辺さんは前半が重要だと話しました。'),
        ('佐野監督は川合選手に「落ち着いて」と助言した。',
         '佐野監督が川合選手に助言しました。',
         '川合選手が佐野監督に助言しました。'),
        ('司会は高木さんが務め、歌を披露したのは北川さんだった。',
         '北川さんが歌を披露しました。',
         '高木さんが歌を披露しました。'),
        ('演じるのは橋本さんで、役名は小野寺さんに決まった。',
         '橋本さんが小野寺さんを演じます。',
         '小野寺さんが橋本さんを演じます。'),
        ('一ノ瀬選手と吉野選手が大会に出場した。',
         '一ノ瀬選手も大会に出場しました。',
         '鈴木選手も大会に出場しました。'),
        ('新田さんが発表し、石川さんが実演した。',
         '新田さんは当日、発表しました。',
         '石川さんは当日、発表しました。'),
        ('あおいさんが優勝し、ひかるさんが会場で記念品を受け取った。',
         'あおいさんが優勝しました。',
         'ひかるさんが優勝しました。'),
    )

    def test_exact_anchor_in_the_delivery_path(self):
        from ravora.luna_brief import _delivery
        for span, valid, swapped in self.pairs:
            with self.subTest(span=span):
                sample = feature()
                sample = replace(sample, source_sections=(('会場', span, sample.edition.url, '放送局'),))
                good = line(valid, 'report/what-0', span)
                self.assertEqual(_delivery(sample, [(good,)]), [(good,)])
                with self.assertRaises(EditionHeld):
                    _delivery(sample, [(replace(good, text=swapped),)])

    def test_unverified_subject_is_not_sent_to_the_chapter_review(self):
        from ravora.luna_brief import _facts
        for span, valid, swapped in self.pairs:
            with self.subTest(span=span):
                data = dict(chapter='background', sources=[dict(id='0', excerpts={'0-1': span})])
                response = dict(facts=[dict(anchor='0-1', speech=s) for s in (valid, swapped)])
                result = _facts(Mock(return_value=response), data, 2400, .6)
                self.assertEqual([l['speech'] for l in result['lines'] if l], [valid])

    def test_multiple_subjects_are_not_an_unambiguous_match(self):
        from ravora.luna_brief import _changed_owner
        self.assertFalse(_changed_owner('中村さんが発表し、山田さんが発表した。', '山田さんが発表しました。'))
        self.assertFalse(_changed_owner('山田さんが発表した。', '小林さんが会場に来ました。'))

    def test_a_different_speaker_in_the_full_excerpt_does_not_support_the_claim(self):
        first = '田中館長は「週末には各地区の利用状況を調べたい」と語り、'
        second = '小林課長は「返却ポストの数を増やすよりも先に営業時間を延ばす方がよい」と述べた。'
        docs = [dict(id='7', excerpts={'7-8': first+second})]
        for name, ok in [('田中館長', False), ('小林課長', True)]:
            text = name+'の営業時間の話に、私はひかれます。'+WHY
            result = ask_view(Mock(return_value=opinion(text, left='返却ポスト', right='営業時間')),
                              sources=docs)
            self.assertEqual(bool(result), ok)

    def test_results_with_missing_or_ambiguous_subjects_are_left_for_review(self):
        from ravora.luna_brief import _swapped_result

        self.assertFalse(_swapped_result('田中さんが4位です。', '青木さんが4位です。'))
        self.assertFalse(_swapped_result('田中さんが2位、佐々木さんが4位です。', '続いて4位になりました。'))
        self.assertFalse(_swapped_result('青木さんが1位、田中さんが4位です。', '田中さんが4位で青木さんが1位です。'))

    def test_a_period_is_not_an_action_owner(self):
        from ravora.luna_brief import _changed_owner

        self.assertFalse(_changed_owner('今季は20試合に出場した。', '高橋選手は20試合に出場しました。'))
        self.assertFalse(_changed_owner('高橋選手は20試合に出場した。', '今季は20試合に出場しました。'))
        self.assertTrue(_changed_owner('高橋選手は20試合に出場した。', '山田選手は20試合に出場しました。'))

    def test_named_groups_and_temporal_phrases(self):
        from ravora.luna_brief import _misattributed
        for source, ok in (
            ('大山選手と青木選手が試合に出場した。', '大山選手が試合に出場しました。'),
            ('中村さんが発表した。', '今回は発表しました。'),
            ('中村さんが発表した。', '山田さんは発表しませんでした。'),
            ('中村さんが発表した。', '山田さんは発表していないとのことです。'),
            ('吉田さんは村上さんと共に登壇した。', '村上さんが吉田さんと一緒に登壇しました。'),
            ('山田さんは「混雑が心配」、鈴木さんは「雨が心配」と話した。', '鈴木さんは雨が心配だと話しました。'),
            ('演じるのは山本さんで、別の役を演じるのは高橋さんだ。', '高橋さんが演じます。'),
            ('山田さんは村上さんに助言し、村上さんも話した。', '山田さんは村上さんに助言しました。'),
        ):
            with self.subTest(ok=ok):
                self.assertFalse(_misattributed(source, ok))

    def test_do_not_supply_a_missing_actor_in_a_relationship(self):
        from ravora.luna_brief import _delivery
        for source, correct, unsupported in (
            ('エミとの対立と長年のライバルとの勝負が描かれる。', 'エミとの対立が描かれます。',
             'ケイタはエミとの対立に向き合います。'),
            ('松本監督との交渉が始まった。', '松本監督との交渉が始まりました。',
             '小林選手は松本監督との交渉を始めました。'),
            ('アリサがカオルとの対戦に臨んだ。', 'アリサさんがカオルとの対戦に臨みました。',
             'ナツキさんがカオルとの対戦に臨みました。'),
        ):
            with self.subTest(source=source):
                sample = feature()
                sample = replace(sample, source_sections=(('人物', source, sample.edition.url, '放送局'),))
                good = line(correct, 'report/what-0', source)
                self.assertEqual(_delivery(sample, [(good,)]), [(good,)])
                with self.assertRaises(EditionHeld):
                    _delivery(sample, [(replace(good, text=unsupported),)])

    def test_an_action_is_not_another_verb_or_a_negative(self):
        from ravora.luna_brief import _changed_owner
        for source, line_text in (
            ('藤井さんが赤いくじを引いた。', '杉山さんは仕事を引き受けました。'),
            ('藤井さんが赤いくじを引いた。', '杉山さんはくじを引いていません。'),
            ('藤井さんが大会に参加した。', '杉山さんは大会に参加していません。'),
            ('藤井選手が大会に出場した。', '今シーズンは大会に出場しました。'),
        ):
            with self.subTest(line=line_text):
                self.assertFalse(_changed_owner(source, line_text))

    def test_coverage_is_not_a_participant(self):
        from ravora.luna_brief import _inferred_actor
        self.assertFalse(_inferred_actor('後輩との交流を振り返った。', 'インタビューは後輩との交流を取り上げました。'))

    def test_positions_can_omit_a_description_but_not_exchange_two_teams(self):
        from ravora.luna_brief import _swapped_result
        span = 'カエデは2枠3番、前回優勝馬アオゾラは4枠7番。'
        self.assertFalse(_swapped_result(span, 'アオゾラは4枠7番です。'))
        self.assertTrue(_swapped_result(span, 'アオゾラは2枠3番です。'))
        same = '東都ブルーズは1位、西都ブルーズは2位。'
        self.assertTrue(_swapped_result(same, '東都ブルーズは2位です。'))
        self.assertFalse(_swapped_result(same, 'ブルーズは1位です。'))
        self.assertFalse(_swapped_result(same, '南都ブルーズは2位です。'))
