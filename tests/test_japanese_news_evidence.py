import io
import wave
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from importlib.util import find_spec
from unittest import TestCase, skipUnless
from unittest.mock import Mock

from ravora.article_reading import EditionHeld, Line, measure_feature
from ravora.japanese_news_bank import Bank, article_from, article_json
from ravora.japanese_news_desk import (DEEP_CHAPTERS, SourceBusy, deep_chapters, deep_sources,
                                        numbered_sources, paragraphs, publisher_report, review_sources, widen)
from ravora.japanese_news_edit import supplement
from ravora.japanese_news_evidence import (ALLOCATION, MAX_SOURCES, ChapterSources, broadcast_at,
                                            check_sequence, complementary_reports, elapsed_preview, equivalent,
                                            numeric_variants, planned_feature, repeats_measurement, signature,
                                            supported_detail)
from test_japanese_news_bank import (ANCHOR, BODY, REPORT, SLOT, article, chapter_writer, prep,
                                      publisher_page, report_page)


def _wav_bytes(seconds, rate):
    raw = io.BytesIO()
    with wave.open(raw, 'wb') as wav:
        wav.setparams((1, 2, rate, 0, 'NONE', ''))
        wav.writeframes(b'\x00\x01' * round(seconds*rate))
    return raw.getvalue()


def feature(*bodies):
    sections = tuple(('試験運行', body, f'https://paper{i}.example/1', f'地方紙{i}') for i, body in enumerate(bodies))
    return planned_feature(replace(article(), source_sections=sections, planned_minutes=9))


def plan(a):
    return ChapterSources(a, *numbered_sources(deep_sources(a)))


def line(a, key, refs):
    source, text = refs[key]
    digest = sha256((a.source_sections[int(source)][2] + '\n' + text).encode()).hexdigest()
    return SimpleNamespace(text=text, evidence_sha256=digest)


