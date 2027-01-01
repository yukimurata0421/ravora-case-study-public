"""ニュース原稿の取得。一時的な拒否と記事の取り下げを区別する。"""

from urllib.error import HTTPError
from urllib.parse import urlsplit


class SourceBusy(Exception):
    """Yahoo turned a request away for now (429, 5xx, timeout, network). Not an OSError, so the
    readers' own handlers never record it as unreadable: the item is left for a later pass."""

    def __init__(self, url, retry_after=0, limited=False):
        super().__init__(url)
        # limited: the site is rate limiting (429/503), so every request would fail alike.
        # Otherwise one page timed out or failed: skip it for now and go on with the rest.
        self.url, self.retry_after, self.limited = url, retry_after, limited


class YahooCooldown:
    def __init__(self):
        self.until = 0

    def fetch(self, get, clock):
        def read(url):
            if urlsplit(url).hostname != 'news.yahoo.co.jp':
                return get(url)
            now = clock()
            if now < self.until:
                raise SourceBusy(url, self.until - now, True)
            try:
                return get(url)
            except HTTPError as exc:
                if exc.code in (429, 503):
                    self.until = clock() + max(60, min(busy(exc), 900))
                raise

        return read

    def allows_trend(self, links, now):
        return self.until <= now or any(publisher_link(url) for url, _ in links)


def publisher_link(url):
    try:
        parts = urlsplit(url)
        return parts.scheme == 'https' and bool(parts.hostname) and parts.hostname != 'news.yahoo.co.jp'
    except ValueError:
        return False


def busy(exc):
    """Seconds to wait (at least 0) when ``exc`` is a temporary refusal, else None."""
    from urllib.error import URLError

    if isinstance(exc, HTTPError):
        if exc.code != 429 and exc.code < 500:
            return None
        value = (exc.headers or {}).get('Retry-After', '') if exc.headers is not None else ''
        return int(value) if str(value).strip().isdigit() else 0
    if isinstance(exc, (URLError, TimeoutError, ConnectionError)):
        return 0
    if isinstance(exc, OSError) and str(exc) in ('source_transport', 'source_incomplete'):
        return 0
    return None


def read_source(url, get):
    """待ち時間を伝えて取得を見送る。利用しないエラー応答はここで閉じる。"""
    try:
        return get(url)
    except Exception as exc:
        wait = busy(exc)
        if isinstance(exc, HTTPError):
            exc.close()
        if wait is None:
            raise
        limited = isinstance(exc, HTTPError) and exc.code in (429, 503)
        raise SourceBusy(url, wait, limited) from exc


def gone(url, get):
    """404 と 410 だけを取り下げとする。タイムアウトや一時的な拒否では消さない。"""
    try:
        get(url)
    except HTTPError as exc:
        exc.close()
        return exc.code in (404, 410)
    except Exception:
        return False
    return False
