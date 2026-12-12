from dataclasses import replace
from unittest import TestCase
from unittest.mock import Mock

from ravora.article_reading import Article, Edition, EditionHeld
from ravora.news_followup import feature_paragraphs


class JapaneseNewsDeskTests(TestCase):
    def test_event_match_requires_more_than_a_name_or_common_announcement(self):
        from ravora.japanese_news_desk import event_evidence, repeated_event
        def event(title,lead):
            return event_evidence(title,[lead])
        game = event('青山選手が活躍','新聞によると、青山選手が港クラブ戦で得点とリバウンドのダブルダブルを記録した。')
        self.assertTrue(repeated_event(game,event('青山選手が今季２度目の活躍',
                        '別紙によれば、青山選手が港クラブ戦で今季二度目のダブルダブルを記録した。')))
        self.assertFalse(repeated_event(game,event('青山選手の契約更新','青山選手が来季の契約を更新した。')))
        boilerplate = '春のゲーム発表会で新作を発表しました。複数の機種とパソコンに対応する予定です。'
        self.assertFalse(repeated_event(event('白い森 2027年発売',boilerplate+'森を歩く。'),
                                        event('赤い海 2027年発売',boilerplate+'海を泳ぐ。')))
        fall = event('株価が急落','東京市場で日経平均株価が一時二千円下落しました。')
        self.assertTrue(repeated_event(fall,event('東京株安','東京市場で日経平均株価は二千円を超える下落でした。')))
        self.assertFalse(repeated_event(fall,event('金利の動き','国債の利回りが低下しました。')))

    def test_trend_and_opinion_cannot_replace_an_omitted_news_report(self):
        from ravora.article_reading import Line, measure_feature
        from test_twitch_playout import _wav_bytes
        chapters = [(Line('discussion',0,text,self.url,'試験運行','ja-news/'+check,'a'*64),)
                    for text,check in (('試験運行がトレンドです。','report/trend'),('便利になりそうだね。','view/1'))]
        with self.assertRaises(EditionHeld):
            measure_feature(self.article,chapters,lambda text:(text,None,_wav_bytes(.2)),8)

    def setUp(self):
        self.url = 'https://news.yahoo.co.jp/articles/' + 'a' * 40
        publisher = '放送局'
        self.anchor = '今月から開始した週末の試験運行'
        self.section = ('試験運行', self.anchor + 'について報告しました。', self.url, publisher)
        self.article = Article(Edition('ja','試験運行','試験運行','試験運行','2026-12-09',publisher,
                                      self.url,'','',()), (), '', (), 100, origin='publisher_event',
                               discovery='yahoo_jp_news', discovery_region='JP', source_sections=(self.section,))
        self.lines = [dict(source='放送局',anchor=self.anchor,kind='report',speech='放送局が週末の試験運行を伝えています。'),
                      dict(source='0',anchor=self.anchor,kind='view',speech='週末だけなら、通勤と買い物とで受ける恩恵が変わりそうです。')]

    def prepare(self, review, *, article=None, lines=None):
        ask = Mock(side_effect=[dict(lines=lines or self.lines), review])
        return list(feature_paragraphs(article or self.article, (), ask)), ask

    def test_unique_publisher_and_exact_anchor_bind_to_the_same_document(self):
        result, ask = self.prepare(dict(accepted=[0, 1], reason_index=1))
        self.assertEqual([chapter[0].source for chapter in result], [self.url, self.url])
        review_packet = ask.call_args.args[2]
        self.assertEqual([row['source'] for row in review_packet['lines']], ['0', '0'])

    def test_ambiguous_publisher_or_anchor_from_another_document_cannot_support_an_opening(self):
        extra = ('別の資料', self.anchor, 'https://news.yahoo.co.jp/articles/' + 'b' * 40, '放送局')
        with self.assertRaises(EditionHeld):
            self.prepare(dict(accepted=[0], reason_index=0), article=replace(self.article, source_sections=(self.section, extra)))
        with self.assertRaises(EditionHeld):
            self.prepare(dict(accepted=[0], reason_index=0), lines=[dict(self.lines[0], anchor='本文にはない一文'), self.lines[1]])

    def test_a_rejected_or_missing_reason_holds_the_story(self):
        for verdict in (dict(accepted=[0], reason_index=1), dict(accepted=[0, 1], reason_index=-1),
                        dict(accepted=[0, 1], reason_index=0)):
            with self.subTest(verdict=verdict), self.assertRaises(EditionHeld):
                self.prepare(verdict)
