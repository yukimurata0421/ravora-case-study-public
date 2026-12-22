from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from unittest import TestCase
from unittest.mock import Mock, patch

from test_japanese_news_bank import article, deep_article, chapter_writer, DRAFT, REVIEW, SLOT, PICKUP, prep
from ravora.article_reading import EditionHeld, Line, feature_sentences
from ravora.japanese_news_bank import Bank
from ravora.japanese_news_desk import Desk, paragraphs
from ravora.japanese_news_edit import checked_text, covers_trend, revise, supplement, newsroom_ask, ANGLES, repeated_sentence, compact
from ravora.ray_emotion import news_chunks
from importlib.util import module_from_spec, spec_from_file_location

spec = spec_from_file_location('check_ja_slot_ready', Path(__file__).resolve().parents[1]/'scripts/check_ja_slot_ready.py')
ready = module_from_spec(spec)
spec.loader.exec_module(ready)
spoken_minutes = ready.spoken_minutes


class EditingTests(TestCase):
    def test_optional_questions_cannot_fill_a_short_mixed_news_slot(self):
        a = article()
        report = Line('discussion', 0, '試験運行が始まるよ。', a.edition.url, a.edition.title,
                      'ja-news/report/0', 'a'*64, a.expires)
        q = replace(report, check='ja-news/question/hook-radio', text='どっちがいい？')
        answer = replace(report, check='ja-news/view/answer-radio', text='私は電車で行きたいな。')
        timing = {}
        known = {prep.duration_key(SLOT, l.text): sec for l,sec in ((report,11.8),(q,4),(answer,8))}
        with (patch.object(Desk, '__init__', return_value=None),
              patch.object(Desk, 'edition', return_value=(replace(a, planned_minutes=10), a,
                                                         replace(a, edition=replace(a.edition,subject='別の題材'),
                                                                 discovery='unsupported'))),
              patch('ravora.japanese_news_desk.paragraphs', return_value=[(report,), (q,answer)])):
            minutes, stories, missing = spoken_minutes(None, SLOT, mixed=True, measured=known, breakdown=timing)
        self.assertEqual((minutes, stories['deep'],stories['news'], missing), (.1, 1, 0, 0))
        self.assertEqual((timing['measured_chunks'], timing['total_chunks']), (1, 1))
        self.assertEqual(timing['optional_exchange_minutes'], .2)
        self.assertEqual(timing['planned_features'],[dict(body_seconds=11, estimated_chunks=0)])

    def test_fix_only_supported_digits(self):
        date = '2026-12-09'
        raw = '定年の一次年前から二〇六年度まで。'
        self.assertEqual(checked_text(raw, '定年の１年前。２６年度。', date), '定年の1年前から2026年度まで。')
        self.assertIsNone(checked_text(raw, '定年の1年前。', date))
        self.assertIsNone(checked_text(raw, '定年の1年前。2006年度と2026年度。', date))
        self.assertIsNone(checked_text('2024年度のことだよ。', '2026年度', date))
        self.assertEqual(checked_text('2024年度のことだよ。', '２０２４年度', date), '2024年度のことだよ。')

    def test_cut_outline_never_silently_remove_substance(self):
        source = article()
        recap = Line('discussion', 0, 'Rayがこの件について語る。', check='ja-news/report/ray-recap')
        report = Line('discussion', 0, '週末からだよ。', check='ja-news/report/what-0')
        self.assertEqual(revise(source, [(recap, report)]), [(report,)])
        with self.assertRaises(EditionHeld):
            revise(source, [(replace(report, text=recap.text),)])

    def test_repeated_endings_keep_attribution_across_chapters(self):
        first = Line('discussion', 0, '試験を始めたんだって。', check='ja-news/report/0')
        second = replace(first, text='市内を走るんだって。')
        view = replace(first, text='私は乗ってみたいんだよね。', check='ja-news/view/2')
        last = replace(view, text='行ける場所も増えるんだよね。')
        rows = revise(article(), [(first,), (second, view, last)])
        self.assertEqual(rows[0][0], first)
        self.assertEqual(rows[1][0].text, '市内を走るそうだよ。')
        self.assertEqual(rows[1][-1].text, '行ける場所も増えるんだ。')

    def test_trend_must_be_explained_outside_announcement(self):
        self.assertTrue(covers_trend('＃航空 試験', ['航空機の試験に参加した。']))
        self.assertFalse(covers_trend('試験 運行', ['試験', '運行']))
        obs = Line('discussion', 0, '話題は試験運行。', check='ja-news/report/trend')
        account = Line('discussion', 0, '明日は運休だよ。', check='ja-news/report/0')
        source = replace(article(), trend='試験運行', trend_observation=('x', 'date', 1))
        self.assertEqual(revise(source, [(obs,), (account,)]), [(account,)])

    def test_same_fixture_only(self):
        a = article()
        first = replace(a, edition=replace(a.edition, title='【週末Ｊ２】仙台対大宮'),
                        trend='大宮 対 仙台', trend_observation=('google','date',1))
        second = replace(a, edition=replace(a.edition, title='大宮vs仙台は痛み分け/J2第22節',
                                             url=a.edition.url+'2'))
        desk = Desk()
        desk.rows = {'a':first, 'b':second}
        self.assertEqual(desk.items(SLOT, SLOT), (second,))
        self.assertEqual(desk.items(SLOT, SLOT, {second.topic_key}), ())
        for edition in (replace(second.edition, date='2026-12-08'),
                        replace(second.edition, title='大宮と仙台の予定。新潟と磐田は引き分け/J2'),
                        replace(second.edition, title='大宮と仙台は引き分け/J1')):
            desk.rows['b'] = replace(second, edition=edition)
            self.assertIn(first, desk.edition(SLOT))

    def test_price_needs_single_source_and_reviewed_exact_amount(self):
        from ravora.japanese_news_edit import consistent_prices
        a = article()
        _, _, url, name = a.source_sections[0]
        a = replace(a,source_sections=(('価格','税込1回950.40円。',url,name),))
        brief = Line('discussion',0,'1回950円という価格。', source=url,desk_note='金額のメモ')
        amount = replace(brief,text='一回950.40円だよ。')
        fixed = consistent_prices(a,[(brief,amount)])[0][0]
        self.assertEqual((fixed.text,fixed.desk_note),('1回950.40円という価格。',''))
        for other in (replace(amount,source=url+'2'),replace(amount,text='11回950.40円。')):
            self.assertEqual(consistent_prices(a,[(brief,other)])[0][0],brief)
        shared = replace(a,source_sections=(('価格','1回950円と1回950.40円。',url,name),))
        self.assertEqual(consistent_prices(shared,[(brief,amount)])[0][0],brief)

    def test_detail_with_recycled_clauses_is_not_a_fresh_passage(self):
        from ravora.japanese_news_edit import detail_repeats
        old = [Line('discussion',0,s) for s in ('テストセンターや自宅で受験する方式になった。',
               '試験を受ける日時を自分で選ぶことができる。',
               '具体的な採用人数や試験日程が来年の二月に公表される。')]
        detail = [Line('discussion',0,s) for s in ('自分で選ぶことができる試験を受ける日時にも注目したい。',
                  'テストセンターや自宅で受験する方法が選べるところに目が止まる。',
                  '具体的な採用人数や試験日程の発表が待ち遠しくてたまらないよ。')]
        self.assertTrue(detail_repeats(detail,[old]))
        self.assertFalse(detail_repeats(detail,[[Line('discussion',0,'試験日程の話。')]]))

    def test_punctuation_in_credit_only(self):
        self.assertEqual(len(feature_sentences('アニメ！アニメ！によると、今日からだよ。')), 1)
        self.assertEqual(len(feature_sentences('出来た！出来た！')), 2)

    def test_exact_legacy_key_does_not_send(self):
        with TemporaryDirectory() as tmp:
            bank = Bank(Path(tmp)/'news.db')
            old = ('ja_news_write','旧指示',{}, {}, 100, .1)
            bank.ask(article(), lambda *_: DRAFT)(*old)
            send = Mock(return_value=REVIEW)
            self.assertEqual(newsroom_ask(article(), send, bank)(*old), DRAFT)
            send.assert_not_called()
            list(paragraphs(article(), Mock(side_effect=[DRAFT, REVIEW]), bank))
            list(paragraphs(article(), send, bank))
            send.assert_not_called()


