from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from ravora.article_reading import EditionHeld, Line
from ravora.japanese_news_bank import Bank
from ravora.japanese_news_desk import Desk, paragraphs, trend_article
from ravora.news_policy import political
from test_japanese_news_bank import article, SLOT, PICKUP, prep


class PoliticsTests(TestCase):
    def test_editorial_boundary(self):
        for text in ('非核三原則の見直し', '安保３文書','大阪市長選','党間協議','政府の新方針','福岡県議会の視察',
                     '消費減税法の採決','国会の会期末','予算案','選\u200b 挙','外交交渉','経済政策','米大統領','General Election'):
            self.assertTrue(political(text),text)
        for text in ('人気投票','野球のファン投票','映画の公開日','国会図書館の展示','new game selection'):
            self.assertFalse(political(text),text)

    def test_bank_deep_trend_live_refresh_and_second_report(self):
        bank=Bank(Path(self.enterContext(TemporaryDirectory()))/'news.sqlite3')
        good=article()
        bad=replace(good,source_sections=(*good.source_sections,('続報','新しい外交政策です。','other','別社')))
        for key in ('short','deep'):
            bank.record(SLOT,key,1,'ready',bad)
        bank.promote(SLOT,'deep',1,replace(bad,planned_minutes=5))
        self.assertEqual(bank.candidates(SLOT),[])
        desk=Desk(bank,SLOT,SLOT)
        desk.add(bad)
        self.assertEqual(desk.items(SLOT,SLOT),())
        ask=Mock(side_effect=AssertionError('writer reached'))
        for a in (bad,replace(good,trend='国民投票')):
            with self.assertRaises(EditionHeld):
                list(paragraphs(a,ask,bank))
        self.assertIsNone(trend_article('与党の政策','google',None,None,ask,SLOT,SLOT+600))
        ask.assert_not_called()
        desk.add(good)
        self.assertEqual(desk.items(SLOT,SLOT),(good,))

    def test_listing_excluded_before_writer(self):
        bank=Bank(Path(self.enterContext(TemporaryDirectory()))/'news.sqlite3')
        reject=Mock(side_effect=AssertionError('fetch or model reached'))
        with patch.object(prep,'todays_pickups',return_value=[(PICKUP,'来月の市長選')]):
            prep.prepare(bank,SLOT,reject,reject,clock=lambda:SLOT-3600,log=lambda *_:None)
        self.assertEqual(bank.summary(SLOT),{'held':1})
        reject.assert_not_called()

    def test_danger_in_later_copy_holds_whole_script_before_first_yield(self):
        safe=Line('report',0,'新作の発売が決まりました。')
        for late in (replace(safe,text='首相も発表した。'),replace(safe,desk_note='議員の見解'),
                     replace(safe,question='どの政党？'),replace(safe,text='a@example.invalid')):
            with patch('ravora.japanese_news_desk._edited_chapters',return_value=iter([(safe,),(late,)])):
                with self.assertRaises(EditionHeld):
                    next(paragraphs(article(),Mock()))
