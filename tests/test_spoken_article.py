"""単一の資料の抜粋で音声の検索対象が確かめられること。通信も実データも使わない。"""

import importlib.util
import unittest
from unittest.mock import Mock, patch

from ravora import developer_reference as dr, spoken_article as article


def selected(query):
    text = dr.spoken_query(query).text
    return dr.article_subject(text, dr.categories(text), dr.spoken_terms(text))


class Selection(unittest.TestCase):
    def test_open_once_without_a_query_and_keep_the_fallback(self):
        with patch.object(article, '_dictionary') as dictionary:
            self.assertTrue(article.prepare_dictionary())
            dictionary.assert_called_once_with()
            dictionary.return_value.tokenizer.assert_not_called()
            dictionary.return_value = None
            self.assertFalse(article.prepare_dictionary())
            self.assertIsNone(selected('きのうのニュースで博物館の記事はあった？'))

    def test_without_dictionary_use_current_terms(self):
        with patch.object(article, '_dictionary', return_value=None):
            self.assertIsNone(selected('この前の記事で東京タワーの話をしてたよね'))
        with patch.object(article, '_dictionary') as dictionary:
            for text in ('費用は？', '好きな食べ物は？', 'さっきのコメントにあるニュース',
                         '秘密のAPIキーが書かれた記事', 'what did you say about the news?'):
                self.assertIsNone(selected(text))
            dictionary.assert_not_called()

    def test_dictionary_error_does_not_log_input(self):
        with patch.object(article, '_dictionary') as dictionary:
            dictionary.return_value.tokenizer.side_effect = RuntimeError('question')
            with self.assertLogs(article.__name__, 'WARNING') as log:
                self.assertIsNone(selected('昨日の原稿で植物園を紹介したかな'))
            self.assertNotIn('question', repr(log.output))
            self.assertNotIn('植物園', repr(log.output))

    def test_correction_cannot_reinstate_a_superseded_topic_in_fallback(self):
        db = Mock()
        with patch.object(article, '_dictionary', return_value=None):
            key = selected('東京駅じゃなくて京都駅の記事を教えて')
            self.assertEqual(key.terms, ('京都駅',))
            self.assertIsNone(selected('「東京駅じゃなくて京都駅」の記事を教えて'))
        for dictionary in (None, article._dictionary()):
            with patch.object(article, '_dictionary', return_value=dictionary):
                query = '東京駅じゃなくてあの記事を教えて'
                target = selected(query)
                self.assertFalse(target.matches('東京駅'))
                self.assertEqual(dr.material(db, query, {'news'}, dr.spoken_terms(query), None,
                                             article=target), [])
        db.execute.assert_not_called()

    def test_article_evidence_has_to_be_inside_one_returned_excerpt(self):
        db = Mock()
        rows = {
            'articles': [(9, '東京の街', '商店街の話'), (8, '東京の街', 'タワーの由来'),
                         (7, '大阪', 'タワーの高さ'), (6, '各地の名所', '東京' + 'あ'*550 + 'タワーの展望台'),
                         (5, '東京タワー', 'コメントの紹介')],
            'scripts': [(10, 'タワー', '東京新聞', ['大阪の風景'], True),
                        (11, '東京の名所', '新聞', ['タワーの展望台'], True)],
            'lineup': [(11, '東京', '観光', '祭り')],
            'topics': [(11, 'タワー', '観光', '観光施設', '施設')],
            'trends': [(12, 'タワー', 1, '公開記事', '大阪', '観光施設')],
        }

        def fetch(sql, values=()):
            name = sql.split('ray_console_')[-1].split()[0]
            self.assertLessEqual(len(values), 7)
            if name == 'backgrounds':
                return [('2026-12-25', '東京のお店の話')]
            return Mock(fetchall=lambda: rows.get(name, []))

        db.execute.side_effect = fetch
        query = '東京タワーの記事'
        key = article.ArticleSubject(('東京タワー', '東京', 'タワー'), (('東京', 'タワー'),))
        result = dr.material(db, query, {'news'}, dr.spoken_terms(query), None, article=key)
        self.assertEqual({i['source'] for i in result}, {'配信で読み上げた記事', '準備済み特集原稿・放送未確認'})
        self.assertEqual({i['text'] for i in result}, {'東京の街。タワーの由来', '東京の名所。新聞 タワーの展望台'})


@unittest.skipUnless(importlib.util.find_spec('sudachipy') and importlib.util.find_spec('sudachidict_core'),
                     'spoken-search が未導入')
class Sudachi(unittest.TestCase):
    def test_pieces_and_similar_names(self):
        for word, positive, negative in (
                ('東京タワー', '東京の観光名所。タワーを特集', '東京で桜が咲いた'),
                ('みかんジュース', 'みかんジュースの生産', 'みかん農園を取材'),
                ('東京都庁', '都庁の窓から東京を眺める', '京都の街'),
                ('ラジオ放送', '地域のラジオ放送', 'ラジオの修理'),
                ('とうもろこし', 'トウモロコシの生産', 'トマトの収穫'),
                ('ハロウィーン', 'ハロウィンの翌日', '春の行事'),
                ('蛍の光', '蛍が放つ光', '蛍の生息地域'),
                ('りんかい線', 'りんかい線の旅', '新幹線の旅'),
                ('おにぎり', 'おにぎりの具', 'お好み焼きの歴史')):
            with self.subTest(word=word):
                key = selected('えっと先週のニュースで' + word + 'を取り上げたよね')
                self.assertTrue(key.matches(positive))
                self.assertFalse(key.matches(negative))
                self.assertLessEqual(len(key.terms), 6)

    def test_no_topic_on_calendar_or_position(self):
        for text in ('昨日のニュースは？', '一つ前の記事で何を話した？', 'きのうのニュースを教えて',
                     '2026年12月26日の記事は？', '先週の特集原稿は？'):
            with self.subTest(text=text):
                self.assertIsNone(selected(text))

    def test_correction_drops_old_topic_and_multiple_users_do_not_share_results(self):
        from concurrent.futures import ThreadPoolExecutor
        samples = ['東京駅じゃなくて京都駅の記事は？', '空港ではなく駅弁のニュースを教えて'] * 8
        with ThreadPoolExecutor(max_workers=3) as pool:
            for key, (keep, drop) in zip(pool.map(selected, samples),
                                          [('京都駅', '東京駅'), ('駅弁', '空港')] * 8, strict=True):
                self.assertTrue(key.matches(keep))
                self.assertFalse(key.matches(drop))
                self.assertNotIn(drop, key.terms)
