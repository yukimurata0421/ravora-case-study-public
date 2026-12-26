from importlib.util import find_spec
from unittest import skipUnless
from dataclasses import replace
from datetime import datetime
import importlib.util
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from ravora.article_reading import Article, Edition, EditionHeld
from ravora.japanese_announcements import JST
from ravora.japanese_news_bank import Bank, article_from, article_json
from ravora.japanese_news_desk import Desk, paragraphs

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('prepare_japanese_news', ROOT/'scripts'/'prepare_japanese_news.py')
prep = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = prep
spec.loader.exec_module(prep)

SLOT = int(datetime(2026, 12, 9, 19, tzinfo=JST).timestamp())
PICKUP = 'https://news.yahoo.co.jp/pickup/6500001'
REPORT = 'https://news.yahoo.co.jp/articles/' + 'a' * 40
ANCHOR = '今月から開始した週末の試験運行'
BODY = ANCHOR + 'について、市の交通局は利用者の声を集めたうえで来年度の本格運行を判断すると説明しました。対象は市内の三路線です。'


def article(revision='r1'):
    section = ('試験運行', BODY, REPORT, '放送局')
    return Article(Edition('ja','試験運行','試験運行','試験運行','2026-12-09','放送局',REPORT,'','',(),references=(PICKUP,)),
                   ('試験運行',), '', (PICKUP,), SLOT+7200, origin='publisher_event', discovery='yahoo_jp_news',
                   discovery_region='JP', source_sections=(section,), source_revision=revision)


DRAFT = dict(lines=[dict(source='0',anchor=ANCHOR,kind='report',speech='放送局が、週末の試験運行について伝えています。'),
                    dict(source='0',anchor=ANCHOR,kind='view',speech='週末だけなら、通勤より買い物の人に効きそうだと思います。')])
REVIEW = dict(accepted=[0, 1], reason_index=1)


def pages(listing_time='12/9(水) 15:00'):
    listing = f'<a href="{PICKUP}"><time>{listing_time}</time>週末の試験運行</a>'
    pickup = f'<a href="{REPORT}">記事全文を読む</a>'
    ld = json.dumps({'@type':'NewsArticle','headline':'週末の試験運行','datePublished':'2026-12-09T14:30:00+09:00',
                     'author':{'name':'放送局'}}, ensure_ascii=False)
    report = f'<script type="application/ld+json">{ld}</script><div class="article_body"><p>{BODY}</p></div>'
    table = {'https://news.yahoo.co.jp/topics/top-picks': listing, PICKUP: pickup, REPORT: report}
    return lambda url: table.get(url, '' if '/topics/top-picks?page=' in url else None).encode()


