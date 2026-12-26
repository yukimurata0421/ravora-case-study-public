import json
from collections import Counter
from hashlib import sha256
from pathlib import Path
import unittest

from ravora.japanese_entry import (SIGNPOST, announcement_first, arrange_plan, entry_lines, readings_with_entries,
                                   spoken_name, unsupported_framing)
from ravora.japanese_program import readings
from ravora.japanese_shared_links import resolve_shared, shared_links
from ravora.japanese_primary import Match

class SharedLinkTests(unittest.TestCase):
    def test_links_ranked_by_distinct_posters_without_status_links(self):
        entries = [dict(userId=u, urls=[dict(expandedUrl=x)]) for u, x in
                   [(1, 'https://a.example.jp/p'), (2, 'https://a.example.jp/p'), (2, 'https://a.example.jp/p'),
                    (3, 'https://b.example.jp/q'), (4, 'https://x.com/s/status/1'), (5, 'http://plain.example.jp/')]]
        ordered, counts = shared_links(entries)
        self.assertEqual(ordered, ['https://a.example.jp/p', 'https://b.example.jp/q'])
        self.assertEqual(counts['https://a.example.jp/p'], 2)

    def test_terminal_reasons_do_not_fetch(self):
        def get(url):
            raise AssertionError('no fetch expected')
        for reason in ('sensitive_event', 'context_unavailable', 'no_contemporary_posts'):
            result, tried = resolve_shared('語', 0, get, base=Match(reason))
            self.assertEqual((result.reason, tried), (reason, []))


if __name__ == '__main__':
    unittest.main()


class SharedLinkPositiveTests(unittest.TestCase):
    """Synthetic: an issuer's own page whose path is not press-like is shared by two posters."""
    def setUp(self):
        import ravora.japanese_primary as jp
        from datetime import datetime
        self.jp = jp
        self.now = datetime(2027, 1, 12, 19, tzinfo=jp.JST).timestamp()
        self.term = '星屑ステージ'
        self.url = 'https://stage.example.jp/tour2027/ticket/'
        self.entries = [dict(userId=str(i), screenName='StageOfficial' if i == 0 else f'fan{i}', createdAt=int(self.now)-10,
                             displayTextBody='星屑ステージ 追加公演のチケット先行が始まった', urls=[dict(expandedUrl=self.url)])
                        for i in range(2)]
        paragraphs = ''.join(f'<p>{t}</p>' for t in ('星屑ステージは東京で追加公演を開催いたします。',
                                                       'チケットの先行受付は1月11日から1月18日までです。',
                                                       '公演は二日間で、各日とも夕方に開演いたします。'))
        self.page = ('<html><head><title>追加公演 チケット | 星屑ステージ 公式サイト</title>'
                     '<meta property="og:title" content="星屑ステージ 追加公演 チケット先行">'
                     '<meta property="og:site_name" content="星屑ステージ 公式サイト">'
                     '<meta property="article:published_time" content="2027-01-10T10:00:00+09:00"></head>'
                     f'<body><main><h1>星屑ステージ 追加公演 チケット先行</h1>{paragraphs}'
                     '<a href="https://x.com/StageOfficial">公式X</a></main></body></html>')

    def get(self, url):
        if 'realtime/search?' in url:
            data = dict(props=dict(pageProps=dict(pageData=dict(timeline=dict(entry=self.entries)))))
            return ('<script id="__NEXT_DATA__">'+json.dumps(data)+'</script>').encode()
        if url.startswith(self.jp.SEARCH):
            return b'<div id="web"><ol></ol></div>'
        if url == self.url:
            return self.page.encode()
        raise OSError('offline')

    def test_old_route_misses_and_shared_route_accepts_through_unchanged_record(self):
        from ravora.japanese_primary import resolve
        old = resolve(self.term, self.now, self.get)
        self.assertEqual(old.reason, 'no_verified_record')
        new, tried = resolve_shared(self.term, self.now, self.get, base=old)
        self.assertEqual(new.reason, 'matched_shared_link')
        self.assertEqual(new.story.edition.publisher, '星屑ステージ 公式サイト')
        self.assertEqual(tried, [(self.url, 'accepted')])

    def test_page_published_after_observation_is_rejected(self):
        self.page = self.page.replace('2027-01-10T10:00', '2027-01-13T10:00')
        new, tried = resolve_shared(self.term, self.now, self.get)
        self.assertEqual((new.reason, tried), ('no_verified_record', [(self.url, 'rejected')]))
