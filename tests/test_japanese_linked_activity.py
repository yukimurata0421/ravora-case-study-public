import json
import unittest
from collections import Counter
from datetime import datetime

from ravora import japanese_linked_activity as la
from ravora.conversation_series import estimated_seconds
from ravora.japanese_announcements import JST
from ravora.japanese_shared_links import linked_record

URL = 'https://example-quiz.jp/sample-quiz/'
OBSERVED = int(datetime(2026, 12, 8, 18, 0, tzinfo=JST).timestamp())


def html(*, graph, body, og_url=URL, site='サンプル診断室', title='サンプル作品キャラ診断｜あなたは誰？',
         meta=()):
    tags = ''.join(f'<meta property="{k}" content="{v}">' for k, v in
                   [('og:url', og_url), ('og:site_name', site), ('og:title', title), *meta])
    ld = f'<script type="application/ld+json">{json.dumps({"@graph": graph}, ensure_ascii=False)}</script>'
    return f'<html><head><title>{title}</title>{tags}{ld}</head><body><main>{body}</main></body></html>'.encode()


SITE = {'@type': 'WebSite', '@id': 'https://example-quiz.jp/#website', 'url': 'https://example-quiz.jp/',
        'name': 'サンプル診断室', 'publisher': {'@id': 'https://example-quiz.jp/#person'}}
OWNER = {'@type': 'Person', '@id': 'https://example-quiz.jp/#person', 'name': 'サンプル診断室 運営者'}
QUIZ_BODY = ('<h1>サンプル作品キャラ診断</h1><p>全12問 ・ 約2分 ・ 無料</p>'
             '<button id="start">はじめる</button><button id="save">画像を保存</button>'
             '<p>サンプル作品の登場人物から近い1人を探す診断です。出演者の山田さんも登場します。</p>'
             '<p>非公式ファン診断です。作品の公式企画ではありません。</p>')


def quiz(**over):
    post = {'@type': 'BlogPosting', '@id': URL + '#blogposting', 'datePublished': '2026-12-07T18:00:00+09:00',
            'dateModified': '2026-12-07T18:30:00+09:00', 'author': {'@id': 'https://example-quiz.jp/#person'},
            'publisher': {'@id': 'https://example-quiz.jp/#person'}}
    post.update(over.pop('post', {}))
    return html(graph=[SITE, OWNER, post, *over.pop('extra', [])], body=over.pop('body', QUIZ_BODY), **over)


def judge(data, term='サンプル作品キャラ診断', url=URL, **kw):
    return la.assess(url, data, term=term, observed=OBSERVED, witness_count=3, **kw)


class OperatorProject(unittest.TestCase):
    def test_project_is_spoken_about_only_through_its_own_page(self):
        d = judge(quiz())
        self.assertTrue(d.accepted, d.reason)
        self.assertEqual((d.kind, d.provider, d.title), ('operator_project', 'サンプル診断室', 'サンプル作品キャラ診断'))
        self.assertIn('「全12問・約2分・無料」と書かれています', d.entry_script)
        self.assertIn('「画像を保存」のボタン', d.entry_script)
        self.assertIn('非公式と明記しており、トレンド入りの原因かどうかは確認できていません', d.entry_script)
        self.assertNotIn('山田', d.entry_script)          # nothing about performers or the original work
        self.assertNotIn('「「', d.entry_script)
        self.assertEqual(d.seconds, round(estimated_seconds([d.entry_script], 'ja'), 1))
        self.assertEqual(d.fact_seconds, round(estimated_seconds([f['sentence'] for f in d.facts], 'ja'), 1))
        self.assertLess(d.fact_seconds, d.seconds)
        self.assertFalse(any('非公式' in f['sentence'] or 'について' in f['sentence'] for f in d.facts))

    def test_missing_controls_conditions_or_notice_is_an_introduction_page(self):
        for body in (QUIZ_BODY.replace('<button id="start">はじめる</button><button id="save">画像を保存</button>', ''),
                     QUIZ_BODY.replace('<p>全12問 ・ 約2分 ・ 無料</p>', ''),
                     QUIZ_BODY.replace('非公式ファン診断です。作品の公式企画ではありません。', '当社公式の診断です。'),
                     QUIZ_BODY.replace('非公式ファン診断です。作品の公式企画ではありません。',
                                       '運営元は「本作の非公式ファン企画」と紹介した。')):
            d = judge(quiz(body=body))
            self.assertFalse(d.accepted)
            self.assertEqual(d.kind, 'third_party')

    def test_several_reporters_and_article_links_only_are_not_an_operator_project(self):
        reporters = [{'@type': 'Person', 'name': f'記者{i}', 'url': f'https://example-quiz.jp/author/{i}/'} for i in 'ab']
        links = ''.join(f'<li><a href="https://example-quiz.jp/news/{i}/">関連記事{i}</a></li>' for i in range(5))
        body = f'<h1>サンプル作品キャラ診断 まとめ</h1><p>全12問 ・ 約2分</p><ul>{links}</ul><p>当社公式ではありません。非公式。</p>'
        for post in ({'author': reporters}, {'author': [{'@id': 'https://example-quiz.jp/#person'}, reporters[0]]}):
            d = judge(quiz(post=post, body=body + '<button>はじめる</button>'))
            self.assertFalse(d.accepted)
        d = judge(quiz(body=body, title='公式 サンプル作品キャラ診断 当社'))
        self.assertFalse(d.accepted)