class BankTests(TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.bank = Bank(Path(self.tmp.name)/'ja-news-bank.sqlite3')

    def tearDown(self):
        self.tmp.cleanup()

    def test_article_round_trip_is_identical(self):
        a = article()
        self.assertEqual(article_from(article_json(a)), a)

    def test_banked_responses_replay_without_a_model_call_and_still_validate(self):
        first = Mock(side_effect=[DRAFT, REVIEW])
        lines = [l.text for c in paragraphs(article(), first, self.bank) for l in c]
        self.assertEqual(first.call_count, 2)
        offline = Mock(side_effect=AssertionError('model called on air'))
        self.assertEqual([l.text for c in paragraphs(article(), offline, self.bank) for l in c], lines)
        offline.assert_not_called()

    def test_a_changed_source_revision_is_written_again(self):
        list(paragraphs(article(), Mock(side_effect=[DRAFT, REVIEW]), self.bank))
        again = Mock(side_effect=[DRAFT, REVIEW])
        list(paragraphs(article('r2'), again, self.bank))
        self.assertEqual(again.call_count, 2)

    def test_changed_evidence_never_reuses_a_banked_response(self):
        list(paragraphs(article(), Mock(side_effect=[DRAFT, REVIEW]), self.bank))
        # Same revision label, different evidence text: the request differs, so the writer runs again
        # and the on-air anchor check rejects the stale draft it returns.
        changed = Article(**{**article().__dict__, 'source_sections': (('試験運行', '別の本文です。'*20, REPORT, '放送局'),)})
        fresh = Mock(side_effect=[DRAFT, REVIEW])
        with self.assertRaises(EditionHeld):
            list(paragraphs(changed, fresh, self.bank))
        self.assertEqual(fresh.call_count, 1)

    def test_desk_starts_with_ready_stories_and_skips_every_banked_pickup(self):
        self.bank.record(SLOT, PICKUP, 3, 'ready', article())
        self.bank.record(SLOT, 'https://news.yahoo.co.jp/pickup/6500002', 2, 'held', article('r9'))
        self.bank.record(SLOT, 'https://news.yahoo.co.jp/pickup/6500003', 1, 'unreadable')
        desk = Desk(self.bank, SLOT, SLOT - 60)
        self.assertEqual(list(desk.rows), [REPORT])
        self.assertEqual(len(desk.seen), 3)
        self.assertEqual(Desk(self.bank, SLOT, SLOT + 7200).rows, {})  # expired at slot end
        self.assertEqual(Desk(self.bank, SLOT + 86400, SLOT).rows, {})  # another day's slot


class PrepareTests(TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.bank = Bank(Path(self.tmp.name)/'ja-news-bank.sqlite3')
        self.now = SLOT - 3*3600  # 16:00 JST

    def tearDown(self):
        self.tmp.cleanup()

    def run_once(self, ask, **kw):
        return prep.prepare(self.bank, SLOT, pages(), lambda a: ask, clock=lambda: self.now, log=lambda *_: None, **kw)

    def test_a_pass_banks_the_story_and_a_later_pass_does_not_rewrite_it(self):
        ask = Mock(side_effect=[DRAFT, REVIEW, {}])  # no search query: the story stays short news
        result = self.run_once(ask)
        self.assertEqual((result['ready'], result['bank']), (1, {'ready': 1}))
        again = Mock(side_effect=AssertionError)
        self.assertEqual(self.run_once(again)['new'], 0)
        desk = Desk(self.bank, SLOT, SLOT)
        self.assertEqual(len(desk.rows), 1)
        on_air = list(paragraphs(next(iter(desk.rows.values())), Mock(side_effect=AssertionError), self.bank))
        self.assertTrue(on_air)

    def test_editor_rejection_is_banked_as_held(self):
        result = self.run_once(Mock(side_effect=[DRAFT, dict(accepted=[], reason_index=-1)]))
        self.assertEqual(result['held'], 1)
        self.assertEqual(Desk(self.bank, SLOT, SLOT).rows, {})

    def test_budget_stop_leaves_the_pickup_for_a_later_run(self):
        from ravora.providers import ProviderError
        result = self.run_once(Mock(side_effect=ProviderError('LOCAL_MONTHLY_REPLY_LLM_LIMIT')))
        self.assertEqual((result['new'], result['stopped']), (0, 'LOCAL_MONTHLY_REPLY_LLM_LIMIT'))
        self.assertEqual(self.bank.known(SLOT), set())

    def test_no_pass_runs_inside_the_pre_roll(self):
        self.now = SLOT - 60
        self.assertEqual(self.run_once(Mock())['status'], 'too_late')

    def test_limits_stop_the_pass(self):
        self.assertEqual(self.run_once(Mock(), max_new=0)['stopped'], 'limit')


RELATED = 'https://news.yahoo.co.jp/articles/' + 'b' * 40
RANKED = 'https://news.yahoo.co.jp/articles/' + 'c' * 40
ANCHOR2 = '来年度は運行本数を倍に増やす案'
BODY2 = '交通局によると、' + ANCHOR2 + 'も検討されています。利用が少ない場合は見直すとしています。市は年明けに利用者の調査結果を公表する予定です。'
OTHER = 'https://news.yahoo.co.jp/pickup/6500009'


def deep_article(revision='d1', pickup=PICKUP, title='試験運行'):
    sections = ((title, BODY, REPORT, '放送局'), ('続報', BODY2, RELATED, '新聞社'))
    return Article(Edition('ja',title,title,title,'2026-12-09','放送局',REPORT if pickup == PICKUP else RANKED,'','',(),
                           references=(pickup,)),
                   (title,), '', (pickup,), SLOT+7200, origin='publisher_event', discovery='yahoo_jp_news',
                   discovery_region='JP', source_sections=sections, source_revision=revision)


def chapter_writer(skip=(), same=-1):
    """Answers each chapter with two new sentences; the chapters named in ``skip`` have nothing new."""
    calls = []
    def ask(purpose, prompt, data, schema, tokens, temperature):
        calls.append(purpose)
        if purpose == 'ja_deep_sequence':
            return dict(omit=[])
        if purpose == 'ja_deep_plan':
            keys = [key for doc in data['sources'] for key in doc['excerpts']]
            plan = {name: [] for name in schema['properties']}
            for role, key in zip(('what','ray','background','impact','views'), keys):
                plan[role].append(key)
            return plan
        if purpose == 'ja_deep_write':
            name = data['chapter']
            if name in skip:
                return dict(recap='', lines=[])
            kind = 'view' if name == 'ray' else 'report'
            if 'recapは空文字' in prompt:
                # 新しい特集は各章に割り当てられた原文だけを引用できる。
                anchors = [(doc['id'], key) for doc in data['sources'] for key in doc['excerpts']]
                fact, view = {
                    'what': ('交通局が週末の試験運行を始めたよ。', '私は土曜日の移動で使ってみたいな。'),
                    'background': ('利用状況に応じて内容を見直すそうだよ。', '時刻表だけでは予想が難しいね。'),
                    'impact': ('調査結果を年明けに公表するんだ。', '混む時間帯が分かると助かるな。'),
                    'views': ('来年度の増便案も出ているよ。', '朝と夕方なら私は帰り道を選ぶかな。'),
                    'ray': ('三路線の乗り継ぎが気になるんだ。', '乗り換えが短いと家に早く帰れるからね。'),
                }[name]
                return dict(recap='', lines=[
                    dict(source=anchors[0][0],anchor=anchors[0][1],kind=kind,speech=fact),
                    dict(source=anchors[-1][0],anchor=anchors[-1][1],
                         kind=kind if 'broadcast_jst' in data else 'view',speech=view)])
            # 旧形式でも再紹介なしで主題が分かり、各章に異なる情報がある。
            first, second = {
                'what': ('市の交通局が週末の試験運行を始めたよ。', '来年度に本数を倍にする案もあるんだ。'),
                'background': ('対象は市内の三路線だよ。', '利用が少なければ見直すんだって。'),
                'impact': ('利用者の声を集めるそうだよ。', '市が調査結果を公表するんだ。'),
                'views': ('本格運行するかどうかはこれから決めるよ。', '発表の時期は年明けだよ。'),
                'ray': ('週末の買い物に使える路線が気になるな。', '昼と夕方で乗客の数を比べたいからね。'),
            }[name]
            return dict(recap=f'いま話しているのは試験運行の件で、ここからは{name}の話です。',
                        lines=[dict(source='0',anchor=ANCHOR,kind=kind,speech=first),
                               dict(source='1',anchor=ANCHOR2,kind=kind,speech=second)])
        if purpose == 'ja_deep_review':
            ray = '見立て' in data['question']
            return dict(accepted=[0, 1], recap_ok=True, reason_index=1 if ray else -1)
        if purpose == 'ja_deep_same':
            return dict(same=same) if same is not None else {}
        if purpose == 'ja_news_write':
            return DRAFT
        return REVIEW
    ask.calls = calls
    return ask


class DeepDiveTests(TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.bank = Bank(Path(self.tmp.name)/'ja-news-bank.sqlite3')

    def tearDown(self):
        self.tmp.cleanup()

    def deep(self, **kw):
        from dataclasses import replace
        return replace(deep_article(**kw), planned_minutes=10)

    def test_deep_draft_can_leave_slots_blank_and_must_match_the_source(self):
        from ravora.japanese_news_desk import _paragraphs
        def ask(purpose, prompt, data, schema, tokens, temperature):
            if purpose == 'ja_deep_review':
                self.assertEqual(len(data['lines']), 2)
                self.assertEqual(data['lines'][0]['anchor'], BODY.split('。')[0]+'。')
                return dict(accepted=[0, 1], recap_ok=False, reason_index=-1)
            self.assertIn('12〜16文', prompt)
            self.assertNotIn('8〜12文', prompt)
            slots = schema['properties']['lines']
            self.assertEqual((slots['minItems'], slots['maxItems']), (12,16))
            row, blank = slots['items']['anyOf']
            self.assertEqual(blank, {'type':'null'})
            if data['chapter'] == 'ray':
                self.assertEqual(row['properties']['kind']['enum'], ['view'])
            if data['chapter'] != 'what':
                return dict(lines=[None]*12)
            self.assertIn('0-0', data['sources'][0]['excerpts'])
            line = dict(source='0', anchor='0-0', kind='report', speech='試験運行が始まったよ。')
            return dict(lines=[line, dict(line, anchor='1-0', speech='別の媒体の話だよ。'),
                               dict(line, anchor='0-1', speech='対象は市内の三路線だよ。')]+[None]*9)
        chapters = list(_paragraphs(self.deep(), ask, self.bank))
        self.assertEqual([len(chapter) for chapter in chapters], [2])
        self.assertEqual(list(_paragraphs(self.deep(), Mock(side_effect=AssertionError), self.bank)), chapters)

    def test_editor_checks_at_most_twenty_candidates_and_may_accept_fewer(self):
        from ravora.japanese_news_desk import _paragraphs
        def ask(purpose, prompt, data, *args):
            if purpose == 'ja_deep_review':
                self.assertEqual(len(data['lines']), 20)
                return dict(accepted=[0,19], recap_ok=False, reason_index=-1)
            return dict(lines=[dict(source='0', anchor='0-0', kind='report', speech=f'週末の試験運行の候補{i}だよ。')
                               for i in range(21)] if data['chapter'] == 'what' else [])
        chapters = list(_paragraphs(self.deep(), ask, self.bank))
        self.assertEqual([line.check for line in chapters[0]], ['ja-news/report/what-0','ja-news/report/what-19'])

    def test_old_deep_script_replays_from_literal_sources_without_network(self):
        from ravora.japanese_news_desk import deep_prompt, deep_sources, deep_schema
        from ravora.japanese_news_edit import newsroom_ask
        story = self.deep()
        sources = deep_sources(story)
        prompt = deep_prompt(story, 'what', legacy=True)
        self.assertIn('8〜12文', prompt)
        params = dict(topic='試験運行', chapter='what', earlier=[])
        saved = dict(lines=[dict(anchor=ANCHOR, source='0', kind='report', speech='試験運行の話だよ。')])
        self.bank.ask(story, lambda *_: saved)('ja_deep_write', prompt, dict(params, sources=sources),
                                                deep_schema(sources), 2400, .6)
        offline = newsroom_ask(story, Mock(side_effect=AssertionError), self.bank)
        replay = offline('ja_deep_write', deep_prompt(story, 'what'), dict(params, sources=[]),
                         deep_schema(sources, {'0-0': ('0', BODY)}), 2400, .6)
        self.assertEqual(replay, saved)

    def test_pickup_reads_the_related_report_and_category_but_not_rankings(self):
        from ravora.japanese_news_desk import read_pickup
        ld = lambda title, publisher: json.dumps({'@type':'NewsArticle','headline':title,'datePublished':'2026-12-09T14:30:00+09:00',
                                                  'author':{'name':publisher}}, ensure_ascii=False)
        report = lambda title, publisher, body: (f'<script type="application/ld+json">{ld(title, publisher)}</script>'
                                                 f'<div class="article_body"><p>{body}</p></div>')
        pickup = (f'<script>{{"topicsDetail":{{"id":1,"hasVideo":false,"categoryId":"local","title":"x"}}}}</script>'
                  f'<a href="{REPORT}">記事全文を読む</a>'
                  f'<a data-cl-params="_cl_vmodule:rel_link;_cl_link:title;" href="{RELATED}">続報</a>'
                  f'<a data-cl-params="_cl_vmodule:accr;_cl_link:title;" href="{RANKED}">1別の話</a>')
        table = {PICKUP: pickup, REPORT: report('試験運行','放送局',BODY), RELATED: report('続報','新聞社',BODY2),
                 RANKED: report('別の話','別社','無関係な本文です。'*10)}
        meta = {}
        a = prep.read_pickup(PICKUP, lambda u: table[u].encode(), SLOT-3600, SLOT+7200, meta)
        self.assertEqual([s[2] for s in a.source_sections], [REPORT, RELATED])
        self.assertEqual(meta, {'category': 'local'})

    def test_chapters_do_not_restart_the_story_and_replay_offline(self):
        ask = chapter_writer()
        chapters = list(paragraphs(self.deep(), ask, self.bank))
        self.assertEqual(len(chapters), 5)
        self.assertNotIn('recap', chapters[0][0].check)
        self.assertFalse(any(l.check.endswith('-recap') or 'いま話しているのは' in l.text
                             for c in chapters for l in c))
        self.assertEqual(ask.calls.count('ja_deep_write'), 5)
        offline = list(paragraphs(self.deep(), Mock(side_effect=AssertionError('model called on air')), self.bank))
        self.assertEqual(offline, chapters)

    def test_a_chapter_without_new_material_drops_only_that_chapter(self):
        chapters = list(paragraphs(self.deep(), chapter_writer(skip={'impact'}), self.bank))
        names = [c[-1].check.split('/')[2].split('-')[0] for c in chapters]
        self.assertEqual(names, ['what', 'background', 'views', 'ray'])

    def test_prep_promotes_one_deep_dive_per_category_and_the_desk_schedules_them(self):
        from dataclasses import replace
        self.bank.record(SLOT, PICKUP, 3, 'ready', deep_article(), category='local')
        self.bank.record(SLOT, OTHER, 2, 'ready', deep_article('d2', OTHER, '別の題'), category='local')
        one_source = Article(**{**article('s1').__dict__, 'edition': deep_article(title='新製品の発売').edition})
        self.bank.record(SLOT, 'https://news.yahoo.co.jp/pickup/6500003', 1, 'ready', one_source, category='economy')
        ask = chapter_writer()
        result = prep.deepen(self.bank, SLOT, lambda a: ask, clock=lambda: SLOT-3600, log=lambda *_: None)
        self.assertEqual((result['written'], result['have']), (2, 2))  # the one-source story stays short
        self.assertEqual([p for p, _ in self.bank.deep(SLOT, SLOT)], [PICKUP, OTHER])  # new category first, then fill
        desk = Desk(self.bank, SLOT, SLOT)
        self.assertEqual(len(desk.rows), 1)
        short = next(iter(desk.rows.values()))
        first, second = desk.deep
        self.assertEqual(desk.items(SLOT+60, SLOT), (short,))              # before 19:10 only short news
        self.assertEqual(desk.items(SLOT+600, SLOT), (first, short))       # 19:10 the first deep dive leads
        self.assertEqual(desk.items(SLOT+700, SLOT, {short.topic_key}), (first,))
        done = {short.topic_key, first.topic_key}
        self.assertEqual(desk.items(SLOT+700, SLOT, done), (second,))      # nothing else left: start early
        self.assertEqual(desk.items(SLOT+700, SLOT, done | {second.topic_key}), ())
        offline = list(paragraphs(first, Mock(side_effect=AssertionError('model called on air')), self.bank))
        self.assertEqual(len(offline), 5)

    def test_a_story_with_too_few_chapters_stays_short_news_and_is_not_retried(self):
        self.bank.record(SLOT, PICKUP, 3, 'ready', deep_article(), category='local')
        ask = chapter_writer(skip={'background', 'impact', 'views'})
        result = prep.deepen(self.bank, SLOT, lambda a: ask, clock=lambda: SLOT-3600, log=lambda *_: None)
        self.assertEqual((result['written'], result['declined']), (0, 1))
        self.assertEqual([p for p, _ in self.bank.ready(SLOT, SLOT)], [PICKUP])
        again = prep.deepen(self.bank, SLOT, lambda a: Mock(side_effect=AssertionError), clock=lambda: SLOT-3600, log=lambda *_: None)
        self.assertEqual(again['declined'], 0)

    @skipUnless(find_spec('numpy'), 'Install the youtube-live extras for audio and video tests.')
    def test_measured_deep_dive_keeps_every_chapter_within_ten_minutes(self):
        import io, wave
        from ravora.article_reading import measure_feature
        from ravora.conversation_series import estimated_seconds
        def voice(scale):
            def render(text):
                buffer = io.BytesIO()
                with wave.open(buffer, 'wb') as wav:
                    wav.setnchannels(1); wav.setsampwidth(2); wav.setframerate(8000)
                    wav.writeframes(b'\x00\x10' * int(8000 * scale * estimated_seconds([text], 'ja')))
                return (text, None, buffer.getvalue())
            return render
        deep = self.deep()
        chapters = list(paragraphs(deep, chapter_writer(), self.bank))
        for scale in (1, 1.4):  # the estimate, and a voice 40% slower than it
            reading, _ = measure_feature(deep, iter(chapters), voice(scale), 4)
            self.assertEqual(len(reading.lines), sum(map(len, chapters)))
            self.assertTrue(any('/ray-' in line.check for line in reading.lines))

    def test_middle_chapters_give_way_so_rays_view_fits(self):
        from unittest.mock import patch
        import ravora.japanese_news_desk as desk
        # 見出しを含めず、実際にこの原稿で中間の章が一つ収まらなくなる長さを使う。
        full = list(desk._paragraphs(self.deep(), chapter_writer(), self.bank))
        from ravora.conversation_series import estimated_seconds
        required = sum(estimated_seconds([l.text for l in c], 'ja') for c in full[:-1])
        with patch.object(desk, 'DEEP_SPOKEN', required + 9), patch.object(desk, 'RAY_RESERVE', 10):
            chapters = list(paragraphs(self.deep(), chapter_writer(), self.bank))
        names = [c[-1].check.split('/')[2].split('-')[0] for c in chapters]
        self.assertEqual(names[-1], 'ray')
        self.assertLess(len(names), 5)


class PrimarySourceTests(TestCase):
    PAGE = ('<html><head><meta property="og:title" content="来年度の運行計画について">'
            '<meta property="article:published_time" content="2026-12-08T10:00:00+09:00"></head>'
            '<body><nav><p>トップページへ戻る案内の文章がここにあります。</p></nav><main>'
            '<p>市交通局は、週末の試験運行の結果を踏まえて来年度の運行計画をまとめました。</p>'
            '<p>計画では、三路線の運行本数を平日も含めて段階的に増やし、利用状況を毎月公表します。</p>'
            '<p>運賃は現行のまま据え置き、高齢者向けの割引制度は来年四月から対象年齢を引き下げます。</p>'
            '<p>計画の詳細は市議会での審議を経て決定し、決定後に改めて市民向けの説明会を開く予定です。</p>'
            '<p>試験運行の期間中に寄せられた意見は約千二百件で、その多くが夕方の便を増やしてほしいという内容でした。</p>'
            '</main></body></html>')

    def link(self, href, label='運行計画のお知らせ出典：市交通局'):
        from bs4 import BeautifulSoup
        return BeautifulSoup(f'<a data-cl-params="_cl_vmodule:rel_link;" href="{href}">{label}</a>', 'html.parser').a

    def read(self, href, page=None, **kw):
        from ravora.japanese_news_desk import primary
        return primary(self.link(href, **kw), lambda url: (page or self.PAGE).encode(), SLOT - 3600)

    def test_issuer_page_named_by_the_pickup_label_becomes_a_source(self):
        title, body, url, publisher = self.read('https://www.city.example.lg.jp/kotsu/plan.html')
        self.assertEqual((title, publisher), ('来年度の運行計画について', '市交通局'))
        self.assertIn('運賃は現行のまま', body)
        self.assertNotIn('トップページ', body)  # navigation is not material

    def test_posts_searches_pdfs_and_yahoo_pages_are_not_read(self):
        for href in ('https://x.com/city/status/1', 'https://news.yahoo.co.jp/comment-timeline?p=x',
                     'https://search.yahoo.co.jp/chat/s/n?q=x', 'https://www.maff.go.jp/j/release.pdf',
                     'http://www.city.example.lg.jp/plan.html'):
            from ravora.japanese_news_desk import primary
            self.assertIsNone(primary(self.link(href), Mock(side_effect=AssertionError(href)), SLOT), href)

    def test_old_sensitive_or_thin_pages_are_skipped(self):
        old = self.PAGE.replace('2026-12-08', '2026-09-01')
        sensitive = self.PAGE.replace('来年度の運行計画について', '事故の調査結果について')
        thin = self.PAGE.split('<main>')[0] + '<main><p>短いお知らせです。詳細は後日お知らせします。</p></main></body></html>'
        for page in (old, sensitive, thin):
            self.assertIsNone(self.read('https://www.city.example.lg.jp/plan.html', page))

    def test_pickup_appends_up_to_two_issuer_pages_after_the_reports(self):
        ld = json.dumps({'@type':'NewsArticle','headline':'試験運行','datePublished':'2026-12-09T14:30:00+09:00',
                         'author':{'name':'放送局'}}, ensure_ascii=False)
        pickup = (f'<a href="{REPORT}">記事全文を読む</a>'
                  + ''.join(f'<a data-cl-params="_cl_vmodule:rel_link;" href="https://www.city.example.lg.jp/{i}.html">'
                            f'お知らせ{i}出典：市交通局</a>' for i in range(3)))
        table = {PICKUP: pickup, REPORT: f'<script type="application/ld+json">{ld}</script><div class="article_body"><p>{BODY}</p></div>'}
        a = prep.read_pickup(PICKUP, lambda u: table[u].encode(), SLOT-3600, SLOT+7200, {}, lambda url: self.PAGE.encode())
        self.assertEqual([s[2] for s in a.source_sections],
                         [REPORT, 'https://www.city.example.lg.jp/0.html', 'https://www.city.example.lg.jp/1.html'])
        self.assertEqual(len(prep.read_pickup(PICKUP, lambda u: table[u].encode(), SLOT-3600, SLOT+7200).source_sections), 1)


class DeepSelectionTests(TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.bank = Bank(Path(self.tmp.name)/'ja-news-bank.sqlite3')

    def tearDown(self):
        self.tmp.cleanup()

    def deepen(self, ask):
        return prep.deepen(self.bank, SLOT, lambda a: ask, clock=lambda: SLOT-3600, log=lambda *_: None)

    def test_allegations_and_deaths_are_never_deep_dives(self):
        from ravora.japanese_news_desk import deep_suitable
        accused = Article(**{**deep_article().__dict__, 'source_sections': (
            ('芸人が引退', '今年八月に条例違反の疑いで書類送検されていた芸人が引退を発表しました。'*3, REPORT, '放送局'),
            ('続報', BODY2, RELATED, '新聞社'))})
        self.assertFalse(deep_suitable(accused))
        self.assertTrue(deep_suitable(deep_article()))
        self.bank.record(SLOT, PICKUP, 3, 'ready', accused, category='entertainment')
        ask = chapter_writer()
        self.assertEqual(self.deepen(ask)['written'], 0)
        self.assertEqual(ask.calls, [])  # not even asked

    def test_a_second_story_about_the_same_event_is_declined(self):
        self.bank.record(SLOT, PICKUP, 3, 'ready', deep_article(), category='economy')
        self.bank.record(SLOT, OTHER, 2, 'ready', deep_article('d2', OTHER, '別の題'), category='local')
        first = chapter_writer()
        self.deepen(Mock(side_effect=lambda *a: first(*a) if a[0] != 'ja_deep_same' or len(a[2]['list']) == 0 else dict(same=0)))
        self.assertEqual([p for p, _ in self.bank.deep(SLOT, SLOT)], [PICKUP])
        self.assertEqual([p for p, _ in self.bank.ready(SLOT, SLOT)], [OTHER])  # still aired as short news

    def test_an_unclear_same_event_answer_counts_as_the_same(self):
        self.bank.record(SLOT, PICKUP, 3, 'ready', deep_article(), category='economy')
        self.bank.record(SLOT, OTHER, 2, 'ready', deep_article('d2', OTHER, '別の題'), category='local')
        self.assertEqual(self.deepen(chapter_writer(same=None))['written'], 1)


def report_page(title, publisher, body, published='2026-12-09T15:00:00+09:00'):
    ld = json.dumps({'@type':'NewsArticle','headline':title,'datePublished':published,'author':{'name':publisher}}, ensure_ascii=False)
    return f'<script type="application/ld+json">{ld}</script><div class="article_body"><p>{body}</p></div>'


class WidenTests(TestCase):
    A = 'https://news.yahoo.co.jp/articles/' + '1' * 40
    B = 'https://news.yahoo.co.jp/articles/' + '2' * 40
    C = 'https://news.yahoo.co.jp/articles/' + '3' * 40
    D = 'https://news.yahoo.co.jp/articles/' + '4' * 40

    def get(self, url):
        if url.startswith('https://news.yahoo.co.jp/search?'):
            self.queries.append(url)
            item = lambda u, mod='srpa': f'<a data-cl-params="_cl_vmodule:{mod};_cl_link:title;" href="{u}">x</a>'
            return (item(self.A) + item(self.B) + item(self.C) + item(REPORT) + item(self.D, 'accr')).encode()
        long = '交通局は夕方の便を増やす方針で、利用者アンケートの結果も公表しました。' * 3
        return {self.A: report_page('試験運行の続報', '地方紙', BODY2), self.B: report_page('試験運行', '放送局', long),
                self.C: report_page('試験運行の反響', '通信社', long),
                self.D: report_page('別の話', '週刊誌', long)}[url].encode()

    def setUp(self):
        self.queries = []

    def ask(self, same, query='試験運行 交通局'):
        def ask(purpose, prompt, data, *rest):
            if purpose == 'ja_deep_terms':
                return dict(query=query)
            self.offered = [c['publisher'] for c in data['candidates']]
            return dict(same=same)
        return ask

    def test_same_event_reports_from_new_publishers_are_added(self):
        from ravora.japanese_news_desk import widen
        a = article()
        wider = widen(a, self.get, SLOT - 3600, self.ask([1, 0]))
        self.assertEqual(self.offered, ['地方紙', '通信社'])  # own publisher, known url and rankings are not offered
        self.assertEqual([s[3] for s in wider.source_sections], ['放送局', '通信社', '地方紙'])
        self.assertNotEqual(wider.source_revision, a.source_revision)

    def test_nothing_is_added_when_the_check_rejects_or_the_query_is_unusable(self):
        from ravora.japanese_news_desk import widen
        a = article()
        self.assertIs(widen(a, self.get, SLOT - 3600, self.ask([])), a)
        self.assertIs(widen(a, self.get, SLOT - 3600, self.ask([7])), a)
        self.assertIs(widen(a, self.get, SLOT - 3600, self.ask([0], query='')), a)
        self.assertEqual(len(self.queries), 2)

    def test_a_single_report_story_becomes_a_deep_dive_once_widened(self):
        bank = Bank(Path(self.enterContext(TemporaryDirectory()))/'bank.sqlite3')
        bank.record(SLOT, PICKUP, 3, 'ready', article(), category='local')
        writer = chapter_writer()
        def ask(purpose, prompt, data, *rest):
            if purpose == 'ja_deep_terms':
                return dict(query='試験運行 交通局')
            if purpose == 'ja_deep_match':
                return dict(same=[0])
            return writer(purpose, prompt, data, *rest)
        result = prep.deepen(bank, SLOT, lambda a: ask, clock=lambda: SLOT-3600, log=lambda *_: None, get=self.get)
        self.assertEqual(result['written'], 1)
        (_, deep), = bank.deep(SLOT, SLOT)
        self.assertEqual(len(deep.source_sections), 2)
        self.assertEqual(list(paragraphs(deep, Mock(side_effect=AssertionError), bank))[0][0].source, REPORT)

    def test_a_narrow_query_is_retried_with_its_first_two_terms(self):
        from urllib.parse import parse_qs, urlsplit
        from ravora.japanese_news_desk import widen
        widen(article(), self.get, SLOT - 3600, self.ask([0], query='試験運行 交通局 郵便'))
        self.assertEqual([parse_qs(urlsplit(u).query)['p'][0] for u in self.queries], ['試験運行 交通局 郵便', '試験運行 交通局'])


class ScheduleTests(TestCase):
    def test_eight_deep_dives_leave_time_for_the_last_story(self):
        from ravora.japanese_news_desk import DEEP_AT
        from ravora.twitch_schedule import DURATION
        desk = Desk()
        desk.deep = [deep_article(f'd{i}', f'https://news.yahoo.co.jp/pickup/65100{i}', f'題{i}') for i in range(8)]
        short = article()
        desk.rows = {short.edition.url: short}
        due = [next(m for m in range(0, 121) if len(desk.items(SLOT + m*60, SLOT)) > i + 1) for i in range(8)]
        self.assertEqual(due, [10, 24, 38, 52, 66, 80, 94, 108])
        self.assertEqual(len(DEEP_AT), 8)
        self.assertLess(DEEP_AT[-1]*60 + 600, DURATION)  # the last one can finish before the slot ends


class TwinPickupTests(TestCase):
    def test_two_pickups_of_one_report_are_tried_once(self):
        bank = Bank(Path(self.enterContext(TemporaryDirectory()))/'bank.sqlite3')
        bank.record(SLOT, PICKUP, 3, 'ready', deep_article(), category='local')
        bank.record(SLOT, OTHER, 2, 'ready', deep_article(), category='local')
        ask = chapter_writer(skip={'background', 'impact', 'views'})
        result = prep.deepen(bank, SLOT, lambda a: ask, clock=lambda: SLOT-3600, log=lambda *_: None)
        self.assertEqual(result['declined'], 1)
        self.assertEqual(bank.candidates(SLOT), [])


class ListingTests(TestCase):
    def listing(self, pages):
        fetched = []
        def get(url):
            fetched.append(url)
            return ''.join(f'<a href="https://news.yahoo.co.jp/pickup/{n}"><time>{stamp}</time>見出し{n}</a>'
                           for n, stamp in pages.get(url, ())).encode()
        return get, fetched

    def test_reads_further_pages_until_one_has_nothing_from_today(self):
        base = 'https://news.yahoo.co.jp/topics/top-picks'
        get, fetched = self.listing({
            base: [(1, '12/9(水) 15:40'), (2, '12/9(水) 18:30')],
            base + '?page=2': [(3, '12/9(水) 08:10'), (4, '12/8(火) 23:50')],
            base + '?page=3': [(5, '12/8(火) 20:00')],
            base + '?page=4': [(6, '12/9(水) 07:00')]})
        from ravora.japanese_news_desk import todays_pickups
        rows = todays_pickups(get, SLOT - 3*3600)  # 16:00 JST
        self.assertEqual([u.rsplit('/', 1)[1] for u, _ in rows], ['1', '3'])
        self.assertEqual(fetched, [base, base + '?page=2', base + '?page=3'])

    def test_stops_at_the_page_cap(self):
        base = 'https://news.yahoo.co.jp/topics/top-picks'
        listed = {base: [(1, '12/9(水) 10:00')]}
        listed.update({f'{base}?page={n}': [(n, '12/9(水) 09:00')] for n in range(2, 7)})
        get, fetched = self.listing(listed)
        from ravora.japanese_news_desk import todays_pickups
        self.assertEqual(len(todays_pickups(get, SLOT - 3600)), 4)
        self.assertEqual(len(fetched), 4)


class PrepBudgetTests(TestCase):
    def test_slot_reservations_stop_at_the_cap_and_slots_are_separate(self):
        from ravora.conversation import JA_NEWS_PREP_MICROUSD, MemoryStore, reply_reservation
        from ravora.providers import ProviderError
        self.assertEqual(JA_NEWS_PREP_MICROUSD, 400_000)
        size = reply_reservation(50, 40_000)
        with TemporaryDirectory() as folder:
            store = MemoryStore(Path(folder)/'budget.sqlite3')
            store.start('t', 'series-preparation:ja', 'test')
            def reserve(slot):
                call = store.prepare_call('t', 'gemini', 'generate', dict(purpose='ja_deep_write', ja_news_prep_slot=slot),
                                          model='gemini-3.5-flash-lite', mode='cloud')
                try:
                    store.dispatch_budgeted_reply(call, 50, 40_000, 1, 10)
                except ProviderError as error:
                    store.call_state(call, 'cancelled_before_send')
                    return str(error)
                return 'sent'
            fits = JA_NEWS_PREP_MICROUSD // size
            self.assertEqual([reserve(SLOT) for _ in range(fits)], ['sent']*fits)
            self.assertEqual(reserve(SLOT), 'JA_NEWS_PREP_SLOT_LIMIT')
            self.assertEqual(reserve(SLOT + 86400), 'sent')

    def test_cap_stops_the_pass_and_keeps_the_pickup_for_later(self):
        from ravora.providers import ProviderError
        with TemporaryDirectory() as folder:
            bank = Bank(Path(folder)/'ja-news-bank.sqlite3')
            ask = Mock(side_effect=ProviderError('JA_NEWS_PREP_SLOT_LIMIT'))
            counts = prep.prepare(bank, SLOT, pages(), lambda a: ask, clock=lambda: SLOT - 3*3600, log=lambda m: None)
            self.assertEqual(counts['stopped'], 'JA_NEWS_PREP_SLOT_LIMIT')
            self.assertNotIn('deep', counts)
            self.assertEqual(bank.known(SLOT), set())

    def test_short_stories_stop_early_so_deep_dives_keep_the_rest(self):
        from ravora.conversation import JA_NEWS_PREP_SHORT_MICROUSD, MemoryStore, reply_reservation
        from ravora.providers import ProviderError
        size = reply_reservation(50, 20_000)
        with TemporaryDirectory() as folder:
            store = MemoryStore(Path(folder)/'budget.sqlite3')
            store.start('t', 'series-preparation:ja', 'test')
            def reserve(purpose):
                call = store.prepare_call('t', 'gemini', 'generate', dict(purpose=purpose, ja_news_prep_slot=SLOT),
                                          model='gemini-3.5-flash-lite', mode='cloud')
                try:
                    store.dispatch_budgeted_reply(call, 50, 20_000, 1, 10)
                except ProviderError as error:
                    store.call_state(call, 'cancelled_before_send')
                    return str(error)
                return 'sent'
            fits = JA_NEWS_PREP_SHORT_MICROUSD // size
            self.assertEqual([reserve('ja_news_write') for _ in range(fits)], ['sent']*fits)
            self.assertEqual(reserve('ja_news_review'), 'JA_NEWS_PREP_SHORT_LIMIT')
            self.assertEqual(reserve('ja_deep_write'), 'sent')

    def test_short_budget_still_lets_the_deep_pass_run(self):
        from ravora.providers import ProviderError
        with TemporaryDirectory() as folder:
            bank = Bank(Path(folder)/'ja-news-bank.sqlite3')
            ask = Mock(side_effect=ProviderError('JA_NEWS_PREP_SHORT_LIMIT'))
            counts = prep.prepare(bank, SLOT, pages(), lambda a: ask, clock=lambda: SLOT - 3*3600, log=lambda m: None)
            self.assertEqual(counts['stopped'], 'short_budget')
            self.assertIn('deep', counts)
            self.assertEqual(bank.known(SLOT), set())

    def test_unreadable_pickups_do_not_use_the_run_allowance(self):
        first = 'https://news.yahoo.co.jp/pickup/6500002'
        get = pages()
        def two(url):
            if url == 'https://news.yahoo.co.jp/topics/top-picks':
                return (f'<a href="{first}"><time>12/9(水) 15:30</time>先の見出し</a>').encode() + get(url)
            if url == first:
                return b'<p>no report link</p>'
            return get(url)
        with TemporaryDirectory() as folder:
            bank = Bank(Path(folder)/'ja-news-bank.sqlite3')
            ask = Mock(side_effect=[DRAFT, REVIEW, {}])
            counts = prep.prepare(bank, SLOT, two, lambda a: ask, clock=lambda: SLOT - 3*3600, max_new=1, log=lambda m: None)
            self.assertEqual((counts['unreadable'], counts['ready']), (1, 1))


def dated_report(headline, body, publisher='放送局', published='2026-12-09T14:30:00+09:00'):
    ld = json.dumps({'@type':'NewsArticle','headline':headline,'datePublished':published,'author':{'name':publisher}},
                    ensure_ascii=False)
    return f'<script type="application/ld+json">{ld}</script><div class="article_body"><p>{body}</p></div>'


class SafetyTests(TestCase):
    def test_grave_stories_are_held_before_any_model_call(self):
        from ravora.japanese_news_desk import grave
        for title in ('男子高校生が10月から行方不明', 'ロシアで拘束 記者が出廷', '中学生殺傷、遺族がコメント',
                      '人気ユーチューバー 活動休止へ', '巨額汚職で元当局者に死刑執行'):
            a = replace(article(), edition=replace(article().edition, title=title))
            self.assertTrue(grave(a), title)
            ask = Mock()
            with self.assertRaises(EditionHeld):
                list(paragraphs(a, ask))
            ask.assert_not_called()
        self.assertFalse(grave(article()))

    def test_second_publisher_of_one_event_is_not_kept(self):
        from ravora.japanese_news_desk import same_story
        self.assertTrue(same_story('北朝鮮が弾道ミサイルの可能性あるもの発射 防衛省（TBS NEWS DIG）',
                                   '北朝鮮 弾道ミサイル発射 変則軌道の可能性 日米韓で分析（FNNプライムオンライン）'))
        self.assertTrue(same_story('青学大・原晋監督が今季限りで退任 後任候補4人の名前挙げる（サンケイスポーツ）',
                                   '原晋監督 箱根駅伝で退任発表「100回大会で考えていた」（THE ANSWER）'))
        self.assertFalse(same_story('世界ＥＶ販売、11月は11％増 今年最高の月間台数（ロイター）',
                                    'ダイアナ元妃のドレス11億円 米で競売、過去最高額（共同通信）'))
        desk = Desk()
        first = article()
        twin = replace(first, edition=replace(first.edition, url=REPORT.replace('a', 'b'), title='試験運行が週末に（別社）'))
        desk.add(first)
        desk.add(replace(twin, edition=replace(twin.edition, title='試験運行')))
        self.assertEqual(len(desk.rows), 1)

    def test_prepare_skips_a_second_report_of_a_banked_event(self):
        with TemporaryDirectory() as folder:
            bank = Bank(Path(folder)/'ja-news-bank.sqlite3')
            bank.record(SLOT, 'https://news.yahoo.co.jp/pickup/1', 1, 'ready', replace(article(), edition=replace(
                article().edition, url='https://news.yahoo.co.jp/articles/' + 'c'*40, title='週末の試験運行')))
            ask = Mock(return_value={})
            counts = prep.prepare(bank, SLOT, pages(), lambda a: ask, clock=lambda: SLOT - 3*3600, log=lambda m: None)
            self.assertEqual(counts['held'], 1)
            self.assertNotIn('ja_news_write', [c.args[0] for c in ask.call_args_list])


class TrendTests(TestCase):
    SEARCH = 'https://news.yahoo.co.jp/search?'

    def get(self, results):
        table = {}
        links = []
        for n, (headline, body, publisher) in enumerate(results):
            url = 'https://news.yahoo.co.jp/articles/' + f'{n:x}'*40
            table[url] = dated_report(headline, body, publisher)
            links.append(f'<a href="{url}" data-cl-params="_cl_vmodule:srpa;">{headline}</a>')
        def get(url):
            if url.startswith(self.SEARCH):
                return ''.join(links).encode()
            return table[url].encode()
        return get

    def observed(self):
        return datetime(2026, 12, 9, 15, 40, tzinfo=JST)

    def test_only_reports_that_name_every_word_of_the_trend_are_used(self):
        from ravora.japanese_news_desk import trend_article
        action = 'N-BOXなど1万台のリコールを国土交通省に届け出た。'
        get = self.get([('トヨタの新車発表', BODY, '甲社'),
                        ('ホンダ、N-BOXなど1万台リコール', 'ホンダは9日、' + action + BODY, '乙社'),
                        ('ホンダ リコール 続報', '9日、ホンダが' + action + BODY, '丙社')])
        a = trend_article('ホンダ リコール', 'google', self.observed(), None, get, SLOT - 3600, SLOT + 7200)
        self.assertEqual([s[3] for s in a.source_sections], ['乙社', '丙社'])
        self.assertEqual(a.trend_observation[0], 'google')
        self.assertIsNone(trend_article('日産', 'google', self.observed(), None, get, SLOT - 3600, SLOT + 7200))

    def test_same_entity_does_not_join_different_actions_or_dates(self):
        from ravora.japanese_news_desk import trend_article
        action = '新しいゲーム機と対応ソフトの発売日を公表した。'
        get = self.get([('任天堂、新作発表', '任天堂は9日、' + action + BODY, '甲社'),
                        ('任天堂、決算発表', '任天堂は9日、通期の決算と来期の業績見通しを発表した。' + BODY, '乙社'),
                        ('任天堂、前回の新作発表', '任天堂は8日、' + action + BODY, '丙社'),
                        ('任天堂の新作、発売日が判明', '9日、任天堂が' + action + BODY, '丁社')])
        story = trend_article('任天堂', 'x_api', self.observed(), 1, get, SLOT - 3600, SLOT + 7200)
        self.assertEqual([section[3] for section in story.source_sections], ['甲社', '丁社'])
        legacy = replace(story, source_dates=())
        ask = Mock()
        with self.assertRaises(EditionHeld):
            list(paragraphs(legacy, ask))
        ask.assert_not_called()

    def test_searches_the_shorter_name_but_preserves_the_observed_term(self):
        from urllib.parse import urlsplit, parse_qs
        from ravora.japanese_news_desk import trend_article
        search = self.get([('エルニーニョが発生', 'エルニーニョの発生を発表した。' + BODY, '放送局')])
        queries = []
        def get(url):
            if url.startswith(self.SEARCH):
                term = parse_qs(urlsplit(url).query)['p'][0]
                queries.append(term)
                if term != 'エルニーニョ':
                    return b''
            return search(url)
        story = trend_article('エルニーニョ現象', 'x_api', self.observed(), 1, get, SLOT - 3600, SLOT + 7200)
        self.assertEqual(queries, ['エルニーニョ現象', 'エルニーニョ'])
        self.assertEqual(story.trend, 'エルニーニョ現象')
        self.assertEqual(len(story.source_sections), 1)

    def test_misses_respect_search_limit_and_retry_with_changed_input(self):
        from datetime import timedelta
        now = SLOT - 3600
        observed = self.observed()
        rows = [('試験運行', 'google', observed, None), ('新番組', 'google', observed, None)]
        with TemporaryDirectory() as folder:
            path = Path(folder)/'bank.sqlite3'
            bank = Bank(path)
            def run(trends, **kwargs):
                return prep.trend_pass(Bank(path), SLOT, Mock(return_value=b''), Mock(), trends, [],
                                       clock=lambda: now, limit=5, search_limit=1, log=Mock(), **kwargs)
            bank.record(SLOT, 'trend:試験運行', int(observed.timestamp()), 'unreadable', reason='no_report')
            first = run(rows)
            self.assertEqual((first['searched'], first['new'], first['stopped']), (1, 0, 'search_limit'))
            # The never-tried term went first; the stored miss is retried on the next run.
            self.assertEqual(Bank(path).trend_misses(SLOT).keys(), {'trend:試験運行', 'trend:新番組'})
            self.assertEqual(Bank(path).trend_misses(SLOT)['trend:試験運行'], None)
            self.assertEqual(run(rows)['searched'], 1)
            self.assertEqual(run(rows[:1])['searched'], 0)
            newer = [('試験運行', 'x_api', observed + timedelta(minutes=10), 1)]
            self.assertEqual(run(newer)['searched'], 1)
            links = {'試験運行': ((PUBLISHER_URL, '例示新聞'),)}
            self.assertEqual(run(newer, links=links)['searched'], 1)
            self.assertEqual(run(newer, links=links)['searched'], 0)

    def test_desk_reloads_a_saved_miss_when_a_report_link_arrives(self):
        from ravora.japanese_news_desk import LISTING, trend_revision
        now = SLOT - 3600
        observed = self.observed()
        row = ('試験運行', 'google', observed, None)
        def snapshot(path, articles):
            path.write_text(json.dumps(dict(region='JP', observed_at=observed.isoformat(),
                                            trends=[dict(trend=row[0], articles=articles)])))
        with TemporaryDirectory() as folder:
            root = Path(folder)
            archive = root/'google-hours'
            archive.mkdir()
            manifest = archive/'2026-12-09T15.json'
            snapshot(manifest, [])
            bank = Bank(root/'bank.sqlite3')
            bank.record_trend_miss(SLOT, 'trend:試験運行', observed.timestamp(), trend_revision(row, (), ()))
            desk = Desk(bank, SLOT, now)
            desk.trend_dir = root
            get = Mock(return_value=b'')
            desk.refresh(get, now, SLOT + 7200, lambda: True)
            self.assertEqual([call.args[0] for call in get.call_args_list], [LISTING])
            snapshot(manifest, [dict(url=PUBLISHER_URL, publisher='例示新聞')])
            def updated_get(url):
                if url == PUBLISHER_URL:
                    return publisher_page('週末の試験運行 市が判断へ', BODY * 3, ld=True)
                return b''
            desk.refresh(updated_get, now + 600, SLOT + 7200, lambda: True)
            self.assertEqual(list(desk.rows), [PUBLISHER_URL])

    def test_new_link_gets_a_retry_when_fresh_terms_fill_the_preparation_limit(self):
        from unittest.mock import patch
        from ravora.japanese_news_desk import trend_revision
        now = SLOT - 3600
        observed = self.observed()
        previous = ('試験運行', 'google', observed, None)
        with TemporaryDirectory() as folder:
            bank = Bank(Path(folder)/'bank.sqlite3')
            bank.record_trend_miss(SLOT, 'trend:試験運行', observed.timestamp(), trend_revision(previous, (), ()))
            with patch.object(prep, 'trend_article', return_value=None) as lookup:
                for cycle in range(4):
                    fresh = [(f'速報{cycle}-{i}', 'google', observed, None) for i in range(12)]
                    result = prep.trend_pass(bank, SLOT, Mock(), Mock(), [*fresh, previous], [], clock=lambda: now,
                                             limit=5, log=Mock(), links={'試験運行': ((PUBLISHER_URL, '媒体'),)})
                    self.assertEqual(result['searched'], 12)
                terms = [call.args[0] for call in lookup.call_args_list]
                self.assertEqual(terms[0], '試験運行')
                self.assertEqual(terms.count('試験運行'), 1)

    def test_search_aliases_from_different_post_wording(self):
        from urllib.parse import parse_qs, urlsplit
        from ravora.japanese_news_desk import recent_aliases, trend_article
        observed = self.observed()
        name = '市営バス週末実験'
        posts = [dict(body=f'#試験運行 「{name}」の日程を見た'),
                 dict(body=f'「{name}」の説明を読んだ #試験運行'),
                 dict(body='#試験運行 「無関係なキャンペーン」も応募しよう')]
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root/'hours').mkdir()
            (root/'hours'/'2026-12-09T15.json').write_text(json.dumps(dict(region='JP', observed_at=observed.isoformat(),
                                                                  trends=[dict(trend='#試験運行', posts=posts)])))
            aliases = recent_aliases(root, SLOT - 3600)['試験運行']
            self.assertEqual(aliases, (name,))
        search = self.get([(name + 'を市が発表', '市は週末にバスの利用状況を調べる。' + BODY, '放送局')])
        def get(url):
            if url.startswith(self.SEARCH) and parse_qs(urlsplit(url).query)['p'][0] != name:
                return b''
            return search(url)
        story = trend_article('#試験運行', 'x_api', observed, 1, get, SLOT - 3600, SLOT + 7200, aliases=aliases)
        self.assertEqual(story.trend, '#試験運行')
        self.assertEqual(story.edition.publisher, '放送局')

    def test_trend_styles_keep_source_time_and_separate_report_from_view(self):
        from ravora.japanese_news_desk import trend_article
        get = self.get([('週末の試験運行 市が判断へ', BODY, '放送局')])
        a = trend_article('試験運行', 'google', self.observed(), None, get, SLOT - 3600, SLOT + 7200)
        phrases, positions, prompts = set(), set(), set()
        for i in range(32):
            article = replace(a,edition=replace(a.edition,url=f'https://news.yahoo.co.jp/articles/{i:040x}'))
            ask = Mock(side_effect=[DRAFT,REVIEW])
            chapters = list(paragraphs(article,ask))
            prompts.add(ask.call_args_list[0].args[1])
            self.assertEqual(ask.call_count,2)
            index, = [n for n,c in enumerate(chapters) if c[0].check=='ja-news/report/trend']
            positions.add(index)
            text = chapters.pop(index)[0].text
            for fact in ('12月9日15時40分ごろ','日本のGoogleトレンド','「試験運行」','急上昇'):
                self.assertIn(fact,text)
            phrases.add(text)
            self.assertEqual([l.check.split('/')[1] for c in chapters for l in c], ['report','view'])
        self.assertEqual(positions,{0,1})
        self.assertEqual(len(phrases),3)
        self.assertGreaterEqual(len(prompts),5)

    def test_trend_pass_banks_trends_once_and_desk_alternates_them_with_news(self):
        get = self.get([('週末の試験運行 市が判断へ', BODY, '放送局')])
        trends = [('試験運行', 'google', self.observed(), None)]
        with TemporaryDirectory() as folder:
            bank = Bank(Path(folder)/'ja-news-bank.sqlite3')
            ask = Mock(side_effect=[DRAFT, REVIEW])
            done = prep.trend_pass(bank, SLOT, get, lambda a: ask, trends, [], clock=lambda: SLOT - 3600, limit=5,
                                   log=lambda m: None)
            self.assertEqual(done['ready'], 1)
            again = prep.trend_pass(bank, SLOT, get, lambda a: Mock(), trends, [], clock=lambda: SLOT - 3600, limit=5,
                                    log=lambda m: None)
            self.assertEqual(again['ready'], 0)
            desk = Desk(bank, SLOT, SLOT)
            news = [replace(article(), edition=replace(article().edition, url=REPORT[:-1] + str(i), title=t),
                            trend=t) for i, t in enumerate(('空港の新ターミナル', '商店街の新店舗'))]
            for a in news:
                desk.add(a)
            order = [bool(a.trend_observation) for a in desk.items(SLOT, SLOT)]
            self.assertEqual(order, [False, True, False])

    def test_live_desk_reads_trends_only_when_given_the_archive_and_after_the_listing(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root/'google-hours').mkdir()
            (root/'google-hours'/'a.json').write_text(json.dumps(dict(region='JP', observed_at='2026-12-09T18:00:00+09:00',
                trends=[dict(trend='試験運行', published_at='2026-12-09T18:00:00+09:00')])))
            search = self.get([('週末の試験運行 市が判断へ', BODY, '放送局')])
            def get(url):
                if url.startswith('https://news.yahoo.co.jp/topics/top-picks'):
                    return b''
                return search(url)
            now = SLOT + 600
            desk = Desk()
            desk.refresh(get, now, SLOT + 7200, lambda: True)
            self.assertEqual(desk.rows, {})
            desk = Desk()
            desk.trend_dir = root
            desk.refresh(get, now, SLOT + 7200, lambda: True)
            (story,) = desk.rows.values()
            self.assertEqual(story.trend, '試験運行')
            desk.due = 0
            desk.refresh(get, now + 30, SLOT + 7200, lambda: True)
            self.assertEqual(len(desk.rows), 1)

    def test_recent_trends_reads_the_archive_newest_first_within_the_window(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root/'google-hours').mkdir()
            (root/'hours').mkdir()
            (root/'google-hours'/'a.json').write_text(json.dumps(dict(region='JP', observed_at='2026-12-09T15:00:00+09:00',
                trends=[dict(trend='古い話題', published_at='2026-12-09T02:00:00+09:00'),
                        dict(trend='試験運行', published_at='2026-12-09T14:50:00+09:00')])))
            (root/'hours'/'b.json').write_text(json.dumps(dict(region='JP', source='x_api',
                observed_at='2026-12-09T15:30:00+09:00', trends=[dict(trend='#試験運行', rank=3), dict(trend='新番組', rank=1)])))
            from ravora.japanese_news_desk import recent_trends
            rows = recent_trends(root, datetime(2026, 12, 9, 16, tzinfo=JST).timestamp())
            self.assertEqual([(r[0], r[1], r[3]) for r in rows], [('#試験運行', 'x_api', 3), ('新番組', 'x_api', 1)])


class PressReleaseTests(TestCase):
    def test_ended_campaigns_are_detected(self):
        from ravora.japanese_primary import campaign_over
        seen = datetime(2026, 12, 10, 18, 50, tzinfo=JST).timestamp()
        self.assertTrue(campaign_over('期間は11月10日（火）11時から11月24日（火）15時まで', datetime(2026, 11, 9, tzinfo=JST), seen))
        self.assertFalse(campaign_over('期間は2027年1月12日の17時59分までです', datetime(2026, 12, 10, tzinfo=JST), seen))
        self.assertFalse(campaign_over('本日発売します', datetime(2026, 12, 9, tzinfo=JST), seen))


class TrendProgramTests(TestCase):
    def test_publisher_must_be_a_name_and_titles_must_be_readable(self):
        from ravora.japanese_trend_program import publisher_name, readable_title
        self.assertEqual(publisher_name(dict(name='コミックナタリー | 漫画', url='https://natalie.mu/x')), 'コミックナタリー')
        for name in ('', 'www.fashion-press.net'):
            with self.assertRaises(ValueError):
                publisher_name(dict(name=name, url='https://www.fashion-press.net/news/1'))
        self.assertFalse(readable_title('巨为ﬁ泉圭輔的移籍'))
        self.assertTrue(readable_title('坂本怜、Next Gen ATPファイナルズ初戦で敗れる'))

    def test_one_bad_story_does_not_hold_the_others(self):
        from ravora import japanese_trend_program as t
        good = dict(trend=dict(source='google', term='試験運行', at='2026-12-09T15:40:00+09:00'),
                    title='週末の試験運行', terms=['試験運行'],
                    documents=[dict(url=REPORT, name='放送局', title='試験運行', body=BODY, at='2026-12-09T14:30:00+09:00')],
                    lines=[dict(kind='report', source=REPORT, publisher='放送局', quote=ANCHOR,
                                text=t.observation_text('google', '試験運行', datetime(2026, 12, 9, 15, 40, tzinfo=JST))
                                + '放送局によると、週末の試験運行が始まりました。')])
        bad = json.loads(json.dumps(good))
        bad['title'] = '巨为ﬁ'
        bad['trend']['term'] = '別の題'
        plan = dict(schema=t.SCHEMA, slot=SLOT, replay=False, generated_at=SLOT - 1800, topics=[bad, good])
        with self.assertLogs('ravora.japanese_trend_program', 'WARNING'):
            self.assertEqual(len(t.readings(plan, SLOT)), 1)
        old = json.loads(json.dumps(good))
        old['trend']['at'] = '2026-12-08T22:00:00+09:00'
        with self.assertRaises(ValueError), self.assertLogs('ravora.japanese_trend_program', 'WARNING'):
            t.readings(dict(plan, topics=[old]), SLOT)


class SettleTests(TestCase):
    def test_finished_prep_calls_count_their_measured_cost_and_free_the_slot(self):
        from ravora.conversation import JA_NEWS_PREP_SHORT_MICROUSD, MemoryStore, reply_cost
        from ravora.providers import ProviderError
        usage = dict(input_tokens=1400, output_tokens=380, thought_tokens=0)
        with TemporaryDirectory() as folder:
            store = MemoryStore(Path(folder)/'budget.sqlite3')
            store.start('t', 'series-preparation:ja', 'test')
            def call(tag=True, settle=True):
                key = store.prepare_call('t', 'gemini', 'generate',
                                         dict(purpose='ja_news_write', **({'ja_news_prep_slot': SLOT} if tag else {})),
                                         model='gemini-3.5-flash-lite', mode='cloud')
                try:
                    store.dispatch_budgeted_reply(key, 4000, 3300, 1, 10)
                except ProviderError as error:
                    store.call_state(key, 'cancelled_before_send')
                    return str(error)
                if settle:
                    store.call_usage(key, usage)
                    store.settle_reply(key, usage)
                    store.settle_reply(key, dict(input_tokens=1, output_tokens=1))  # settles once
                return key
            first = call()
            with store.connect() as db:
                summary = json.loads(db.execute('SELECT summary FROM provider_calls WHERE id=?', (first,)).fetchone()[0])
            self.assertEqual(summary['reply_reserved_microusd'], reply_cost(usage))
            self.assertGreater(summary['reply_reservation_before_settle'], 5 * reply_cost(usage))
            # Settled at measured cost, about 70 short calls fit where ~7 reservations did.
            results = [call() for _ in range(60)]
            self.assertFalse(any(r == 'JA_NEWS_PREP_SHORT_LIMIT' for r in results))
            self.assertGreater(JA_NEWS_PREP_SHORT_MICROUSD, 60 * reply_cost(usage))
            # Calls outside the news bank and unmeasured calls keep their reservation.
            other = call(tag=False)
            store.settle_reply(other, usage)
            missing = call(settle=False)
            store.settle_reply(missing, dict(input_tokens=None, output_tokens=3))
            with store.connect() as db:
                kept = [json.loads(db.execute('SELECT summary FROM provider_calls WHERE id=?', (k,)).fetchone()[0])
                        for k in (other, missing)]
            self.assertTrue(all('reply_reservation_before_settle' not in k for k in kept))


class StartWindowTests(TestCase):
    def test_runs_long_before_the_slot_do_nothing(self):
        with TemporaryDirectory() as folder:
            bank = Bank(Path(folder)/'ja-news-bank.sqlite3')
            get = Mock(side_effect=AssertionError)
            self.assertEqual(prep.prepare(bank, SLOT, get, Mock(), clock=lambda: SLOT - 18*3600)['status'], 'too_early')
            get.assert_not_called()


def refusing(get, url, code, retry_after=None):
    """``get`` that answers ``url`` with an HTTP error, everything else as before."""
    import io
    from urllib.error import HTTPError
    def fetch(asked):
        if asked == url:
            raise HTTPError(asked, code, 'refused', {'Retry-After': retry_after} if retry_after else {}, io.BytesIO())
        return get(asked)
    return fetch


class SourceBusyTests(TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.bank = Bank(Path(self.tmp.name)/'ja-news-bank.sqlite3')

    def tearDown(self):
        self.tmp.cleanup()

    def run_once(self, get, ask=None):
        return prep.prepare(self.bank, SLOT, get, lambda a: ask or Mock(side_effect=[DRAFT, REVIEW, {}]),
                            clock=lambda: SLOT - 3*3600, log=lambda *_: None)

    def test_rate_limited_report_is_not_recorded_and_a_later_run_writes_it(self):
        result = self.run_once(refusing(pages(), REPORT, 429, '120'))
        self.assertEqual((result['new'], result['stopped']), (0, 'source_busy'))
        self.assertEqual(self.bank.known(SLOT), set())
        self.assertEqual(self.run_once(pages())['ready'], 1)

    def test_one_failing_page_is_skipped_unrecorded_without_stopping_the_pass(self):
        result = self.run_once(refusing(pages(), REPORT, 502))
        self.assertEqual((result['new'], result['stopped'], result['unreadable']), (0, None, 0))
        self.assertEqual(self.bank.known(SLOT), set())

    def test_a_removed_report_is_recorded_unreadable_for_good(self):
        result = self.run_once(refusing(pages(), REPORT, 404))
        self.assertEqual(result['bank'], {'unreadable': 1})

    def test_rate_limited_listing_ends_the_run(self):
        result = self.run_once(refusing(pages(), 'https://news.yahoo.co.jp/topics/top-picks', 429))
        self.assertEqual(result['status'], 'source_busy')

    def test_paced_requests_keep_the_interval(self):
        moments, slept = [0.0, 0.2, 1.0, 5.0, 5.0], []
        clock = lambda: moments.pop(0)
        get = prep.paced(lambda url: url, 1.0, clock, slept.append)
        for url in ('a', 'b', 'c'):
            get(url)
        self.assertEqual([round(s, 3) for s in slept], [0.8])


class GoneTests(TestCase):
    def desk(self):
        with TemporaryDirectory() as folder:
            bank = Bank(Path(folder)/'ja-news-bank.sqlite3')
            prep.prepare(bank, SLOT, pages(), lambda a: Mock(side_effect=[DRAFT, REVIEW, {}]),
                         clock=lambda: SLOT - 3*3600, log=lambda *_: None)
            return Desk(bank, SLOT, SLOT)

    def test_a_report_taken_down_before_it_airs_is_dropped(self):
        desk = self.desk()
        self.assertEqual(len(desk.items(SLOT, SLOT)), 1)
        desk.drop_gone(refusing(pages(), REPORT, 404), SLOT, (), lambda: True)
        self.assertEqual(desk.items(SLOT, SLOT), ())

    def test_a_busy_or_live_report_stays_and_is_not_fetched_again_at_once(self):
        desk = self.desk()
        get = Mock(side_effect=refusing(pages(), REPORT, 429))
        desk.drop_gone(get, SLOT, (), lambda: True)
        desk.drop_gone(get, SLOT + 60, (), lambda: True)
        self.assertEqual(len(desk.items(SLOT, SLOT)), 1)
        self.assertEqual(get.call_count, 1)


class NotifyTests(TestCase):
    def test_two_rate_limited_runs_in_a_row_notify_once(self):
        sent = []
        send = lambda text: sent.append(text) or True
        with TemporaryDirectory() as folder:
            path = Path(folder)/'busy.json'
            busy = dict(stopped='source_busy', bank={'ready': 3})
            prep.busy_notice(path, SLOT, busy, send)
            self.assertEqual(sent, [])
            prep.busy_notice(path, SLOT, dict(stopped=None), send)  # a good run resets the count
            prep.busy_notice(path, SLOT, dict(status='source_busy'), send)
            prep.busy_notice(path, SLOT, busy, send)
            prep.busy_notice(path, SLOT, busy, send)
            self.assertEqual(len(sent), 1)
            self.assertIn('2回', sent[0])

PUBLISHER_URL = 'https://www.example-shimbun.jp/article/20261209-001'


def publisher_page(headline, body, *, published='2026-12-09T14:00:00+09:00', ld=False, free=True,
                   charset='utf-8', paragraphs=True):
    data = {'@context': 'https://schema.org', '@type': 'NewsArticle', 'headline': headline,
            'datePublished': published, 'publisher': {'@type': 'Organization', 'name': '例示新聞'}}
    if ld:
        data['articleBody'] = body
    if not free:
        data['isAccessibleForFree'] = False
    text = (f'<html><head><meta charset="{charset}"><script type="application/ld+json">'
            f'{json.dumps({"@graph": [data]}, ensure_ascii=False)}</script></head><body>'
            f'<article><figure><figcaption>写真の説明文</figcaption></figure>'
            + (''.join(f'<p>{p}</p>' for p in body.split('。') if p) if paragraphs else '') + '</article></body></html>')
    return text.encode(charset)


LONG_BODY = 'ホンダは10日、軽自動車など1万台のリコールを国土交通省に届け出た。' + BODY * 3


class PublisherFallbackTests(TestCase):
    def test_yahoo_listing_cooldown_does_not_block_trend_articles(self):
        from ravora.japanese_news_desk import LISTING
        observed = datetime(2026, 12, 9, 15, 40, tzinfo=JST)
        rows = [('最初の語', 'x_api', observed, 1), ('ホンダ リコール', 'google', observed, None)]
        links = {'ホンダリコール': ((PUBLISHER_URL, '例示新聞'),)}
        calls = []
        def get(url):
            calls.append(url)
            if url == LISTING:
                return refusing(Mock(), LISTING, 429, '120')(url)
            self.assertEqual(url, PUBLISHER_URL)
            return publisher_page('ホンダ、1万台リコール', LONG_BODY)
        with TemporaryDirectory() as folder:
            bank = Bank(Path(folder)/'bank.sqlite3')
            report, view = DRAFT['lines']
            draft = dict(lines=[dict(report, speech='例示新聞が、ホンダのリコールを報じたよ。'), view])
            ask = Mock(side_effect=[draft, REVIEW])
            result = prep.prepare(bank, SLOT, get, lambda _: ask, trends=rows, trend_links=links,
                                  clock=lambda: SLOT - 3600, log=Mock(), max_trend_searches=1)
            self.assertEqual((result['status'], result['trends']['ready']), ('source_busy', 1))
            self.assertEqual(calls, [LISTING, PUBLISHER_URL])
        calls.clear()
        desk = Desk()
        desk.trend_pending = rows.copy()
        desk.trend_links = links
        self.assertEqual(desk.refresh(get, SLOT - 3600, SLOT + 7200, lambda: True), 'source_busy')
        self.assertEqual(list(desk.rows), [PUBLISHER_URL])
        self.assertEqual(calls, [LISTING, PUBLISHER_URL])

    def test_reads_article_body_or_article_paragraphs_from_the_publisher_page(self):
        from ravora.japanese_news_desk import publisher_report
        now = SLOT - 3600
        for page in (publisher_page('ホンダがリコール', LONG_BODY, ld=True),
                     publisher_page('ホンダがリコール', LONG_BODY),
                     publisher_page('ホンダがリコール', LONG_BODY, charset='shift_jis')):
            section, date = publisher_report(PUBLISHER_URL, lambda url: page, now, 'ヒント社')
            self.assertEqual((section[0], section[2], section[3], date), ('ホンダがリコール', PUBLISHER_URL, '例示新聞', '2026-12-09'))
            self.assertTrue(section[1].startswith('ホンダは10日'))
            self.assertNotIn('写真の説明文', section[1])

    def test_teasers_paywalls_and_old_or_undated_pages_are_unreadable(self):
        from ravora.japanese_news_desk import publisher_report
        now = SLOT - 3600
        for page in (publisher_page('ホンダがリコール', 'ホンダは10日、リコールを届け出た。'),
                     publisher_page('ホンダがリコール', LONG_BODY, free=False),
                     publisher_page('ホンダがリコール', LONG_BODY, published='2026-12-01T10:00:00+09:00')):
            self.assertIsNone(publisher_report(PUBLISHER_URL, lambda url: page, now))
        undated = publisher_page('ホンダがリコール', LONG_BODY).replace(b'"datePublished": "2026-12-09T14:00:00+09:00", ', b'')
        self.assertIsNone(publisher_report(PUBLISHER_URL, lambda url: undated, now))
        self.assertIsNone(publisher_report('https://x.com/someone/status/1', Mock(side_effect=AssertionError), now))

    def search(self, refuse=False):
        def get(url):
            if url.startswith('https://news.yahoo.co.jp/search?'):
                if refuse:
                    return refusing(lambda u: b'', url, 429)(url)
                return b''
            if url == PUBLISHER_URL:
                return publisher_page('ホンダ、1万台リコール', LONG_BODY)
            if url.endswith('/teaser'):
                return publisher_page('ホンダ、1万台リコール', 'ホンダは10日、リコールを届け出た。')
            raise AssertionError(url)
        return get

    def test_yahoo_miss_falls_back_to_the_trend_links_and_records_the_route(self):
        from ravora.japanese_news_desk import trend_article
        observed = datetime(2026, 12, 9, 15, 40, tzinfo=JST)
        links = ((PUBLISHER_URL, '例示新聞'),)
        self.assertIsNone(trend_article('ホンダ リコール', 'google', observed, None, self.search(), SLOT - 3600, SLOT + 7200))
        a = trend_article('ホンダ リコール', 'google', observed, None, self.search(), SLOT - 3600, SLOT + 7200, links)
        route = dict(a.retrieval)
        self.assertEqual((route['route'], route['reason'], route['sources'], route['links_tried']),
                         ('publisher_fallback', 'yahoo_no_match', (PUBLISHER_URL,), 1))
        self.assertEqual(a.edition.url, PUBLISHER_URL)
        refused = trend_article('ホンダ リコール', 'google', observed, None, self.search(True), SLOT - 3600, SLOT + 7200, links)
        self.assertEqual(dict(refused.retrieval)['reason'], 'yahoo_refused')
        from ravora.japanese_news_desk import SourceBusy
        with self.assertRaises(SourceBusy):
            # Refused with no fallback that reads: left for a later pass, never recorded unreadable.
            trend_article('ホンダ リコール', 'google', observed, None, self.search(True), SLOT - 3600, SLOT + 7200,
                          (('https://www.example-shimbun.jp/teaser', ''),))

    def test_route_survives_the_bank_and_reaches_the_citation(self):
        from ravora.japanese_news_desk import trend_article
        observed = datetime(2026, 12, 9, 15, 40, tzinfo=JST)
        a = trend_article('ホンダ リコール', 'google', observed, None, self.search(), SLOT - 3600, SLOT + 7200,
                          ((PUBLISHER_URL, '例示新聞'),))
        back = article_from(article_json(a))
        self.assertEqual(back, a)
        self.assertEqual(back.citation(1)['retrieval']['route'], 'publisher_fallback')
        old = json.loads(article_json(article()))
        old.pop('retrieval')
        self.assertEqual(article_from(json.dumps(old)).retrieval, ())

    def test_recent_links_come_from_the_google_archive(self):
        from ravora.japanese_news_desk import recent_links
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root/'google-hours').mkdir()
            (root/'google-hours'/'2026-12-09T15.json').write_text(json.dumps(dict(
                region='JP', source='google_trends', observed_at='2026-12-09T15:00:00+09:00',
                trends=[dict(rank=1, trend='ホンダ リコール', published_at='2026-12-09T14:50:00+09:00',
                             articles=[dict(url=PUBLISHER_URL, publisher='例示新聞'),
                                       dict(url='http://insecure.example/a', publisher='x')])]), ensure_ascii=False))
            links = recent_links(root, SLOT - 3600)
            self.assertEqual(links, {'ホンダリコール': ((PUBLISHER_URL, '例示新聞'),)})


def unittest_patch(target, name, value):
    from unittest.mock import patch
    return patch.object(target, name, value)


class EventMatchTests(TestCase):
    SEARCH = TrendTests.SEARCH
    get = TrendTests.get
    observed = TrendTests.observed

    def test_two_outlets_wording_one_event_differently_are_bundled(self):
        from ravora.japanese_news_desk import trend_article
        get = self.get([('楽天、ソト獲得', '楽天が今季までロッテでプレーしたネフタリ・ソト内野手（37）を獲得することが9日、分かった。' + BODY, '甲社'),
                        ('楽天がソトと合意', '楽天が、今季ロッテに在籍したネフタリ・ソト内野手（37）と契約合意したことが9日、分かった。' + BODY, '乙社')])
        story = trend_article('ソト', 'google', self.observed(), None, get, SLOT - 3600, SLOT + 7200)
        self.assertEqual([s[3] for s in story.source_sections], ['甲社', '乙社'])
        self.assertTrue(reaches_writer(story))

    def test_shared_product_does_not_join_a_release_and_a_recall(self):
        from unittest.mock import patch
        from ravora.japanese_news_desk import trend_article, widen
        release = ('トヨタが新型電気自動車を発売', 'トヨタは9日、新型電気自動車の国内販売を始めると発表した。' + BODY)
        recall = ('トヨタが新型電気自動車を自主回収', 'トヨタは9日、先月発売した新型電気自動車の自主回収を国土交通省に届け出た。' + BODY)
        get = self.get([(*release, '甲社'), (*recall, '乙社')])
        story = trend_article('トヨタ', 'x_api', self.observed(), 1, get, SLOT - 3600, SLOT + 7200)
        self.assertEqual([s[0] for s in story.source_sections], [release[0]])

        extra = (*recall, 'https://news.yahoo.co.jp/articles/' + '1' * 40, '乙社')
        ask = Mock(return_value={'query': 'トヨタ 電気自動車'})
        with patch('ravora.japanese_news_desk.search_reports', return_value=[(extra, '2026-12-09')]):
            self.assertEqual(widen(story, Mock(), SLOT - 3600, ask), story)
        self.assertEqual([call.args[0] for call in ask.call_args_list], ['ja_deep_terms'])
        old_bundle = replace(story, source_sections=(*story.source_sections, extra),
                             source_dates=(*story.source_dates, (extra[2], '2026-12-09')))
        self.assertFalse(reaches_writer(old_bundle))

    def test_a_shared_action_does_not_join_different_products(self):
        from unittest.mock import patch
        from ravora.japanese_news_desk import trend_article, widen
        get = self.get([('トヨタが新型電気自動車Aを発売', 'トヨタは9日、新型電気自動車Aを発売すると発表した。' + BODY, '甲社'),
                        ('トヨタが新型電気自動車Bを発売', 'トヨタは9日、新型電気自動車Bの販売を開始すると発表した。' + BODY, '乙社')])
        story = trend_article('トヨタ', 'x_api', self.observed(), 1, get, SLOT - 3600, SLOT + 7200)
        self.assertEqual([s[3] for s in story.source_sections], ['甲社'])
        extra = ('トヨタが新型電気自動車Bを発売', 'トヨタは9日、新型電気自動車Bの販売を開始すると発表した。' + BODY,
                 REPORT, '乙社')
        ask = Mock(return_value={'query': 'トヨタ 電気自動車'})
        with patch('ravora.japanese_news_desk.search_reports', return_value=[(extra, '2026-12-09')]):
            self.assertEqual(widen(story, Mock(), SLOT - 3600, ask), story)
        self.assertEqual([call.args[0] for call in ask.call_args_list], ['ja_deep_terms'])
        old_bundle = replace(story, source_sections=(*story.source_sections, extra),
                             source_dates=(*story.source_dates, (extra[2], '2026-12-09')))
        self.assertFalse(reaches_writer(old_bundle))

    def test_explicit_numbered_variant_is_blocked_before_review_and_on_replay(self):
        from unittest.mock import patch
        from ravora.japanese_news_desk import event_pair_digest, trend_article, widen
        stamp = '2026-12-09'
        pairs = (
            ('Pixel', '新型スマートフォンPixel 10を発売した。', 'スマートフォンPixel 10aの国内販売を開始した。'),
            ('iPhone', 'iPhone 16を発売した。', 'iPhone 16eを発売した。'),
        )
        for family, first, second in pairs:
            with self.subTest(family=family):
                main_body, extra_body = ('メーカーは9日、' + claim + BODY for claim in (first, second))
                search = self.get([(family + 'の新製品を発売', main_body, '甲社'),
                                   (family + 'の別モデルを発売', extra_body, '乙社')])
                story = trend_article(family, 'x_api', self.observed(), 1, search, SLOT - 3600, SLOT + 7200)
                self.assertEqual([row[3] for row in story.source_sections], ['甲社'])
                extra = (family + 'の別モデルを発売', extra_body, REPORT, '乙社')
                ask = Mock(side_effect=[{'query': family + ' 発売'},
                                        {'same': [{'id': 0, 'reference': first, 'candidate': second}]}])
                with patch('ravora.japanese_news_desk.search_reports', return_value=[(extra, stamp)]):
                    self.assertEqual(widen(story, Mock(), SLOT - 3600, ask), story)
                self.assertEqual([call.args[0] for call in ask.call_args_list], ['ja_deep_terms'])

                check = event_pair_digest((story.source_sections[0], stamp), (extra, stamp))
                saved = replace(story, source_sections=(*story.source_sections, extra),
                                source_dates=(*story.source_dates, (REPORT, stamp)), event_checks=(check,))
                self.assertFalse(reaches_writer(article_from(article_json(saved))))

    def test_series_name_still_reaches_editorial_review(self):
        from unittest.mock import patch
        from ravora.japanese_news_desk import widen
        first = 'グーグルは9日、新型スマートフォンPixel 10を発売した。'
        second = 'グーグルは9日、Pixel 10シリーズを発売した。対象製品はPixel 10です。'
        main = ('Pixel 10発売', first, REPORT, '甲社')
        extra = ('Pixel 10シリーズの販売開始', second, RELATED, '乙社')
        story = replace(article(), source_sections=(main,), trend='Pixel',
                        trend_observation=('x_api', self.observed().isoformat(), 1),
                        source_dates=((REPORT, '2026-12-09'),))
        ask = Mock(side_effect=[{'query': 'グーグル Pixel'},
                                {'same': [{'id': 0, 'reference': first, 'candidate': '対象製品はPixel 10です。'}]}])
        with patch('ravora.japanese_news_desk.search_reports', return_value=[(extra, '2026-12-09')]):
            wide = widen(story, Mock(), SLOT - 3600, ask)
        self.assertEqual([call.args[0] for call in ask.call_args_list], ['ja_deep_terms', 'ja_deep_match'])
        self.assertEqual(wide.source_sections, (main, extra))
        self.assertTrue(reaches_writer(wide))

    def test_paraphrases_and_abbreviations_reach_review_and_use_only_verified_sources(self):
        from unittest.mock import patch
        from ravora.japanese_news_desk import widen
        cases = (
            ('ホンダ', '本田技研工業は9日、軽自動車など1万台のリコールを国土交通省に届け出た。',
             'ホンダは9日、軽乗用車N-BOX約1万台のリコールを国土交通省に届け出た。'),
            ('楽天', '東北楽天は9日、前ロッテのソト内野手を獲得したと発表した。',
             '楽天は9日、ネフタリ・ソト内野手（37）と契約合意したと発表した。'),
            ('サントリー', 'サントリーは9日、新商品「天然水スパークリング」を発売した。',
             'サントリーは9日、炭酸水の新商品を全国で発売した。'),
        )
        for term, first, second in cases:
            with self.subTest(term=term):
                main = (term + 'の発表', first, REPORT, '甲社')
                candidate = (term + 'の続報', second, 'https://news.yahoo.co.jp/articles/' + 'b' * 40, '乙社')
                # Same date and type of action, with wording whose identity still needs editorial comparison.
                unrelated = (term + 'の別件', second.replace('新商品', '別ラインの商品') + BODY,
                             'https://news.yahoo.co.jp/articles/' + 'c' * 40, '丙社')
                story = replace(article(), source_sections=(main,), trend=term,
                                trend_observation=('google', self.observed().isoformat(), None),
                                source_dates=((REPORT, '2026-12-09'),))
                review = Mock(side_effect=[{'query': term + ' 発表'},
                                           {'same': [{'id': 0, 'reference': first, 'candidate': second},
                                                     {'id': 1, 'reference': first, 'candidate': '記事に存在しない照合根拠です。'}]}])
                with patch('ravora.japanese_news_desk.search_reports',
                           return_value=[(candidate, '2026-12-09'), (unrelated, '2026-12-09')]):
                    wide = widen(story, Mock(), SLOT - 3600, review)
                self.assertEqual([call.args[0] for call in review.call_args_list], ['ja_deep_terms', 'ja_deep_match'])
                self.assertEqual(wide.source_sections, (main, candidate))
                self.assertEqual(len(wide.event_checks), 1)
                self.assertFalse(reaches_writer(replace(wide, event_checks=())))
                self.assertTrue(reaches_writer(article_from(article_json(wide))))
                changed = replace(wide, source_sections=(main, (candidate[0], second + BODY, *candidate[2:])))
                self.assertFalse(reaches_writer(changed))
                redated = replace(wide, source_dates=((REPORT, '2026-12-09'), (candidate[2], '2026-12-10')))
                self.assertFalse(reaches_writer(redated))

    def test_short_lead_still_yields_event_date_actor_and_action(self):
        from ravora.japanese_news_desk import event_action, trend_event
        section = ('決算発表', '任天堂は9日、通期の決算を発表した。', REPORT, '甲社')
        parsed = trend_event(section, '2026-12-09')
        self.assertEqual(parsed[:2], (datetime(2026, 12, 9).date(), '任天堂'))
        self.assertEqual(event_action(parsed[2])[0], 'earnings')

    def test_named_products_without_a_positive_review_stay_out_of_the_manuscript(self):
        from unittest.mock import patch
        from ravora.japanese_news_desk import widen
        main = ('天然水スパークリング発売', 'サントリーは9日、新商品「天然水スパークリング」を発売した。', REPORT, '甲社')
        extra_url = 'https://news.yahoo.co.jp/articles/' + 'b' * 40
        extra = ('クラフトボス無糖発売', 'サントリーは9日、別の新商品「クラフトボス無糖」を発売した。', extra_url, '乙社')
        story = replace(article(), source_sections=(main,), trend='サントリー',
                        trend_observation=('google', self.observed().isoformat(), None),
                        source_dates=((REPORT, '2026-12-09'),))
        ask = Mock(side_effect=[{'query': 'サントリー 新商品'}, {'same': []}])
        with patch('ravora.japanese_news_desk.search_reports', return_value=[(extra, '2026-12-09')]):
            self.assertEqual(widen(story, Mock(), SLOT - 3600, ask), story)
        self.assertEqual(ask.call_args.args[0], 'ja_deep_match')
        self.assertTrue(reaches_writer(story))
        saved_without_review = replace(story, source_sections=(main, extra),
                                         source_dates=(*story.source_dates, (extra_url, '2026-12-09')))
        self.assertFalse(reaches_writer(saved_without_review))

    def test_deepen_replays_a_verified_trend_from_the_bank(self):
        from unittest.mock import patch
        first = '市交通局は9日、土日の試験運行を来月も延長すると発表した。'
        second = '交通局は9日、週末の運行実験を翌月も続けると公表した。'
        main = ('週末の特別運行を延長', first + BODY, REPORT, '放送局')
        extra = ('試験運行の続報', second + BODY2, RELATED, '新聞社')
        story = replace(article(), source_sections=(main,), trend='試験運行',
                        trend_observation=('google', self.observed().isoformat(), None),
                        source_dates=((REPORT, '2026-12-09'),))
        writer = chapter_writer()
        def ask(purpose, prompt, data, *rest):
            if purpose == 'ja_deep_terms':
                return {'query': '市交通局 試験運行'}
            if purpose == 'ja_deep_match':
                return {'same': [{'id': 0, 'reference': first, 'candidate': second}]}
            return writer(purpose, prompt, data, *rest)
        with TemporaryDirectory() as folder:
            bank = Bank(Path(folder)/'bank.sqlite3')
            bank.record(SLOT, 'trend:試験運行', 1, 'ready', story, category='trend')
            with patch('ravora.japanese_news_desk.search_reports', return_value=[(extra, '2026-12-09')]):
                report = prep.deepen(bank, SLOT, lambda _: ask, clock=lambda: SLOT-3600, log=Mock(), get=Mock())
            self.assertEqual(report['written'], 1)
            (_, saved), = bank.deep(SLOT, SLOT)
            self.assertEqual(saved.source_sections, (main, extra))
            self.assertEqual(len(saved.event_checks), 1)
            chapters = list(paragraphs(saved, Mock(side_effect=AssertionError('unexpected model call')), bank))
            self.assertGreaterEqual(len(chapters), 3)
            self.assertTrue(any(line.source == RELATED for chapter in chapters for line in chapter))

    def test_a_bracketed_credit_is_not_read_as_the_event_date(self):
        from ravora.japanese_news_desk import trend_event
        section = ('t', '【12月10日 KOREA WAVE】韓国・ソウルのランドマーク、Nソウルタワーの白い柱に穴が開いたように見えると話題になっている。', 'u', 'p')
        self.assertIsNone(trend_event(section, '2026-12-10'))
        section = ('t', '【速報】ホンダは10日、軽自動車など1万台のリコールを国土交通省に届け出た。', 'u', 'p')
        self.assertEqual(trend_event(section, '2026-12-10')[:2], (datetime(2026, 12, 10).date(), 'ホンダ'))

    def test_widen_lets_the_model_judge_unparsed_reports_and_drops_explicit_conflicts(self):
        from unittest.mock import patch
        from ravora.japanese_news_desk import widen
        main = ('楽天、ソト獲得', '楽天が今季までロッテでプレーしたネフタリ・ソト内野手を獲得することが9日、分かった。' + BODY, REPORT, '甲社')
        story = replace(article(), source_sections=(main,), trend_observation=('google', self.observed().isoformat(), None),
                        source_dates=((REPORT, '2026-12-09'),))
        story = replace(story, edition=replace(story.edition, date='2026-12-09'))
        unparsed = ('ソト、楽天へ', '新天地は楽天。ネフタリ・ソト内野手の移籍が決まった。' + BODY, REPORT.replace('a', 'b'), '乙社')
        other_day = ('楽天、ソト獲得へ', '楽天は5日、ネフタリ・ソト内野手の調査を始めた。' + BODY, REPORT.replace('a', 'c'), '丙社')
        seen = []
        def ask(purpose, prompt, data, *rest):
            if purpose == 'ja_deep_terms':
                return {'query': '楽天 ソト'}
            seen.append([c['publisher'] for c in data['candidates']])
            return {'same': [{'id': 0, 'reference': 'ネフタリ・ソト内野手を獲得', 'candidate': 'ネフタリ・ソト内野手の移籍が決まった'}]}
        with patch('ravora.japanese_news_desk.search_reports',
                   return_value=[(unparsed, '2026-12-09'), (other_day, '2026-12-05')]):
            wide = widen(story, Mock(), SLOT - 3600, ask)
        self.assertEqual(seen, [['乙社']])
        self.assertEqual([s[3] for s in wide.source_sections], ['甲社', '乙社'])
        self.assertTrue(reaches_writer(wide))  # A model-approved report without a dated lead is not held.
        conflict = replace(wide, source_sections=(main, other_day),
                           source_dates=((REPORT, '2026-12-09'), (other_day[2], '2026-12-05')))
        self.assertFalse(reaches_writer(conflict))


def reaches_writer(story):
    """Whether the event check let the story through to the writer (the empty draft is held after)."""
    ask = Mock(return_value={})
    with TestCase().assertRaises(EditionHeld):
        list(paragraphs(story, ask))
    return 'ja_news_write' in [c.args[0] for c in ask.call_args_list]


class DeskPacingTests(TestCase):
    def desk(self, folder, now):
        from ravora.japanese_news_desk import Desk
        root = Path(folder)
        (root/'google-hours').mkdir()
        (root/'google-hours'/'2026-12-09T15.json').write_text(json.dumps(dict(
            region='JP', observed_at=datetime(2026, 12, 9, 15, 40, tzinfo=JST).isoformat(),
            trends=[dict(trend='試験運行'), dict(trend='新番組')])))
        bank = Bank(root/'bank.sqlite3')
        desk = Desk(bank, SLOT, now)
        desk.trend_dir = root
        return desk

    def test_trends_wait_for_the_pickup_queue_and_space_their_lookups(self):
        from unittest.mock import patch
        now = SLOT + 600
        with TemporaryDirectory() as folder:
            desk = self.desk(folder, now)
            desk.next_listing = now + 3600
            desk.pending = ['https://news.yahoo.co.jp/pickup/6500001']
            with patch('ravora.japanese_news_desk.trend_article', return_value=None) as lookup, \
                 patch('ravora.japanese_news_desk.read_pickup', return_value=None):
                desk.refresh(Mock(return_value=b''), now, SLOT + 7200, lambda: True)
                self.assertEqual(lookup.call_count, 0)   # Listing news first.
                desk.refresh(Mock(return_value=b''), now + 30, SLOT + 7200, lambda: True)
                self.assertEqual(lookup.call_count, 1)   # Queue empty: one trend.
                desk.refresh(Mock(return_value=b''), now + 60, SLOT + 7200, lambda: True)
                self.assertEqual(lookup.call_count, 1)   # Not again within TREND_TRY_GAP.
                desk.refresh(Mock(return_value=b''), now + 90, SLOT + 7200, lambda: True)
                self.assertEqual(lookup.call_count, 2)

    def test_a_busy_bank_does_not_stop_the_broadcast(self):
        import sqlite3
        from unittest.mock import patch
        now = SLOT + 600
        with TemporaryDirectory() as folder:
            desk = self.desk(folder, now)
            desk.next_listing = now + 3600
            desk.bank.record_trend_miss = Mock(side_effect=sqlite3.OperationalError('database is locked'))
            with patch('ravora.japanese_news_desk.trend_article', return_value=None):
                desk.refresh(Mock(return_value=b''), now, SLOT + 7200, lambda: True)
            self.assertEqual(len(desk.trend_misses), 1)

    def test_an_exclusive_bank_lock_times_out_during_schema_access(self):
        from contextlib import closing
        import sqlite3
        from time import monotonic
        with TemporaryDirectory() as folder:
            path = Path(folder)/'bank.sqlite3'
            bank = Bank(path)
            self.assertEqual(bank.known(SLOT), set())
            with closing(sqlite3.connect(path)) as connection:
                connection.execute('BEGIN EXCLUSIVE')
                start = monotonic()
                with self.assertRaisesRegex(sqlite3.OperationalError, 'database is locked'):
                    bank.record_trend_miss(SLOT, 'trend:試験運行', SLOT - 60, 'revision')
                self.assertLess(monotonic() - start, 3.5)
            self.assertEqual(bank.trend_misses(SLOT), {})

    def test_502_on_pending_pickup_allows_direct_lookup_without_yahoo_search(self):
        from ravora.japanese_news_desk import SEARCH
        now = SLOT + 600
        observed = datetime.fromtimestamp(now - 600, JST)
        desk = Desk()
        desk.next_listing = now + 600
        desk.pending = ['https://news.yahoo.co.jp/pickup/' + str(n) for n in range(12)]
        desk.trend_pending = [('リンクなし', 'x_api', observed, 1), ('ホンダ リコール', 'google', observed, None)]
        desk.trend_links = {'ホンダリコール': ((PUBLISHER_URL, '例示新聞'),)}
        calls = []
        def get(url):
            calls.append(url)
            if '/pickup/' in url:
                return refusing(Mock(), url, 502)(url)
            self.assertEqual(url, PUBLISHER_URL)
            return publisher_page('ホンダ、1万台リコール', LONG_BODY)
        for offset in range(0, 180, 30):
            self.assertEqual(desk.refresh(get, now + offset, SLOT + 7200, lambda: True), 'source_busy')
        self.assertIn(PUBLISHER_URL, desk.rows)
        self.assertTrue(desk.pending)
        self.assertFalse(any(url.startswith(SEARCH) for url in calls))
        self.assertEqual(desk.trend_pending[0][0], 'リンクなし')

    def test_a_stored_miss_is_retried_after_fresh_terms(self):
        from unittest.mock import patch
        from ravora.japanese_news_desk import trend_revision
        now = SLOT + 600
        with TemporaryDirectory() as folder:
            desk = self.desk(folder, now)
            desk.bank.record_trend_miss(SLOT, 'trend:試験運行', now - 3600, 'old')
            desk = type(desk)(desk.bank, SLOT, now)
            desk.trend_dir = Path(folder)
            desk.next_listing = now + 3600
            with patch('ravora.japanese_news_desk.trend_article', return_value=None) as lookup:
                desk.refresh(Mock(return_value=b''), now, SLOT + 7200, lambda: True)
            self.assertEqual(lookup.call_args.args[0], '新番組')


class PrepMissLockTests(TestCase):
    def test_a_locked_bank_does_not_fail_the_prep_run(self):
        import sqlite3
        now = SLOT - 3600
        with TemporaryDirectory() as folder:
            bank = Bank(Path(folder)/'bank.sqlite3')
            bank.record_trend_miss = Mock(side_effect=sqlite3.OperationalError('database is locked'))
            log = Mock()
            rows = [('試験運行', 'google', TrendTests.observed(None), None)]
            result = prep.trend_pass(bank, SLOT, Mock(return_value=b''), Mock(), rows, [],
                                     clock=lambda: now, limit=5, log=log)
        self.assertEqual((result['searched'], result['unreadable']), (1, 1))
        self.assertTrue(any('not saved' in c.args[0] for c in log.call_args_list))
