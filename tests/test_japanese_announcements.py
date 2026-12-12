import unittest
from datetime import datetime
from unittest.mock import Mock

from ravora.japanese_announcements import BANDAI, FNS, JST, LAWSON, JapaneseAnnouncements
from ravora.world_sources import key


NOW = datetime(2026, 12, 8, 19, tzinfo=JST).timestamp()
PRODUCT = 'https://www.bandai.co.jp/candy/products/2026/1234567890123.html'
CAMPAIGN = 'https://www.lawson.co.jp/lab/tsuushin/art/1234_5678.html'


def trends(*names):
    return {key(n): {'google': (n, i, NOW, NOW, 100)} for i, n in enumerate(names, 1)}


class AnnouncementTests(unittest.TestCase):
    def test_broadcast_night_date_and_phonetic_name(self):
        programme = """<title>2026 FNS歌謡祭 - フジテレビ</title><h1 class=date>UPDATE:2026.12.07</h1>
        <div id=special><ul class=day1><li>1夜 ■12月2日放送</li><li>先週の企画</li></ul></div>
        <div id=special2><ul class=day2><li>2夜 ■12月9日放送</li><li>二組による共演</li></ul></div>"""
        sources = {FNS: programme.encode()}
        get = Mock(side_effect=lambda u: sources.get(u, b''))
        catalog = JapaneseAnnouncements()
        items = catalog.find(trends('エフエヌエス歌謡祭第二夜', '2025 FNS歌謡祭 第2夜', 'FNS歌謡祭'), get, NOW)
        self.assertEqual([(a.trend, a.edition.publisher) for a in items], [('エフエヌエス歌謡祭第二夜', 'フジテレビ')])
        self.assertEqual([s[1] for s in items[0].source_sections][1:], ['二組による共演'])
        self.assertEqual(catalog.find(trends('FNS歌謡祭 第2夜'), get, NOW + 15*86400), ())
        self.assertEqual(catalog.find(trends('FNS歌謡祭 第2夜'), get, NOW - 3*86400), ())

    def test_airtime_belongs_to_one_night_and_longer_series_total_is_excluded(self):
        doc = '''<title>2026 FNS歌謡祭 - フジテレビ</title><h1 class=date>UPDATE:2026.12.01</h1>
        <div id=main><h1>MC：司会者　2026年12月は両夜合計8時間半</h1></div>
        <div id=special><ul class=day1><li>1夜 ■12月2日放送</li><li>第1夜の共演</li></ul></div>
        <div id=tw-area><blockquote class=twitter-tweet><p>2026FNS歌謡祭 第1夜 12月2日(水)18:30～23:18</p>
        <a href="https://x.com/fns_kayousai/status/123">公式投稿</a></blockquote></div>'''
        get = lambda url: doc.encode() if url == FNS else b''
        only, = JapaneseAnnouncements().find(trends('FNS歌謡祭 第一夜'), get, NOW-6*86400)
        facts = ' '.join(section[1] for section in only.source_sections)
        self.assertIn('18:30から23:18まで', facts)
        self.assertNotIn('8時間半', facts)
        self.assertIn('司会者', facts)

    def test_product_identity_dates_and_canonical_url(self):
        detail = f"""<meta property="og:url" content="{PRODUCT}"><div class=itemDetailWrapper><h2>星のカード</h2></div>
        <table class=itemDetailBox><tr><th>発売日</th><td>2026</span>年12月7日 発売</td></tr>
        <tr><th>価格</th><td>税込176円</td></tr></table>"""
        def listed(url):
            return f'<a href="{url}"><b class=itemName>星のカード</b><span class=itemSchedule><i class=fontEn>2026.12.7</i></span></a>'
        index = listed(PRODUCT.replace('www.bandai.co.jp', 'example.org')) + listed(PRODUCT)
        pages = {BANDAI+'2026/12/': index, PRODUCT: detail}
        for edit, expected in (
            (detail, 1), (detail.replace('月7日', '月8日'), 0),
            (detail.replace(PRODUCT, PRODUCT+'?copy'), 0), (detail.replace('星のカード', '別の商品'), 0)):
            with self.subTest(expected=expected):
                pages[PRODUCT] = edit
                get = Mock(side_effect=lambda u: pages[u].encode())
                stories = JapaneseAnnouncements().find(trends('星の カード', '星'), get, NOW)
                self.assertEqual(len(stories), expected)
                if stories:
                    self.assertEqual((stories[0].trend, stories[0].edition.url), ('星の カード', PRODUCT))
                self.assertEqual(get.call_count, 2)

    def test_fair_requires_dated_detail_and_complete_title(self):
        title = '冬のお菓子フェア開催！'
        index = f'<a href="{CAMPAIGN}"><time>2026.12.08</time><b class=lab_top_title_article>{title}</b></a>'
        detail = f"""<meta property="og:url" content="{CAMPAIGN}"><h1 class=article_title_top>{title}</h1>
        <div id=subhead><time>2026.12.08</time></div><div class=blockTemplateArea>
        <p>クッキー<br>12月8日発売<br>ローソン標準価格 120円(税込)</p>
        <p>■プレゼント人数<br>抽選で1名様</p>
        <p><a href="https://x.com/akiko_lawson">公式X</a>をフォローし、対象ポストに<b>「ローソンで冬のお菓子フェア」</b>とコメントを付けて引用ポスト</p></div>"""
        pages = {LAWSON: index, CAMPAIGN: detail}
        get = Mock(side_effect=lambda u: pages.get(u, '').encode())
        catalog = JapaneseAnnouncements()
        names = trends('#ローソンで冬のお菓子フェア', 'お菓子フェア')
        only, = catalog.find(names, get, NOW)
        self.assertEqual((only.trend, only.edition.url), ('#ローソンで冬のお菓子フェア', CAMPAIGN))
        calls = get.call_count
        self.assertEqual(catalog.find(names, get, NOW+1), (only,))
        self.assertEqual(get.call_count, calls)
        pages[CAMPAIGN] = detail.replace('「ローソンで冬のお菓子フェア」', '「別のキャンペーン」')
        self.assertEqual(JapaneseAnnouncements().find(names, get, NOW), ())
        pages[CAMPAIGN] = detail.replace('2026.12.08', '2026.12.09')
        self.assertEqual(catalog.find(names, get, NOW+1201), ())

    def test_offline_publisher_does_not_block_other_sources(self):
        def offline(_url):
            raise OSError('unavailable')
        get = Mock(side_effect=offline)
        catalog = JapaneseAnnouncements()
        self.assertEqual(catalog.find({}, get, NOW), ())
        get.assert_not_called()
        names = trends('FNS歌謡祭第2夜', '試験フェア')
        self.assertEqual(catalog.find(names, get, NOW), ())
        self.assertEqual(get.call_count, 3)
        self.assertEqual(catalog.find(names, get, NOW+179), ())
        self.assertEqual(get.call_count, 3)
        catalog.find(names, get, NOW+181)
        self.assertEqual(get.call_count, 6)

    def test_binding_keeps_japanese_poll_and_drops_an_expired_observation(self):
        from dataclasses import replace
        from types import SimpleNamespace
        from ravora.article_reading import Article, Edition
        from ravora.world_topics import Options, WorldTopics, recorded_trend_feature

        opts = Options('ja', 'JP', 'US', 0, '', article_reading=True)
        worker = SimpleNamespace(opts=opts)
        edition = Edition('ja', '試験商品', '', '試験商品', '2026/12/07', '発行元',
                          PRODUCT, '独自解説', PRODUCT, ())
        story = Article(edition, ('試験商品',), '試験商品', (), NOW+600,
                        origin='publisher_event', discovery_region='JP')
        grouped = {key(story.trend): {'x': (story.trend, 1, NOW, None, 21),
                                      'google': (story.trend, 4, NOW, NOW, 22)}}
        def select(articles, observations):
            return WorldTopics.japanese_articles(worker, articles, observations, {}, (), NOW)
        item, = select((story, story), grouped)
        self.assertTrue(recorded_trend_feature(item.citation(0), opts))
        self.assertEqual((item.discovery, item.google_ranks, item.google_poll), ('google_trends', (4,), 22))
        self.assertEqual(select((item,), {}), ())
        self.assertEqual(select((replace(item, expires=NOW),), grouped), ())