class SecondaryAndDates(unittest.TestCase):
    def test_relayed_news_is_reached_but_never_scripted(self):
        news = {'@type': 'NewsArticle', 'mainEntityOfPage': {'@id': URL}, 'datePublished': '2026-12-08T14:00:00+09:00',
                'author': {'@type': 'Organization', 'name': '日刊サンプル'},
                'publisher': {'@type': 'Organization', 'name': 'サンプルポータル'}}
        d = judge(html(graph=[news], site='サンプルポータル', body='<p>サンプル作品キャラ診断が話題に。事務所が「当社は」と声明。</p>'))
        self.assertFalse(d.accepted)
        self.assertEqual((d.kind, d.provider, d.distributor), ('secondary_report', '日刊サンプル', 'サンプルポータル'))
        view = la.public_view(d)
        self.assertNotIn('entry_script', view)
        self.assertNotIn('title', view)

    def test_page_identity_and_dates(self):
        self.assertIn('正規URL', judge(quiz(og_url='https://example-quiz.jp/other-article/')).reason)
        late = judge(quiz(post={'dateModified': '2026-12-08T19:00:00+09:00'}))
        self.assertEqual(late.reason, '観測後に掲載・更新')
        same_day = quiz(post={'datePublished': '2026-12-08', 'dateModified': '2026-12-08'})
        self.assertIn('日付のみ', judge(same_day).reason)
        self.assertTrue(judge(quiz(post={'datePublished': '2026-12-07', 'dateModified': '2026-12-07'})).accepted)
        # A related article embedded in the page neither delays nor dates the page itself.
        related = {'@type': 'BlogPosting', '@id': 'https://example-quiz.jp/older/#blogposting',
                   'datePublished': '2026-12-08T20:00:00+09:00', 'dateModified': '2026-12-08T20:00:00+09:00'}
        self.assertTrue(judge(quiz(extra=[related])).accepted)
        old = quiz(post={'datePublished': '2026-11-01T10:00:00+09:00', 'dateModified': '2026-11-01T10:00:00+09:00'},
                   extra=[dict(related, datePublished='2026-12-08T10:00:00+09:00', dateModified='2026-12-08T10:00:00+09:00')])
        self.assertIn('3日超前', judge(old).reason)


class IssuerAttribution(unittest.TestCase):
    def test_company_words_inside_a_quotation_are_not_the_page_speaking(self):
        url = 'https://sample-shop.co.jp/news/2026/1208.html'
        def page(statement):
            return (f'<html><head><title>お知らせ</title><meta property="og:title" content="新商品のお知らせ">'
                    f'<meta property="og:url" content="{url}"><meta property="article:published_time" content="2026-12-08T10:00:00+09:00">'
                    f'</head><body><a href="/company/">会社概要</a><main><p>{statement}</p><p>発売日は12月20日です。価格は500円です。</p>'
                    '</main></body></html>').encode()
        entries = [{'userId': u, 'screenName': u, 'displayTextBody': '新商品', 'createdAt': str(OBSERVED - 60),
                    'urls': [{'expandedUrl': url}]} for u in 'ab']
        reasons = []
        for statement in ('取引先は「当社は新商品を発売いたします」と述べた。', '当社は新商品を発売いたします。'):
            audit = Counter()
            linked_record(url, lambda u, s=statement: page(s), '新商品', entries, OBSERVED, audit=audit)
            reasons.append(audit)
        self.assertEqual(reasons[0], Counter({'一次資料の発行元を確定できず': 1}))
        self.assertNotIn('一次資料の発行元を確定できず', reasons[1])


class Tally(unittest.TestCase):
    def test_witnesses_need_distinct_accounts_and_texts_before_observation(self):
        e = lambda user, body, at=OBSERVED - 60: {'userId': user, 'displayTextBody': body, 'createdAt': str(at),
                                                  'urls': [{'expandedUrl': URL}]}
        counts = la.witnesses([e('a', 'x'), e('a', 'y'), e('b', 'x'), e('c', 'z', OBSERVED + 60), e('d', 'w'), e('', '匿名'),
                               e('e', '過去', OBSERVED - 21601), e('f', 'https://example.jp')], OBSERVED)
        self.assertEqual(counts[URL], 2)

    def test_missing_post_capture_preserves_topic_with_reason(self):
        def missing(url):
            raise FileNotFoundError
        result, = la.collect('対象', OBSERVED, missing)
        self.assertFalse(result.accepted)
        self.assertIn('観測時の投稿資料なし', result.reason)

    def test_repeat_adds_no_new_seconds_and_plan_is_untouched(self):
        plan = {'slot': 1, 'topics': [{'title': 't', 'article': {'origin': 'wiki_background', 'trend': 'サンプル作品キャラ診断',
                                                                 'x_observed': OBSERVED}},
                                      {'title': 'p', 'article': {'origin': 'publisher_event'}}]}
        frozen = json.dumps(plan)
        accepted = judge(quiz())
        first = la.slot_report(plan, lambda *a: [accepted], earlier=(seen := {}))
        second = la.slot_report(dict(plan, slot=2), lambda *a: [accepted], earlier=seen)
        self.assertEqual((first['body_seconds'], first['fact_seconds']), (accepted.seconds, accepted.fact_seconds))
        self.assertEqual((second['body_seconds'], second['fact_seconds'], second['repeat_seconds']), (0, 0, accepted.seconds))
        self.assertEqual(second['topics'][0]['status'], 'repeat_only')
        self.assertEqual(json.dumps(plan), frozen)


if __name__ == '__main__':
    unittest.main()