class FactComparisonTests(TestCase):
    def setUp(self):
        self.article = planned_feature(feature('市の交通局は試験運行を発表した。定価は１００円になる。',
                                               '市民は乗り換えの工夫を語った。定価は１２０円だという。'), slot=SLOT)
        self.material, self.refs = numbered_sources(deep_sources(self.article))

    def test_fact_plan_keeps_one_owner_and_conflicts_never_reenter(self):
        def ask(purpose, prompt, data, *rest):
            self.assertEqual(purpose, 'ja_deep_plan')
            self.assertEqual(data['broadcast_jst'], '2026-12-09T19:00+09:00')
            self.assertEqual(data['numbers']['定価'], {'100円':['0-1'], '120円':['1-1']})
            return dict(what=['0-0','0-1'], background=['0-0','99-0'], impact=[], views=[],
                        ray=['1-0'], extra=['1-1'], omit=[], conflicts=['0-1','1-1'])
        plan = ChapterSources(self.article, self.material, self.refs, ask=ask)
        self.assertEqual(plan.owner, {'0-0':'what', '1-0':'ray'})
        self.assertEqual(set(plan.select('detail')[1]), set(plan.owner))
        self.assertEqual(broadcast_at(article_from(article_json(self.article))), broadcast_at(self.article))
        self.assertFalse(broadcast_at(feature(BODY)))

    def test_missing_or_invalid_plan_is_held(self):
        for result in [None, {}, dict(what=['0-0'], background=[], impact=[], views=[], ray=['1-0'],
                                      conflicts=['0-0'], omit=[], extra=[])]:
            with self.assertRaises(EditionHeld):
                ChapterSources(self.article, self.material, self.refs, ask=lambda *_: result)

    def test_only_candidates_of_the_same_measure_are_compared(self):
        values = numeric_variants({'a':'最速165キロ', 'b':'平均球速は１４７キロ', 'c':'最速は１６３キロ'})
        self.assertEqual(values, {'最速':{'165キロ':['a'], '163キロ':['c']}})
        self.assertFalse(supported_detail('試合の半分を占めるよ。', '全投球の55％は直球だった。'))
        self.assertTrue(supported_detail('投球の半分だね。', '全投球の55％は直球だった。'))
        self.assertFalse(supported_detail('明日の決勝。', '明日の決勝。'))

    def test_same_day_preview_uses_broadcast_time(self):
        stamp = broadcast_at(self.article)
        for text in ['９日の決勝では日本一を争うんだよ。', '12月9日午後4時40分から始まるよ。', '9日19:00に対戦する。']:
            self.assertTrue(elapsed_preview(text, stamp), text)
        for text in ['19日に対戦するよ。', '9日19:30から始まるよ。','9日に開催されたんだ。', '来月の10日に対戦する。']:
            self.assertFalse(elapsed_preview(text, stamp), text)

    def test_cross_chapter_check_cannot_add_lines_or_orphan_a_reason(self):
        def make(key, check):
            row = line(self.article, key, self.refs)
            return Line('discussion', 0, row.text, REPORT, check=check, evidence_sha256=row.evidence_sha256)
        what = make('0-0', 'ja-news/report/what-0')
        second = make('1-0', 'ja-news/report/views-0')
        ray = make('0-1', 'ja-news/view/ray-0')
        def checked(omit):
            return check_sequence(self.article, [(what,), (second,), (ray,)], self.refs, lambda *_: dict(omit=omit))
        self.assertEqual(checked([1]), [(what,), (ray,)])
        for invalid in [[False], [-1], [3], ['1'], [2]]:
            with self.assertRaises(EditionHeld):
                checked(invalid)

    def test_syndication_is_dropped_and_distinct_coverage_is_prioritized(self):
        body = self.article.source_sections[0][1]
        def candidate(text):
            return (('試験', text, 'https://paper.example/2', '別紙'), '2026-12-09')
        extra = candidate('駅前の住民は朝の混雑に合わせた増便を要望した。')
        small = candidate(body+'路線は駅前を通る。')
        options = [candidate(body), small, extra, extra]
        self.assertEqual(list(complementary_reports(self.article.source_sections, options)), [extra, small])

    @skipUnless(find_spec('numpy'), 'Install the youtube-live extras for audio and video tests.')
    def test_only_approved_bulletins_can_play_without_commentary(self):
        line = Line('discussion', 0, '市の交通局が試験運行を発表したよ。', REPORT,
                    check='ja-news/report/0', evidence_sha256='a'*64)

        def render(text):
            return text, None, _wav_bytes(.6, rate=44100)

        with self.assertRaises(EditionHeld):
            measure_feature(article(), [[line]], render, 8)
        bulletin = replace(line, check=line.check+'/bulletin')
        reading, clips = measure_feature(article(), [[bulletin]], render, 8)
        self.assertEqual(list(reading.lines), [bulletin])
        self.assertEqual(set(clips), {line.text})
        with self.assertRaises(EditionHeld):
            measure_feature(article(), [[replace(line, check='ja-news/report/trend')]], render, 8)

    @skipUnless(find_spec('numpy'), 'Install the youtube-live extras for audio and video tests.')
    def test_real_voice_keeps_longer_opinions_and_respects_whole_feature_limit(self):
        def speech(key, text):
            return Line('discussion', 0, text, REPORT, check='ja-news/'+key, evidence_sha256='a'*64)
        report = speech('report/what-0', '試験運行を始めたよ。')
        ray = speech('view/ray-0', '朝に乗りたいな。')
        pair = [speech('question/choice-0', 'どこへ行く？'), speech('view/choice-1', '私は図書館だよ。')]
        for limit, expected in [(2., [report, ray]), (2.2, [report, ray, *pair])]:
            def render(text):
                return text, None, _wav_bytes(.9 if text == report.text else .4, rate=44100)
            reading, clips = measure_feature(self.article, [[report], [ray], pair], render, 8, max_seconds=limit)
            self.assertEqual(list(reading.lines), expected)
            self.assertEqual(set(clips), {l.text for l in expected})


