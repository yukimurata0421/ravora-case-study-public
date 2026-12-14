"""配信前だけ外部の関心語を取得。既存の予約・課金台帳と地域別の再取得期限を共有する。"""
from urllib.error import HTTPError
import sqlite3
import time

from ravora import world_sources, world_topics
from ravora.database import Database
from ravora.desk_bank import ALIASES, DAY, FEATURES, plan
from ravora.twitch_schedule import PREPARE_SECONDS

TTL = 6*3600


def failure_delay(store, source, region, exc):
    """ここで待たず、次回以降の準備に委ねる。Retry-After がさらに長い場合は poll が優先。"""
    if isinstance(exc, HTTPError):
        if exc.code in (404, 410, 401, 403):
            return DAY
        if 300 <= exc.code < 500 and exc.code not in (408, 425, 429):
            return 6*3600
    with store.connect() as db:
        recent = db.execute('SELECT outcome FROM polls WHERE source=? AND region=? '
                            'ORDER BY started DESC,id DESC LIMIT 6', (source, region)).fetchall()
    failures = 0
    for outcome, in recent:
        if outcome in ('ok', 'budget', 'no_credentials', 'cancelled_before_send'):
            break
        failures += 1
    delay = 3600 if source == 'x' else 1200
    return min(6*3600, delay * 2**max(0, failures-1))


def interests(store, slot, now, enabled):
    # 同じ語が危険な見出しにも出た場合は別の取得元から復活させない。
    held, matches = set(), {}
    with store.connect() as db:
        for source, term, veto, observed, published in db.execute("""
            SELECT p.source,s.term,s.safety_hold,p.started,s.published
            FROM polls p JOIN signals s ON p.id=s.poll
            WHERE p.slot=? AND p.region='JP' AND p.outcome='ok' AND p.started BETWEEN ? AND ?
            """, (slot, now-TTL, now)):
            if source not in enabled or term not in ALIASES:
                continue
            if veto:
                held.add(term)
                continue
            if source == 'google' and (not published or published > now+300):
                continue
            expires = min(observed, published or observed)+TTL
            if expires > slot:
                matches[source,term] = max(expires, matches.get((source,term), 0))
    result = {}
    for (source, term), expires in matches.items():
        if term not in held:
            match = source, ALIASES[term], FEATURES.get(term, '')
            result[match] = max(int(expires), result.get(match, 0))
    return [(*match, expires) for match, expires in result.items()]


def prepare(state, slot, mode, config, *, env=None, preroll=False, clock=time.time,
            get=world_sources.fetch, active=None):
    now = clock()
    if not slot.start-TTL <= now < slot.start or slot.arm != 'ja-19':
        return dict(status='outside_window')
    settings = config.get('desk_sources', {})
    enabled = {k for k in ('google','x') if settings.get(k) is True}
    if config.get('world_topics', {}).get('enabled') is not True:
        enabled.discard('x')
    source = 'x' if preroll else 'google'
    report = dict(source=source, requested=False, status='held' if settings.get(source) is True else 'disabled', hits=0)
    refresh = None if enabled else []

    def request(*args):
        report['requested'] = True
        return get(*args)

    try:
        if enabled:
            store = Database(state/'world_topics.sqlite3', migrations=world_topics.MIGRATIONS)
        if source in enabled:
            if preroll:
                opts = world_topics.options(config.get('world_topics', {}), slot, env) if env else None
                allowed = bool(opts and opts.x_region == 'JP' and
                               slot.start-PREPARE_SECONDS <= now < slot.start-30)
            else:
                opts = world_topics.Options('ja','JP','JP',0,'')
                allowed = now < slot.start-PREPARE_SECONDS
            if allowed:
                world_topics.poll(store, slot.start, source, 'JP', opts, now, request,
                                  active=active, failure_delay=failure_delay)
                with store.connect() as db:
                    row = db.execute('SELECT outcome,due,items,started FROM polls WHERE source=? AND region=? '
                                     'ORDER BY started DESC,id DESC LIMIT 1', (source,'JP')).fetchone()
                    if row:
                        report.update(status=row[0], due=row[1], items=row[2])
                        if row[3] < now and not report['requested'] and not opts.x_archive:
                            report.update(status='cooldown', last_outcome=row[0])
                    else:
                        report.update(status='held')
            else:
                report.update(status='held')
        if enabled:
            refresh = interests(store, slot.start, clock(), enabled)
        report['hits'] = len(refresh)
        report['specials'] = len({title for _, _, title, _ in refresh if title})
    except (sqlite3.Error, OSError, ValueError) as exc:
        report.update(status='unavailable', error=type(exc).__name__)
    try:
        selected = plan(state, slot.start, mode, refresh=refresh)
        report.update(bank='ready', relaxed=len(selected.relaxed))
    except (sqlite3.Error, OSError) as exc:
        report.update(bank='local', bank_error=type(exc).__name__)
    return report