def make_draft(angle, parts):
    answer = {}
    names = ['乗り場の案内', 'バスの本数', '帰り道の心配', '駅での乗り継ぎ',
             '雨の日の移動', '車いすの利用', '始発の時刻', '夜道の明るさ']
    leads = dict(choice='週末の', compare='隣町の', detail='来年の')
    for i,(key,_) in enumerate(parts):
        line = leads[angle]+names[i]+dict(choice='が鍵だね。',compare='も見たい。',detail='を考えるよ。')[angle]
        if key == 'question':
            line = '本数と路線、増やすならどっち？'
        answer[key] = dict(anchor='1-0' if key=='second' else '0-0', speech=line, note='')
    return answer


def extra_writer():
    def ask(purpose, prompt, data, schema, tokens, temperature):
        if purpose == 'ja_deep_plan':
            return {}
        if purpose == 'ja_deep_dialogue_review':
            return dict(grounded=True, coherent=True, fresh=True, notes=[])
        assert purpose == 'ja_deep_dialogue_write'
        assert '試験運行' in data['already_spoken']
        assert '0-0' in schema['properties']['reason']['properties']['anchor']['enum']
        return make_draft(data['segment'], list(data['order'].items()))
    return ask


class AdditionalPassTests(TestCase):
    def test_supplement_search_stops_at_seven_minutes_and_never_crosses_nine(self):
        from ravora.japanese_news_edit import expanded
        story = replace(deep_article(), planned_minutes=10)
        original = [(Line('discussion', 0, '試験運行の背景だよ。'),)]
        more = (Line('discussion', 0, '時刻表はどう変わるかな。'),)
        with TemporaryDirectory() as tmp, patch('ravora.japanese_news_edit.supplement', return_value=more) as write:
            bank = Bank(Path(tmp)/'news.db')
            with patch('ravora.conversation_series.estimated_seconds', return_value=420):
                self.assertEqual(expanded(story, original, bank), original)
                write.assert_not_called()
            with patch('ravora.conversation_series.estimated_seconds', side_effect=[419,121,540,540]):
                self.assertEqual(expanded(story, original, bank), original+[more])
            with patch('ravora.conversation_series.estimated_seconds', side_effect=[419,122,419,122,419,122]):
                self.assertEqual(expanded(story, original, bank, writer=Mock()), original)

    def test_cached_voice_credits_only_valid_chunks_from_the_same_slot(self):
        with TemporaryDirectory() as tmp:
            bank = Bank(Path(tmp)/'news.db')
            story = replace(deep_article(), planned_minutes=10)
            bank.record(SLOT, PICKUP, SLOT-3600, 'ready', story)
            bank.promote(SLOT, PICKUP, 1, story)
            list(paragraphs(story, chapter_writer(), bank))
            texts = [v['current'] for _, v in news_chunks(bank, SLOT, 8)]
            self.assertGreater(len(texts), 3)
            measures = {prep.duration_key(SLOT, texts[0]): 12,
                        prep.duration_key(SLOT, texts[1]): 26,
                        prep.duration_key(SLOT, texts[2]): True,
                        prep.duration_key(SLOT-86400, texts[3]): 10}
            timing = {}
            _, kinds, missing = spoken_minutes(bank, SLOT, measured=measures, breakdown=timing)
            self.assertEqual((kinds['deep'], missing), (1, 0))
            self.assertEqual(timing['measured_chunks'], 1)
            self.assertEqual(timing['total_chunks'], len(texts))
            self.assertEqual(timing['measured_minutes'], 0.2)
            self.assertGreater(timing['estimated_minutes'], 0)

    def test_preparation_live_inspection_and_expression_share_approved_text(self):
        with TemporaryDirectory() as tmp:
            bank = Bank(Path(tmp)/'news.db')
            story = replace(deep_article(), planned_minutes=10)
            bank.record(SLOT, PICKUP, SLOT-3600, 'ready', story)
            bank.promote(SLOT, PICKUP, 1, story)
            original = list(paragraphs(story, chapter_writer(), bank))
            before = spoken_minutes(bank, SLOT)[0]
            send = Mock(side_effect=extra_writer())
            with patch.object(prep.time, 'time', return_value=SLOT-3600):
                for _ in range(2):
                    self.assertEqual(prep.prepare_additions(bank, SLOT, lambda a: send, time.monotonic()+10), 3)
            self.assertEqual(send.call_count, 7)
            self.assertEqual(send.call_args_list[-1].args[0], 'ja_deep_plan')
            offline = Mock(side_effect=AssertionError)
            replay = list(paragraphs(story, offline, bank))
            self.assertEqual(replay[:-3], original)
            self.assertEqual(replay[-3][1].check, 'ja-news/question/choice-1')
            self.assertTrue(any(state['section']=='question' and '本数' in state['current']
                                for _, state in news_chunks(bank, SLOT, 8)))
            minutes, kinds, missing = spoken_minutes(bank, SLOT)
            self.assertGreater(minutes, before)
            self.assertEqual((kinds['deep'], missing), (1,0))
            offline.assert_not_called()

    def test_reject_whole_exchange_on_missing_answer_repetition_or_failed_review(self):
        a = deep_article()
        angle, parts = ANGLES[0]
        good = make_draft(angle, parts)
        valid = dict(grounded=True, fresh=True, coherent=True)
        for draft, review, prior in [(good,valid,good['scene']['speech']), (dict(good,answer={}),valid,''),
                                    (dict(good,reason=good['question']),valid,''), (good,dict(valid,fresh=False),''),
                                    (good,dict(valid,coherent=1),''), (good,dict(valid,grounded=False),'')]:
            self.assertEqual(supplement(a, Mock(side_effect=[draft,review]),angle,parts,prior), ())

    def test_question_is_followed_by_ray_answer_regardless_of_provider_field_order(self):
        angle, parts = ANGLES[0]
        draft = make_draft(angle,parts)
        reverse = dict(reversed(tuple(draft.items())))
        good = dict(grounded=True, fresh=True, coherent=True)
        lines = supplement(deep_article(), Mock(side_effect=[reverse, good]),angle,parts,'')
        self.assertEqual([l.text for l in lines[1:4]], [draft[k]['speech'] for k in ('question','answer','reason')])
        self.assertEqual(lines[1].check, 'ja-news/question/choice-1')

    def test_similar_account_or_single_source_comparison_is_not_new(self):
        self.assertTrue(repeated_sentence('今季の十二月からバスの本数が増えるそうだよ。',
                                          [compact('今季の12月からバスの本数が増えるそうです。')]))
        angle, parts = ANGLES[1]
        draft = make_draft(angle,parts)
        draft['second']['anchor']='0-0'
        self.assertEqual(supplement(deep_article(),Mock(side_effect=[draft]),angle,parts,''),())

    def test_previously_started_extra_request_is_never_resent(self):
        from ravora.conversation import MemoryStore
        from ravora.japanese_news_bank import request_key
        with TemporaryDirectory() as tmp:
            store = MemoryStore(Path(tmp)/'budget.sqlite3')
            a = deep_article()
            args = ('ja_deep_dialogue_write','説明',{}, {}, 100, .1)
            key = request_key(*args)
            store.start(f'ja-extra-{SLOT}-{a.source_revision}-{key}', 'series-preparation:ja', a.topic_key)
            with patch('ravora.conversation_series.budgeted_inquiry') as model, self.assertRaises(LookupError):
                prep.news_writer(store, None, None, SLOT)(a)(*args)
            model.assert_not_called()

    def test_deadline_prevents_new_work(self):
        bank = Mock()
        bank.deep.return_value = [(PICKUP, replace(deep_article(),planned_minutes=10))]
        writer = Mock(side_effect=AssertionError)
        self.assertEqual(prep.prepare_additions(bank,SLOT,writer,time.monotonic()-1),0)
        writer.assert_not_called()