class ChapterTests(TestCase):
    def test_allocator_only_consumes_accepted_anchors(self):
        a = feature(BODY, '昨年の発表がきっかけだった。利用者は駅まで歩く必要がある。運賃は前年より増えた。')
        alloc = plan(a)
        _, first = alloc.select('what')
        self.assertIn('0-0', first)
        self.assertIn('0-0', alloc.select('background')[1])
        alloc.accept([line(a, '0-0', first)])
        for name in ['background', 'impact', 'views', 'ray', 'detail', 'choice', 'compare']:
            self.assertNotIn('0-0', alloc.select(name)[1])
        self.assertEqual(alloc.owner, plan(article_from(article_json(a))).owner)
        self.assertEqual(planned_feature(a), a)

    def test_syndicated_text_is_one_fact_but_changed_values_are_distinct(self):
        template = '東部の交通局は土曜日に走る臨時列車の利用者数を{}人と発表した。'
        a = feature(*(template.format(n) for n in ('１，０００', '1000', '1200')))
        self.assertEqual(set(plan(a).owner), {'0-0', '2-0'})
        self.assertTrue(equivalent(signature(template.format(1200)), signature(template.format(1200)+'という。')))
        self.assertFalse(equivalent(signature('倍率は1.4倍。'), signature('倍率は14倍。')))
        self.assertFalse(equivalent(signature('東京駅に到着。'), signature('大阪駅に到着。')))

    def test_reserved_ids_cannot_be_spoofed_or_used_for_recap(self):
        a = feature(BODY, '利用者には割引の対象が増えた。市の担当者は利用者の反応を語った。')
        writer = chapter_writer()
        audited = []
        def ask(purpose, prompt, data, schema, *args):
            result = writer(purpose, prompt, data, schema, *args)
            if purpose == 'ja_deep_write':
                docs = data['sources']
                keys = {k for d in docs for k in d['excerpts']}
                row = schema['properties']['lines']['items']['anyOf'][0]
                self.assertEqual(set(row['properties']['anchor']['enum']), keys)
                result['recap'] = 'ここで同じ説明を挟むよ。'
                for source, anchor in [('0', ANCHOR), ('9', next(iter(keys))), ('0', '9-99')]:
                    result['lines'].insert(0, dict(kind='report', source=source, anchor=anchor, speech='使えない事実だよ。'))
            else:
                audited.extend(r['speech'] for r in data['lines'])
            return result
        chapters = list(deep_chapters(a, ask))
        self.assertTrue(chapters)
        self.assertNotIn('使えない事実だよ。', audited)
        self.assertFalse(any(l.check.endswith('-recap') for ch in chapters for l in ch))
        used = set()
        for chapter in chapters:
            anchors = {l.evidence_sha256 for l in chapter}
            self.assertFalse(used & anchors)
            used.update(anchors)

    def test_unused_material_returns_after_rejected_review(self):
        a = feature(BODY)
        requests = {}
        writer = chapter_writer()
        def ask(purpose, prompt, data, *args):
            if purpose == 'ja_deep_review':
                return dict(accepted=[], reason_index=-1)
            requests[data['chapter']] = {k for d in data['sources'] for k in d['excerpts']}
            return writer(purpose, prompt, data, *args)
        self.assertFalse(list(deep_chapters(a, ask)))
        self.assertTrue(requests['what'] <= requests['background'])

    def test_no_paid_call_for_credits_or_exhausted_supplements(self):
        ask = Mock(side_effect=AssertionError)
        self.assertFalse(list(deep_chapters(feature('【写真】試験運行の様子。'), ask)))
        a = feature('市内三路線で試験運行を始めた。')
        used = line(a, '0-0', plan(a).references)
        self.assertEqual(supplement(a, ask, 'detail', (), used.text, previous=[[used]]), ())
        self.assertEqual(supplement(a, ask, 'compare', (), ''), ())

    def test_duplicate_quantity_needs_context(self):
        previous = [[SimpleNamespace(text='メジャーの登板は今季２試合にとどまった。')]]
        self.assertTrue(repeats_measurement('メジャー登板がわずか2試合にとどまった点が不安だよ。', previous))
        self.assertFalse(repeats_measurement('別会場では2試合が雨天中止になった。', previous))
        self.assertFalse(repeats_measurement('メジャーの登板は昨季10試合にとどまった。', previous))

    def test_large_feature_keeps_diverse_sources_and_bounded_material(self):
        a = feature(*(''.join(f'担当者{i}が計画の第{j}段階の変更内容を発表した。' for j in range(55))
                      for i in range(10)))
        allocation = plan(a)
        for name, _ in DEEP_CHAPTERS:
            docs, refs = allocation.select(name)
            self.assertEqual((len(docs), len(refs)), (8, 8))
        docs, refs = allocation.select('detail')
        self.assertEqual((len(docs), len(refs)), (10, 40))
        sources = deep_sources(a)
        self.assertEqual(review_sources(sources, [{'source': '9'}], True), [sources[9]])
        self.assertEqual(review_sources(sources, [{'source': '9'}], False), sources)


class PublisherTests(TestCase):
    def test_generic_body_markup_and_metadata_exclude_sidebar(self):
        html = ('<meta property="og:title" content="試験運行"><meta property="og:site_name" content="地域新聞">'
                '<time itemprop="datePublished" datetime="2026-12-09T15:30:00+09:00"></time>'
                '<article><p>特集の案内</p><div class="article-body"><p>' + BODY*4 + '</p>'
                '<aside><p>広告</p></aside><div class="related"><p>関連記事</p></div>'
                '<blockquote class="twitter-tweet"><p>別の話</p></blockquote></div></article>')
        for klass in ['article-body', 'article__body', 'article_body', 'article_txt', 'preview__detail',
                      'entry-content', 'post-contents', 'articledetail-body']:
            with self.subTest(klass=klass):
                data = html.replace('article-body', klass).encode()
                section, stamp = publisher_report('https://paper.example/1', lambda _:data, SLOT)
                self.assertEqual((section[1], section[3], stamp), (BODY*4, '地域新聞', '2026-12-09'))
        for candidate in [html.replace('article-body', 'c-teaser-lead'),
                          html + '<meta itemprop="isAccessibleForFree" content="False">']:
            self.assertIsNone(publisher_report('https://paper.example/1', lambda _:candidate.encode(), SLOT))

    def test_ten_publishers_is_a_ceiling_including_primary(self):
        urls = [f'https://news.yahoo.co.jp/articles/{n:040x}' for n in range(1, 21)]
        fetched = []
        def get(url):
            if 'search?' in url:
                return ''.join(f'<a data-cl-params="_cl_vmodule:srpa;" href="{u}">記事</a>' for u in urls).encode()
            fetched.append(url)
            return report_page('試験運行', f'新聞{urls.index(url)}', BODY*3).encode()
        def ask(purpose, prompt, data, *args):
            if purpose == 'ja_deep_terms':
                return dict(query='市 交通局')
            return dict(same=list(range(len(data['candidates']))))
        a = widen(article(), get, SLOT, ask, limit=100)
        self.assertEqual(len(fetched), MAX_SOURCES-1)
        self.assertEqual(len(set(p for *_, p in a.source_sections)), 10)
        self.assertEqual(dict(a.source_dates)[REPORT], '2026-12-09')
        self.assertIs(widen(a, get, SLOT, Mock(side_effect=AssertionError)), a)

    def test_saved_trend_links_use_same_event_review_and_round_trip(self):
        a = replace(article(), trend='試験運行', trend_observation=('google','2026-12-09T15:30:00+09:00',None))
        links = [(f'https://paper{i}.example/story',f'地方紙{i}') for i in range(1, 13)]
        def fetch(url):
            publisher = dict(links)[url]
            return publisher_page('試験運行', BODY*3+publisher+'が調査した。', ld=True).replace(
                '例示新聞'.encode(), publisher.encode())
        writer = chapter_writer()
        def ask(purpose, prompt, data, *args):
            if purpose == 'ja_deep_terms':
                return dict(query='市 交通局')
            if purpose == 'ja_deep_match':
                return dict(same=[dict(id=r['id'], reference=ANCHOR, candidate=ANCHOR) for r in data['candidates']])
            return writer(purpose, prompt, data, *args)
        bank = Bank(Path(self.enterContext(TemporaryDirectory()))/'bank.sqlite3')
        key = 'trend:試験運行'
        bank.record(SLOT, key, 1, 'ready', a, category='local')
        result = prep.deepen(bank, SLOT, lambda _: ask, clock=lambda: SLOT-3600, log=lambda *_: None,
                             get=Mock(side_effect=AssertionError), trend_links={'試験運行':links}, fetch_primary=fetch)
        self.assertEqual(result['written'], 1)
        (_, saved), = bank.deep(SLOT, SLOT)
        self.assertIn(ALLOCATION, saved.retrieval)
        self.assertEqual((len(saved.source_sections),len(saved.event_checks)), (10,9))
        self.assertTrue(list(paragraphs(saved, Mock(side_effect=AssertionError), bank)))

    def test_timeout_is_not_converted_to_rejection(self):
        a = replace(article(), trend='試験運行', trend_observation=('google','2026-12-09T15:30:00+09:00',None))
        with self.assertRaises(SourceBusy):
            widen(a, Mock(), SLOT, Mock(return_value=dict(query='市 交通局')),
                  links=[('https://paper.example/1','地方紙')], fetch_primary=Mock(side_effect=TimeoutError))
