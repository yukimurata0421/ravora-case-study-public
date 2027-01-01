"""Slot-owned trend collector and RAM-only idle selection."""
import json
import logging
import os
import re
import threading
import time
import unicodedata
from collections import deque
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from urllib.error import HTTPError

from ravora import news_evidence as news
from ravora import trend_round
from ravora import world_sources as sources
from ravora.chat.messages import Comment
from ravora.culture_evidence import CultureIndex
from ravora.database import Connection, Database
from ravora.fixture_evidence import (
    FIXTURE_TTL,
    FixtureIndex,
    fixture_request,
    matches_subject,
    trend_fixture,
)
from ravora.program.topic_text import (
    ANGLES as ANGLES,
)
from ravora.program.topic_text import (
    FOCUS as FOCUS,
)
from ravora.program.topic_text import (
    choices as choices,
)
from ravora.program.topic_text import (
    continuation_lines as continuation_lines,
)
from ravora.program.topic_text import (
    direction as direction,
)
from ravora.program.topic_text import (
    fixture_line as fixture_line,
)
from ravora.program.topic_text import (
    focuses as focuses,
)
from ravora.program.topic_text import (
    news_line as news_line,
)
from ravora.program.topic_text import (
    original as original,
)
from ravora.program.topic_text import (
    prompt_data as prompt_data,
)
from ravora.program.topic_text import (
    public_speech as public_speech,
)
from ravora.program.topic_text import (
    publication_line as publication_line,
)

# 既存の呼び出し元でも分割先と同じ定義を使う。
from ravora.program.topic_text import (
    reflections as reflections,
)
from ravora.program.topic_text import (
    reviewable as reviewable,
)
from ravora.public_privacy import contains_personal_details
from ravora.ray_character import CharacterOpening
from ravora.settings import read_env
from ravora.twitch_schedule import ARMS, DURATION, JST, PREPARE_SECONDS

LOG = logging.getLogger(__name__)
MIGRATIONS = Path(__file__).resolve().parent / 'migrations/world_topics'
X_MICROS = 10_000
MAX_SIGNAL_AGE = 4 * 3600
MAX_DETAIL_AGE = 6 * 3600
EXPLANATION_PHASES = frozenset(('text', 'quote', 'discussion', 'report', 'brief', 'clarification',
                                'drawn', 'unmoved', 'talk'))


@dataclass(frozen=True)
class TopicOpening(CharacterOpening):
    offer: object = None


@dataclass(frozen=True)
class Offer:
    revision: str
    message_id: str
    fact: sources.Fact
    expires: float
    rank: int
    previous: str = ''
    aired_perspective: str = ''
    aired_check: str = ''
    aired_language: str = ''

    @property
    def topic_key(self):
        return None if self.fact.kind == 'x_signal' else sources.topic_key(self.fact.title)


@dataclass(frozen=True)
class SignalReading(Offer):
    # Kept out of factual lookup, model inputs and semantic recall.
    label: str = field(default='', repr=False)
    poll: int = field(default=0, compare=False)
    observed: float = field(default=0, compare=False)
    members: tuple = field(default=(), repr=False)

    @property
    def poll_key(self):
        return f'x-poll-{self.poll}'


def spoken_topic_key(opening):
    article = getattr(opening, 'article_citation', {}) or {}
    offer = getattr(opening, 'offer', None)
    if article.get('kind') == 'signal' or getattr(opening, 'stance', '') == 'signal':
        return None
    if article:
        if 'topic_key' in article:
            return article['topic_key']
        return sources.topic_key(article.get('trend') or article.get('url'))
    return offer.topic_key if offer else None


def recorded_trend_feature(article, opts):
    discovery = article.get('discovery')
    observation = article.get('trend_observation')
    if observation:
        from ravora.japanese_trend_program import dated, observation_matches
        try:
            source = observation['source']
            if discovery == 'yahoo_jp_news':
                from ravora.japanese_news_desk import REPORT, publisher_link
                url = article.get('url') or ''
                route = (article.get('retrieval') or {}).get('route')
                if (not article.get('trend') or url not in (article.get('related_links') or ())
                        or route not in ('yahoo_search', 'publisher_fallback')
                        or not (REPORT.fullmatch(url) or route == 'publisher_fallback' and publisher_link(url))):
                    return False
                # The desk retains the article's retrieval channel. The trend's
                # observation supplies its own source, timestamp and rank.
                discovery = 'google_trends' if source == 'google' else 'x_jp'
            return (opts.language == 'ja' and opts.google_region == opts.x_region == 'JP'
                    and bool(dated(observation['at']))
                    and observation_matches(source, observation.get('rank'), discovery))
        except (AttributeError, KeyError, TypeError, ValueError):
            return False
    if discovery == 'yahoo_jp_news':
        from ravora.japanese_news_desk import PICKUP, REPORT
        refs = article.get('article_references') or ()
        return (opts.language == 'ja' and opts.google_region == 'JP' and bool(REPORT.fullmatch(article.get('url') or ''))
                and len(refs) == 1 and isinstance(refs[0],str) and bool(PICKUP.fullmatch(refs[0])))
    if discovery == 'google_trends':
        source, region = 'google', opts.google_region
    elif discovery == 'x_' + opts.x_region.lower():
        source, region = 'x', opts.x_region
    else:
        return False
    if article.get(source+'_region') != region or (opts.english_x_features and region != 'US'):
        return False
    poll_id, ranks = article.get(source+'_poll'), article.get(source+'_ranks')
    return (type(poll_id) is int and poll_id > 0 and isinstance(ranks, (tuple, list)) and bool(ranks)
            and all(type(rank) is int and 1 <= rank <= 50 for rank in ranks))


def spoken_phase(opening):
    article = getattr(opening, 'article_citation', {}) or {}
    return article.get('kind') or getattr(opening, 'stance', '') or 'talk'


@dataclass(frozen=True)
class Options:
    language: str
    google_region: str
    x_region: str
    budget: int
    token: str = field(repr=False)
    round_size: int = 0
    read_unverified_names: bool = False
    article_reading: bool = False
    google_news_rss: bool = False
    monthly_budgets: tuple = ()
    slot_topic_goal: int = 10
    in_depth_en: bool = False
    x_archive: str = ""

    @property
    def in_depth(self):
        return self.article_reading and (self.language == 'ja' or self.language == 'en' and self.in_depth_en)

    @property
    def english_x_features(self):
        return self.language == 'en' and self.in_depth

    def budget_for(self, month):
        return dict(self.monthly_budgets).get(month, self.budget)


def options(config, slot, env_file):
    if config.get('enabled') is not True or datetime.fromtimestamp(slot.start,JST).hour not in config.get('hours_jst', ARMS.values()):
        return None
    lang = slot.language
    region = config.get(lang+'_region', {'ja':'JP','en':'US'}[lang])
    x_region = config.get(lang+'_x_region', region)
    budget = config.get('x_monthly_cents', 0)
    monthly = config.get('x_monthly_cents_by_month', {})
    if not isinstance(monthly, dict) or any(not isinstance(m, str) or not re.fullmatch(r'[0-9]{4}-(?:0[1-9]|1[0-2])', m)
                                            or type(cents) is not int or cents < 0 for m, cents in monthly.items()):
        raise ValueError('topic_configuration')
    if region not in ('JP','US') or x_region not in sources.WOEID or type(budget) is not int or budget < 0:
        raise ValueError('topic_configuration')
    token = os.environ.get('X_BEARER_TOKEN') or read_env(env_file).get('X_BEARER_TOKEN','')
    size = config.get('x_round_size',0)
    if type(size) is not int or size not in (0,8,9,10):
        raise ValueError('topic_round_size')
    read_names = config.get('read_unverified_names',False)
    if type(read_names) is not bool:
        raise ValueError('topic_read_unverified_names')
    read_articles = config.get('article_reading', False)
    if type(read_articles) is not bool:
        raise ValueError('topic_article_reading')
    goal = config.get('slot_topic_goal', 10)
    if type(goal) is not int or not 1 <= goal <= 100:
        raise ValueError('slot_topic_goal')
    english_depth = config.get('in_depth_en', False)
    if type(english_depth) is not bool:
        raise ValueError('topic_in_depth_en')
    archive = config.get('ja_x_archive', '') if lang == 'ja' and x_region == 'JP' else ''
    if not isinstance(archive, str) or archive and not Path(archive).is_absolute():
        raise ValueError('topic_ja_x_archive')
    return Options(lang, region, x_region, budget*10_000, token,size,read_names,read_articles,config.get('google_news_rss') is True,
                   tuple((m, cents * 10_000) for m, cents in monthly.items()), goal, english_depth, archive)


def month_of(now):
    return datetime.fromtimestamp(now, JST).strftime('%Y-%m')


def reserve(db, slot, source, region, opts, now):
    """Reserve every attempted paid request before I/O, even after timeout or process loss."""
    db.execute('BEGIN IMMEDIATE')
    row = db.execute('SELECT due,outcome FROM polls WHERE source=? AND region=? ORDER BY started DESC,id DESC LIMIT 1',
                     (source,region)).fetchone()
    waiting = row is not None and now < row[0]
    if waiting and (source != 'x' or row[1] != 'budget'):
        return None
    month = month_of(now)
    outcome, cost = 'pending', 0
    interval = 1200 if source == 'google' else 3600
    if source == 'x':
        if not slot - PREPARE_SECONDS <= now < slot + DURATION - PREPARE_SECONDS:
            return None
        if opts.x_archive:
            if db.execute("SELECT 1 FROM polls WHERE source=? AND region=? AND slot=? AND outcome='ok' LIMIT 1",
                          (source,region,slot)).fetchone():
                return None
        else:
            cost = X_MICROS
            used = db.execute('SELECT COALESCE(SUM(reserved),0) FROM polls WHERE month=?', (month,)).fetchone()[0]
            if not opts.token:
                outcome, cost = 'no_credentials', 0
            elif used+cost > opts.budget_for(month):
                outcome, cost = 'budget', 0
            if waiting:
                # A local budget denial sent no HTTP request. A newly funded month
                # may proceed only when every earlier non-budget cooldown has elapsed.
                if outcome != 'pending' or db.execute(
                        "SELECT 1 FROM polls WHERE source=? AND region=? AND outcome!='budget' AND due>? LIMIT 1",
                        (source, region, now)).fetchone():
                    return None
    row = db.execute('INSERT INTO polls(slot,source,region,started,due,month,reserved,outcome) VALUES(?,?,?,?,?,?,?,?) RETURNING id',
                     (slot,source,region,now,now+interval,month,cost,outcome)).fetchone()
    return row[0] if outcome == 'pending' else None


def archived_rankings(directory, slot, region, now):
    program = datetime.fromtimestamp(slot, JST)
    path = Path(directory)/(program.strftime('%Y-%m-%d')+'T18.json')
    snapshot = json.loads(path.read_bytes())
    observed = datetime.fromisoformat(snapshot['observed_at'])
    age = slot-observed.timestamp()
    if (snapshot.get('source') != 'x_api' or snapshot.get('region') != region
            or snapshot.get('woeid') != sources.WOEID[region] or not 0 < age <= 600
            or observed.timestamp() > now):
        raise ValueError('x_archive_wrong_slot')
    trends = snapshot['trends']
    if not trends or len(trends) > 10:
        raise ValueError('x_archive_invalid_list')
    rows = sources.x_trends(json.dumps({'data':[{'trend_name':t['trend'],'tweet_count':t['volume']} for t in trends]}))
    if len(rows)!=len(trends) or any(row.rank!=trend['rank'] for row,trend in zip(rows,trends)):
        raise ValueError('x_archive_invalid_rank')
    return rows,observed.timestamp()


def poll(store, slot, source, region, opts, now, get, *, active=None, failure_delay=None):
    with store.connect() as db:
        ticket = reserve(db,slot,source,region,opts,now)
    if ticket is None:
        return
    if active and not active():
        with store.connect() as db:
            db.execute("UPDATE polls SET outcome='cancelled_before_send',reserved=0 WHERE id=?",(ticket,))
        return
    archived = source == 'x' and bool(opts.x_archive)
    try:
        if archived:
            rows, observed = archived_rankings(opts.x_archive, slot, region, now)
        else:
            rows, observed = sources.discover(source, region, opts.token, get), now
    except Exception as exc:
        outcome = f'http_{exc.code}' if isinstance(exc, HTTPError) else type(exc).__name__
        due = now + (60 if archived else 180 if source == 'google' else 3600)
        if failure_delay:
            due = max(due, now + failure_delay(store, source, region, exc))
        if isinstance(exc, HTTPError):
            headers = exc.headers or {}
            retry = (headers.get('Retry-After') or '').strip()
            if source == 'x' and exc.code == 429:
                reset = (headers.get('x-rate-limit-reset') or headers.get('X-Rate-Limit-Reset') or '').strip()
                if re.fullmatch('[0-9]{1,11}', reset):
                    due = max(due, int(reset))
            if retry.isascii() and retry.isdecimal():
                # Limit integer conversion even on malformed, very long headers.
                delay = (retry.lstrip('0') or '0')[:12]
                due = max(due, now + min(int(delay), 253402300799))
            elif retry:
                from email.utils import parsedate_to_datetime
                try:
                    due = max(due, parsedate_to_datetime(retry).timestamp())
                except (OSError, TypeError, ValueError, OverflowError):
                    pass
            exc.close()
        with store.connect() as db:
            db.execute('UPDATE polls SET outcome=?,due=? WHERE id=?',(outcome,due,ticket))
        return
    with store.connect() as db:
        duplicates = 0
        for r in rows:
            k = sources.key(r.name)
            prior = db.execute('SELECT 1 FROM signals s JOIN polls p ON p.id=s.poll WHERE s.term=? '
                               'AND p.source=? AND p.region=? LIMIT 1',(k,source,region)).fetchone()
            duplicates += int(bool(prior))
            db.execute('INSERT INTO signals VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(poll,term) DO UPDATE SET safety_hold=MAX(signals.safety_hold,excluded.safety_hold)',
                       (ticket,k,r.name,r.rank,r.volume,r.published,json.dumps(r.links),int(r.safety_hold)))
        db.execute("UPDATE polls SET outcome='ok',items=?,duplicates=?,started=? WHERE id=?",(len(rows),duplicates,observed,ticket))


def fact_revision(fact, language):
    fields = [fact.entity, fact.kind, fact.detail, language]
    if fact.kind in news.KINDS:
        fields.extend((fact.title, fact.participants, fact.streak))
        if fact.kind not in ('basketball_box','film_theme','draft_pick'):
            fields.append(fact.citation)
    if any((fact.composer, fact.release_plan, fact.final_scores, fact.period_scores)):
        fields.extend((fact.composer, fact.release_plan, fact.final_scores, fact.period_scores))
    if fact.written_for_film:
        fields.append('written_for_film')
    if fact.stat:
        fields.extend((fact.stat,fact.stat_value,fact.upstream))
    if fact.schedule_times or fact.home_ground:
        fields.extend((fact.schedule_times,fact.home_ground))
    if fact.observations:
        fields.append(fact.observations)
    if fact.history_source:
        fields.extend((fact.past_season,fact.past_results,fact.history_source))
    if fact.formats:
        fields.append(fact.formats)
    return sha256(json.dumps(fields, ensure_ascii=False).encode()).hexdigest()


def unique_news(offers):
    offers = tuple(offers)
    if len(offers)==1:
        return offers[0]
    results = [o for o in offers if o.fact.kind=='race_result']
    if len(results)==1 and all(o is results[0] or (o.fact.kind=='race_card' and
            (o.fact.title,o.fact.detail)==(results[0].fact.title,results[0].fact.detail)) for o in offers):
        return results[0]
    recent = [o for o in offers if o.fact.kind=='basketball_box']
    if len(recent)==1:
        record = recent[0].fact
        if all(o is recent[0] or (o.fact.kind=='draft_pick' and o.fact.title==record.title and
                                  o.fact.participants[0]==record.participants[0]) for o in offers):
            return recent[0]
    return None


class WorldTopics:
    def __init__(self, path, studio, session, slot, opts, *, get=sources.fetch, clock=time.time, program_stop=None, preroll=False):
        self.path, self.studio, self.session = path, studio, session
        self.slot, self.opts, self.get, self.clock = slot, opts, get, clock
        self.stop = threading.Event()
        self.program_stop = program_stop
        self.opens_at = slot.start - PREPARE_SECONDS if preroll else slot.start
        self.snapshot = ()
        self.signal_readings = {}
        self.round_candidates = ()
        self.round_matches = ()  # poll, source rank, and independently matched revision (if any)
        self.round_context = set()
        self.round_sources = {}
        from ravora.article_reading import ArticleLibrary
        self.article_library = ArticleLibrary()
        from ravora.english_trend_features import Index
        self.japanese_announcements = None
        self.japanese_primary = None
        self.english_index = Index()
        self.english_google_index = Index()
        self.x_feature_decisions = {}
        self.japanese_news_desk = None
        self.news_checked_at = None
        self.news_reports = {}
        self.x_feature_poll = None
        self.articles = ()
        self.japanese_program = None
        self.trend_program = False
        self.news_rss_signals = ()
        self.news_rss_due = 0
        self.news_rss_outcome = None
        self.unavailable_readings = frozenset()
        self.explained_topics = frozenset()
        self.feature_units = {}
        self.heard_feature_sentences = set()
        self.finished_briefs = set()
        self.completed_topics = frozenset()
        self.news = news.NewsIndex(get)
        self.wikidata = sources.WikidataReader()
        self.culture = CultureIndex(get, self.wikidata)
        self.news_dialogue = {}
        self.fixtures = FixtureIndex(get)
        self.conversation_fixtures = {}
        self.valid_revisions = frozenset()
        self.aired = deque(maxlen=4)
        self.taken = set()  # Only the serialized studio admission path mutates this set.
        self.state = 'starting'
        self.source_health = {}
        self.thread = threading.Thread(target=self.run, name='ray-world-topics', daemon=True)

    def close(self):
        self.stop.set()
        self.thread.join(.1)
        if binder := getattr(self, 'voice_thread', None):
            binder.join(35)

    def active(self):
        return (not self.stop.is_set() and not (self.program_stop and self.program_stop.is_set())
                and self.opens_at <= self.clock() < self.slot.end)

    def load_japanese_program(self):
        if (getattr(self,'japanese_program',None) is not None or not self.opts.in_depth or
                self.opts.language != 'ja' or self.opts.x_region != 'JP' or
                datetime.fromtimestamp(self.slot.start,JST).hour != 19):
            return
        plan_path = self.path.parent/'ja-programs'/f'{int(self.slot.start)}.json'
        try:
            plan = json.loads(plan_path.read_text())
            if plan.get('replay') is not False or plan.get('generated_at',float('inf')) >= self.slot.start:
                return
            from ravora.japanese_program import readings
            from ravora.japanese_trend_program import SCHEMA as TREND_SCHEMA
            self.japanese_program = readings(plan,self.slot.start)
            self.trend_program = plan['schema'] == TREND_SCHEMA
            self.articles = tuple(a for a, _ in self.japanese_program.values())
        except FileNotFoundError:
            return
        except (OSError, TypeError, KeyError, ValueError, AttributeError) as exc:
            LOG.warning('Japanese programme held: %s', type(exc).__name__)

    def needs_topics(self):
        if getattr(self,'japanese_program',None) is not None and not getattr(self,'trend_program',False):
            return any(key not in self.completed_topics and key not in self.finished_briefs for key in self.japanese_program)
        return (self.opts.article_reading or self.opts.round_size > 0) and len(self.completed_topics) < self.opts.slot_topic_goal

    def _remember_report(self, subject, article, speech):
        if self.opts.language != 'ja' or not speech:
            return
        from ravora.program.event_match import report_line
        if report_line(article.get('check') or ''):
            title, reports = self.news_reports.get(subject, (article.get('title') or '', ()))
            if len(reports) < 6:
                self.news_reports[subject] = title, (*reports, speech)

    def acknowledge_topic(self, opening, complete, *, samples=0, rate=48000):
        subject = spoken_topic_key(opening)
        if not subject:
            return False
        if self.opts.in_depth:
            article = getattr(opening, 'article_citation', {}) or {}
            if (subject in self.completed_topics or spoken_phase(opening) != 'discussion'
                    or not article.get('in_depth') or not article.get('unit_key')
                    or not recorded_trend_feature(article, self.opts)
                    or samples <= 0 or rate <= 0):
                return False
            units = self.feature_units.setdefault(subject, {})
            if article['unit_key'] not in units:
                self._remember_report(subject, article, ''.join(getattr(opening, 'lines', ())))
            units.setdefault(article['unit_key'],samples/rate)
            if article.get('brief'):
                if complete and article.get('brief_end'):
                    self.finished_briefs.add(subject)
                self.explained_topics |= {subject}
                return False
            if complete:
                from ravora.article_reading import (
                    FEATURE_MAX_SECONDS,
                    FEATURE_MIN_SECONDS,
                )
                complete = FEATURE_MIN_SECONDS <= sum(units.values()) <= self.feature_limit(subject, FEATURE_MAX_SECONDS)
        if spoken_phase(opening) in EXPLANATION_PHASES:
            self.explained_topics |= {subject}
        if complete and subject in self.explained_topics:
            self.completed_topics |= {subject}
            return True
        return False

    def feature_limit(self, subject, default):
        planned = (getattr(self,'japanese_program',None) or {}).get(subject)
        return planned[0].planned_minutes*60 if planned else default

    def restore_completed_topics(self, sessions):
        from ravora.article_reading import recorded_topic_key
        with Connection(self.studio.path, readonly=True) as db:
            rows = db.execute("""SELECT u.topic_key,u.phase,u.completed,
                json_extract(t.metrics,'$.conversation_series.article.topic_key'),
                json_extract(t.metrics,'$.conversation_series.article.url'),
                json_extract(t.metrics,'$.conversation_series.article.title'),
                json_extract(t.metrics,'$.conversation_series.article.in_depth'),
                json_extract(t.metrics,'$.conversation_series.article.unit_key'),u.clip_samples,s.sample_rate,t.reply,
                json_extract(t.metrics,'$.conversation_series.article')
                FROM studio_program_units u JOIN studio_sessions s USING(session)
                JOIN studio_inputs i USING(turn_id,session)
                LEFT JOIN conversation_turns t ON t.turn_id=u.turn_id
                WHERE u.session IN (SELECT value FROM json_each(?)) AND u.topic_key IS NOT NULL
                AND u.phase!='signal' AND u.clip_samples>0 AND i.status='played'
                ORDER BY i.played_at""",
                (json.dumps(sessions),))
            explained, completed = set(), set()
            for stored, phase, done, current_key, url, title, deep, unit, samples, rate, reply, raw_article in rows:
                provenance = json.loads(raw_article) if raw_article else {}
                if self.opts.in_depth and not recorded_trend_feature(provenance, self.opts):
                    continue
                subject = recorded_topic_key(stored,current_key,url,title,us_feature=self.opts.english_x_features)
                if self.opts.in_depth:
                    if phase != 'discussion' or not deep or not unit or not rate:
                        continue
                    units = self.feature_units.setdefault(subject,{})
                    if unit not in units:
                        self._remember_report(subject, provenance, reply)
                    units.setdefault(unit,samples/rate)
                    if provenance.get('brief_played'):
                        self.finished_briefs.add(subject)
                    if reply:
                        from ravora.article_reading import feature_sentences
                        self.heard_feature_sentences.update(feature_sentences(reply,self.opts.language))
                if phase in EXPLANATION_PHASES:
                    explained.add(subject)
                if done:
                    completed.add(subject)
            if self.opts.in_depth:
                from ravora.article_reading import (
                    FEATURE_MAX_SECONDS,
                    FEATURE_MIN_SECONDS,
                )
                completed = {k for k in completed if FEATURE_MIN_SECONDS <= sum(self.feature_units[k].values()) <= self.feature_limit(k, FEATURE_MAX_SECONDS)}
            self.explained_topics |= explained
            self.completed_topics |= completed & explained

    def run(self):
        try:
            self.store = Database(self.path, migrations=MIGRATIONS)
            with self.store.connect() as db:
                db.execute('INSERT OR IGNORE INTO sessions(session,slot,language,region,budget) VALUES(?,?,?,?,?)',
                           (self.session,self.slot.start,self.opts.language,self.opts.google_region,
                            self.opts.budget_for(month_of(self.slot.start))))
                db.execute('INSERT OR IGNORE INTO slot_goals VALUES(?,?)', (self.slot.start,self.opts.slot_topic_goal))
                goal, = db.execute('SELECT goal FROM slot_goals WHERE slot=?',(self.slot.start,)).fetchone()
                self.opts = replace(self.opts, slot_topic_goal=goal)
                sessions = [row[0] for row in db.execute('SELECT session FROM sessions WHERE slot=? AND language=?',
                            (self.slot.start, self.opts.language))]
                # Only observations and negative lookup caches expire. Costs and on-air receipts survive.
                cutoff = self.clock()-86400
                db.execute("""DELETE FROM signals WHERE poll IN (SELECT id FROM polls WHERE started<?
                    AND (source!='x' OR region!='JP' OR started<?))""",(cutoff,self.clock()-72*3600))
                db.execute('DELETE FROM details WHERE checked<?',(cutoff,))
            self.load_japanese_program()
            self.restore_completed_topics(sessions)
            if self.active():
                self.publish_cached(research=False)
            while self.active():
                try:
                    self.refresh()
                    self.state = 'ready' if self.snapshot or self.signal_readings or self.articles else 'no_eligible_topic'
                except Exception as exc:
                    self.state = type(exc).__name__
                    LOG.warning('world topics degraded: %s', self.state)
                self.stop.wait(30)
        except Exception as exc:
            self.state = type(exc).__name__
            LOG.warning('world topics unavailable: %s', self.state)

    def observations(self, db, now):
        # An old RSS publication cannot become current by fetching it again.
        return db.execute("""SELECT s.term,s.name,p.source,s.rank,p.started,s.published,p.id,s.safety_hold,s.links FROM signals s
          JOIN polls p ON p.id=s.poll WHERE p.started BETWEEN ? AND ? AND p.outcome='ok'
          AND (?=0 OR p.slot=?)
          AND ((p.source='google' AND p.region=? AND s.published BETWEEN ? AND ?)
            OR (p.source='x' AND p.region=?)) ORDER BY p.started DESC,s.rank""",
          (now-MAX_SIGNAL_AGE,now,self.opts.article_reading,self.slot.start,self.opts.google_region,now-MAX_SIGNAL_AGE,now,self.opts.x_region)).fetchall()

    def refresh(self):
        for source,region in [('google',self.opts.google_region),('x',self.opts.x_region)]:
            if not self.active():
                return
            poll(self.store,self.slot.start,source,region,self.opts,self.clock(),self.get,active=self.active)
        self.publish_cached(research=True)

    def news_matches(self, grouped, held, now, research):
        regions = {'google': self.opts.google_region, 'x': self.opts.x_region}
        contexts = {region:{news.form(term) for term,signals in grouped.items()
                            if any(regions[src] == region for src in signals)} for region in set(regions.values())}
        matches = {}
        dialogue = {}
        for region, context in contexts.items():
            if research and self.active():
                self.news.refresh(region, now)
            if region in self.news.cache:
                expires, _, status = self.news.cache[region]
                self.source_health['evidence_'+region] = {'outcome':status, 'next_due':expires}
            indexed = [(r,expires) for r in self.news.records(region, now)]
            for (area,provider),(due,records,status) in self.news.extra.items():
                if area != region:
                    continue
                self.source_health[provider+'_'+area] = {'outcome':status,'next_due':due}
                indexed.extend((r,due) for r in records if now < min(r.valid_until,due))
            records = self.culture.records(region,self.opts.language,
                                          (t for t,v in grouped.items() if any(regions[k]==region for k in v)),
                                          now,research and self.active())
            if region in self.culture.catalog:
                due, _, health = self.culture.catalog[region]
                self.source_health['culture_'+region] = {'outcome':health,'next_due':due}
            indexed.extend((r,r.valid_until) for r in records)
            edition = self.round_candidates[0] if self.round_candidates and region == self.opts.x_region else None
            if not edition and region == 'JP' and self.opts.in_depth:
                edition = next((v['google'] for v in grouped.values() if 'google' in v and self.opts.google_region == region), None)
            if edition and context:
                day = datetime.fromtimestamp(edition[2],JST).date()
                feeds = {'ntv':lambda:trend_round.ntv(self.get,day,context,now),
                         'tv_asahi':lambda:trend_round.series_announcements(self.get,day,context,now),
                         'jra_card':lambda:trend_round.graded_courses(self.get,day,context,now),
                         'radiko':lambda:trend_round.station_listings(self.get,day,context,now),
                         'jolf':lambda:trend_round.radio(self.get,day,context,now)} if region=='JP' else {
                    'big_ten':lambda:trend_round.championships(self.get,self.round_context,now),
                    'clubs':lambda:trend_round.football(self.get,self.fixtures.read('eng',now),context,self.round_context,now)}
                for name, load in feeds.items():
                    marker = (name,edition[-1],frozenset(context))
                    cached = self.round_sources.get(name)
                    if research and self.active() and (not cached or cached[0]!=marker or now>=cached[1]):
                        try:
                            cached = marker, now+1200, load(), 'ok'
                        except Exception as exc:
                            cached = marker, now+180, (), type(exc).__name__
                        self.round_sources[name] = cached
                    if cached and cached[0]==marker and now<cached[1]:
                        self.source_health[name] = {'outcome':cached[3]}
                        indexed.extend((r,r.valid_until) for r in cached[2])
            for record, deadline in indexed:
                if any(record.mentions(term) for term in held):
                    continue
                fact = record.fact
                revision = fact_revision(fact,self.opts.language)
                offer = Offer(revision,'news-'+revision,fact,min(deadline,record.valid_until,self.slot.end),1)
                dialogue[revision] = (record, offer)
                for term, signals in grouped.items():
                    if any(regions[source] == region for source in signals) and record.matches(term,context):
                        matches.setdefault(term,{})[revision] = offer
        self.news_dialogue = dialogue
        result = {}
        for term, offers in matches.items():
            records = list(offers.values())
            if self.opts.round_size or self.opts.in_depth and self.opts.language == 'ja':
                # Present a dated listing as a namesake on the schedule, not as an explanation
                # of the trend or a claim about another work (e.g. a book of the same name).
                listings = [o for o in records if o.fact.kind=='broadcast_listing']
                if len(listings)==1 and all(o is listings[0] or (o.fact.kind=='wikidata_background'
                        and o.fact.title==listings[0].fact.title) for o in records):
                    records = listings
            if chosen := unique_news(records):
                result[term] = chosen.fact
        return result

    def google_news_articles(self, grouped, held, now):
        from ravora.news_followup import verified_articles
        region = self.opts.google_region
        terms = {term:(row[0], min(self.slot.end, (row[3] if row[3] is not None else row[2])+MAX_SIGNAL_AGE))
                 for term, by_source in grouped.items()
                 if (row := by_source.get('google') or (by_source.get('x') if self.opts.x_region == region else None))}
        if now >= self.news_rss_due:
            with self.store.connect() as db:
                ticket = db.execute("""INSERT INTO polls(slot,source,region,started,due,month,reserved,outcome)
                    VALUES(?,'google_news',?,?,?,?,0,'pending') RETURNING id""",
                    (self.slot.start,region,now,now+1200,month_of(now))).fetchone()[0]
            try:
                self.news_rss_signals = sources.news_rss_signals(region, terms, self.get, now)
                self.news_rss_outcome = 'ok'
            except (OSError, ValueError, sources.HTTPException, sources.ET.ParseError) as exc:
                self.news_rss_signals = ()
                self.news_rss_outcome = type(exc).__name__
            self.news_rss_due = now + (1200 if self.news_rss_outcome == 'ok' else 180)
            with self.store.connect() as db:
                db.execute('UPDATE polls SET outcome=?,items=?,due=? WHERE id=?',
                           (self.news_rss_outcome,len(self.news_rss_signals),self.news_rss_due,ticket))
        self.source_health['google_news'] = dict(outcome=self.news_rss_outcome, next_due=self.news_rss_due)
        signals = [s for s in self.news_rss_signals if sources.key(s[0]) in terms and s[2] > now]
        articles = list(self.article_library.find(self.opts.language, signals, self.get, now, discovery='google_news',
                                                 current_only=self.opts.in_depth))
        if self.opts.in_depth:
            # Current publisher records are matched and bound to polls in japanese_articles.
            return articles
        self.news.refresh(region, now)
        records = list(self.news.records(region, now))
        due, listings, _ = self.news.extra.get((region, 'tvmaze'), (0, (), ''))
        if due > now:
            records.extend(listings)
        current = {}
        for record in records:
            fact = record.fact
            if (record.valid_until <= now or fact.kind not in ('tv_listing', 'race_result', 'reported_preview', 'rematch_preview')
                    or not record.matches(fact.title) or any(record.mentions(name) for name in held)):
                continue
            term = sources.key(fact.title)
            current.setdefault(term, {})[fact.citation] = record

        for name, links, expiry in signals:
            editions = current.get(sources.key(name), {})
            if len(editions) != 1:
                continue
            record, = editions.values()
            fact = record.fact
            rev = fact_revision(fact,self.opts.language)
            offer = Offer(rev,'news-'+rev,fact,min(expiry,record.valid_until,self.slot.end),1)
            for article in verified_articles((offer,),articles,now,self.opts.language):
                articles.append(replace(article, edition=replace(article.edition,date=fact.detail),
                    trend=name, links=links, discovery='google_news', source_revision=rev,
                    sentences=(news_line(fact,self.opts.language),), origin='bulletin'))
        return articles

    def publish_cached(self, *, research):
        self.load_japanese_program()
        now = self.clock()
        with self.store.connect() as db:
            self.source_health = {source:dict(zip(('outcome','started','next_due'),row)) for source,region in
                [('google',self.opts.google_region),('x',self.opts.x_region)]
                if (row := db.execute('SELECT outcome,started,due FROM polls WHERE source=? AND region=? '
                                      'ORDER BY started DESC,id DESC LIMIT 1',(source,region)).fetchone())}
            latest_google = db.execute("SELECT id FROM polls WHERE source='google' AND region=? AND slot=? AND outcome='ok' "
                                       "AND started<=? ORDER BY started DESC,id DESC LIMIT 1",
                                       (self.opts.google_region,self.slot.start,now)).fetchone() if self.opts.article_reading else None
            latest_x = db.execute("SELECT id FROM polls WHERE source='x' AND region=? AND outcome='ok' "
                                  "AND (?=0 OR slot=?) AND started BETWEEN ? AND ? ORDER BY started DESC,id DESC LIMIT 1",
                                  (self.opts.x_region,self.opts.article_reading,self.slot.start,now-MAX_SIGNAL_AGE,now)
                                  ).fetchone() if self.opts.round_size or self.opts.article_reading else None
            grouped = {}
            held = set()
            links = {}
            for term,name,src,rank,seen,pub,ticket,safety_hold,refs in self.observations(db,now):
                if src == 'google':
                    links.setdefault(term, json.loads(refs))
                if safety_hold or sources.SENSITIVE_EVENT.search(name):
                    held.add(term)
                if self.opts.article_reading and src=='google' and latest_google != (ticket,):
                    continue
                if (self.opts.round_size or self.opts.article_reading) and src=='x' and latest_x != (ticket,):
                    continue
                item = grouped.setdefault(term,{})
                item.setdefault(src,(name,rank,seen,pub,ticket))
            details = dict((term,(attempted,checked,fact)) for term,attempted,checked,fact in db.execute(
                'SELECT term,attempted,checked,fact FROM details WHERE language=?',(self.opts.language,)))
        # A second spelling or a second discovery source cannot clear an observed veto.
        def family(term):
            return sources.PROJECT_KEYS.get(term) or sources.ENTITIES.get(term) or term
        vetoes = {family(term) for term in held}
        if getattr(self,'japanese_program',None) is not None:
            planned = tuple(a for a, _ in self.japanese_program.values()
                            if all(family(sources.key(n)) not in vetoes for n in a.event_terms))
            if not getattr(self,'trend_program',False) or any(
                    a.topic_key not in self.completed_topics and a.topic_key not in self.finished_briefs
                    and a.edition.url not in self.unavailable_readings for a in planned):
                self.articles = planned
                return
        us_rows = sorted((v['x'] for v in grouped.values() if 'x' in v),key=lambda r:r[1]) if (
            self.opts.english_x_features and self.opts.x_region=='US') else []
        google_rows = sorted((v['google'] for k,v in grouped.items() if 'google' in v
                              and latest_google == (v['google'][4],) and family(k) not in vetoes),
                             key=lambda row:row[1])
        if self.opts.english_x_features:
            grouped = {k:v for k,v in grouped.items() if self.opts.x_region=='US' and 'x' in v}
            held.update(key for key in grouped if family(key) in vetoes)
            self.round_candidates = ()
        grouped = {k:v for k,v in grouped.items() if family(k) not in vetoes}
        articles = self.articles
        if self.opts.article_reading and research and not self.opts.english_x_features:
            signals = [(row[0], links.get(term, ()), min(row[3]+MAX_SIGNAL_AGE,self.slot.end))
                       for term, sources_by_name in grouped.items() if (row := sources_by_name.get('google'))
                       and latest_google == (row[4],)]
            originals = self.article_library.find(self.opts.language, signals, self.get, now, discovery='google_trends',
                                                  current_only=self.opts.in_depth)
            if self.opts.google_news_rss and (grouped or not self.opts.in_depth):
                seen = {a.edition.url for a in originals}
                additions = self.google_news_articles(grouped, held, now)
                originals = (*originals, *(a for a in additions if a.edition.url not in seen))
            articles = originals
        # The X shortlist controls the rundown. A separately observed Google name
        # can still route a candidate to the existing background/fixture resolver.
        google_names = {k:v['google'][0] for k,v in grouped.items() if 'google' in v
                        and (not self.opts.round_size or self.opts.google_region==self.opts.x_region)}
        if self.opts.round_size:
            size = 50 if self.opts.in_depth else self.opts.round_size
            shortlist, self.round_context = trend_round.shortlist(grouped,size)
            self.round_candidates = tuple(v['x'] for v in shortlist.values())[:self.opts.round_size]
            if self.opts.in_depth and self.opts.language == 'ja':
                for term, signals in grouped.items():
                    row = signals.get('google')
                    if row and latest_google == (row[4],):
                        shortlist.setdefault(term, {})['google'] = row
            grouped = shortlist
        matches = self.news_matches(grouped, held, now, research) if grouped or not self.opts.in_depth else {}
        leagues = {}
        if research and self.active() and self.opts.x_region in ('JP','US') and any('x' in v for v in grouped.values()):
            league = 'jp' if self.opts.x_region=='JP' else 'eng'
            try:
                leagues[league] = self.fixtures.read(league,now)
            except Exception:
                leagues[league] = None
        regional = leagues.get('jp' if self.opts.x_region=='JP' else 'eng', ())
        if regional:
            for term, signals in grouped.items():
                if term not in matches and 'x' in signals:
                    fact = trend_fixture(regional,term)
                    if fact and not any(matches_subject(fact,h) for h in held):
                        matches[term] = fact
        # A cached miss must not hide a new publication. Withdraw a superseded
        # result even when a different spelling still has an old SQLite row.
        for term, (_, _, cached) in list(details.items()):
            if cached and json.loads(cached).get('kind') in news.KINDS and term not in matches:
                del details[term]
        if matches:
            with self.store.connect() as db:
                for term, fact in matches.items():
                    encoded = json.dumps(asdict(fact),ensure_ascii=False)
                    old = details.get(term)
                    if not old or old[2] != encoded or now-old[1] >= news.TTL:
                        db.execute('INSERT OR REPLACE INTO details VALUES(?,?,?,?,?,?)',
                                   (self.opts.language,term,now,now,'verified',encoded))
                        details[term] = now,now,encoded
        # At most three lookups per pass. Negative caching lets lower ranked candidates advance.
        pending = []
        for term in grouped:
            attempted, _, cached = details.get(term, (0,0,None))
            interval = 3600 if cached else 1800
            if cached and json.loads(cached).get('kind') == 'fixture_schedule':
                interval = FIXTURE_TTL
            if now-attempted >= interval:
                pending.append((attempted, min(v[1] for v in grouped[term].values()), term))
        # Refresh each relevant calendar once, including after a process restart when
        # all trend-specific details are already cached. Viewer questions use RAM only.
        route = {}
        if research:
            for term, signals in grouped.items():
                google_name = google_names.get(term)
                league = fixture_request(google_name, links.get(term, ())) if google_name else None
                if not league:
                    continue
                route[term] = league
                if league not in leagues:
                    if not self.active():
                        return
                    try:
                        leagues[league] = self.fixtures.read(league, now)
                    except Exception:
                        leagues[league] = None
        for _, _, term in sorted(pending)[:3] if research else ():
            if not self.active():
                return
            signals = grouped[term]
            name = next(iter(signals.values()))[0]
            try:
                fact = None
                google_name = google_names.get(term)
                league = route.get(term)
                lookup_failed = league is not None and leagues[league] is None
                if league:
                    fixtures = [f for f in leagues[league] or () if matches_subject(f, term)]
                    if len(fixtures) == 1:
                        fact = fixtures[0]
                if not fact:
                    fact = sources.resolve(name,self.opts.language,google_name,self.get,links=links.get(term, ()),now=now,reader=self.wikidata)
                outcome = 'verified' if fact else 'abstained'
                checked, encoded = now, json.dumps(asdict(fact),ensure_ascii=False) if fact else None
                if lookup_failed and not fact:
                    outcome = 'fixture_source_unavailable'
                    _, checked, encoded = details.get(term,(0,now,None))
            except Exception as exc:
                outcome = type(exc).__name__
                _, checked, encoded = details.get(term,(0,now,None))
            with self.store.connect() as db:
                db.execute('INSERT OR REPLACE INTO details VALUES(?,?,?,?,?,?)',
                           (self.opts.language,term,now,checked,outcome,encoded))
            details[term] = now, checked, encoded
        # Private questions can use another independently indexed fixture before it is aired.
        # Publish immutable values in one assignment. The comment thread never accesses the index or DB.
        refreshed = {league:{(f.entity, f.detail) for f in facts} for league,facts in leagues.items() if facts is not None}
        offers = self.offers(grouped,details,now,held,refreshed)
        if self.opts.english_x_features:
            articles = self.english_articles(us_rows, held, offers, matches, now, research)
            if self.opts.google_region == 'US' and google_rows:
                available = any(a.edition.url not in self.unavailable_readings and a.topic_key not in self.completed_topics
                                for a in articles)
                if not available or any(a.google_poll for a in self.articles):
                    extra, _, health = self.english_google_index.select(google_rows, held, self.get, now, self.slot.end,
                        research and self.active(), discovery='google_trends')
                    self.source_health.update({'google_'+k:v for k,v in health.items()})
                    used = {a.topic_key for a in articles}
                    articles = (*articles, *(a for a in extra if a.topic_key not in used))
        elif self.opts.in_depth:
            if research and self.active() and self.opts.language == 'ja':
                from ravora.japanese_announcements import JapaneseAnnouncements
                if self.japanese_announcements is None:
                    self.japanese_announcements = JapaneseAnnouncements()
                jp_sources = {source for source, region in (('x', self.opts.x_region), ('google', self.opts.google_region))
                              if region == 'JP'}
                jp_signals = {term: {s: row for s, row in signals.items() if s in jp_sources}
                              for term, signals in grouped.items()}
                official = self.japanese_announcements.find(jp_signals, self.get, now)
                from ravora.japanese_primary import PrimaryIndex
                if self.japanese_primary is None:
                    self.japanese_primary = PrimaryIndex()
                rows = [v['x'] for v in jp_signals.values() if 'x' in v]
                discovered = self.japanese_primary.find(rows, self.get, self.active, official)
                google_official = (replace(a,discovery='google_trends') for a in official
                                   if 'google' in jp_signals.get(sources.key(a.trend),{}))
                articles = (*discovered, *google_official, *articles)
            articles = self.japanese_articles(articles, grouped, matches, offers, now)
        if self.opts.in_depth and self.opts.language == 'ja' and self.opts.google_region == 'JP':
            from ravora.japanese_news_desk import Desk
            if self.japanese_news_desk is None:
                from ravora.japanese_news_bank import Bank
                if getattr(self.studio,'luna_only',False) is True:
                    bank = self.studio.news_bank(self.slot)
                else:
                    bank = Bank(self.path.parent/'ja-news-bank.sqlite3') if isinstance(self.path, Path) else None
                self.japanese_news_desk = Desk(bank, self.slot.start, now)
                if self.opts.x_archive:
                    # ja_x_archive is x-hourly/hours; Google trends are archived beside it.
                    self.japanese_news_desk.trend_dir = Path(self.opts.x_archive).parent
            desk = self.japanese_news_desk
            done = self.completed_topics | getattr(self, 'finished_briefs', set())
            if now >= desk.due:
                seconds = {False: [], True: []}
                for a in (*desk.rows.values(), *desk.deep):
                    units = self.feature_units.get(a.topic_key)
                    if a.topic_key in done and units:
                        seconds[bool(a.planned_minutes)].append(sum(units.values()))
                typical = {kind: sum(values)/len(values) if values else (194 if kind else 40)
                           for kind, values in seconds.items()}
                desk.stock(now, self.slot.start, done, self.unavailable_readings, typical)
            try:
                outcome = desk.refresh(self.get, now, self.slot.end, self.active, done) or 'ok'
            except (ValueError, OSError, KeyError, TypeError) as exc:
                outcome = type(exc).__name__
            news_items = tuple(a for a in desk.items(now, self.slot.start, done, include_future=True) if not any(
                term and term in sources.key(a.edition.title) for term in held))
            self.source_health['yahoo_jp_news'] = dict(
                outcome=outcome, articles=len(news_items), remaining_seconds_estimate=desk.remaining_seconds,
                unavailable=sum(a.edition.url in self.unavailable_readings for a in news_items))
            keys = {a.topic_key for a in news_items}
            articles = (*news_items, *(a for a in articles if a.topic_key not in keys))
        self.snapshot = offers
        self.articles = articles
        if self.japanese_news_desk is not None:
            healthy = self.source_health.get('yahoo_jp_news', {}).get('outcome') == 'ok'
            self.news_checked_at = self.japanese_news_desk.checked_at if healthy else None
        entries = {}
        for fact, expires in self.fixtures.recent(now):
            if any(matches_subject(fact, term) for term in held):
                continue
            revision = fact_revision(fact, self.opts.language)
            entries[revision] = Offer(revision, 'calendar-'+revision, fact, min(expires,self.slot.end), 1)
        self.conversation_fixtures = entries

    def japanese_articles(self, articles, grouped, matches, offers, now):
        from ravora.news_followup import verified_articles
        # Only records independently matched to a current trend can supply a new feature.
        by_revision = {}
        for term, fact in matches.items():
            if fact.kind in news.KINDS and fact.kind not in ('film_theme','draft_pick') and term in grouped:
                by_revision.setdefault(fact_revision(fact, 'ja'), []).append(term)
        originals = [a for a in articles if a.origin in ('article', 'publisher_event', 'wiki_background')]
        records = verified_articles((o for o in offers if o.revision in by_revision), originals, now)
        selected = {}
        selected_terms = set()
        selected_urls = set()
        primary = getattr(self,'japanese_primary',None)
        for article in (*originals, *records):
            terms = by_revision[article.source_revision] if article.origin == 'verified' else (sources.key(article.trend),)
            if article.event_terms:
                terms = tuple(sources.key(n) for n in article.event_terms)
            if article.topic_key in selected or selected_terms.intersection(terms) or article.edition.url in selected_urls:
                continue
            observations = [(source, row) for term in terms for source, row in grouped.get(term, {}).items()]
            if article.origin in ('publisher_event','wiki_background') and article.discovery_region == 'JP':
                observations = [(s, r) for s, r in observations
                                if (self.opts.x_region if s == 'x' else self.opts.google_region) == 'JP']
            if primary:
                observations = [(s,r) for s,r in observations if s != 'x' or
                                not ((hit := primary.results.get((r[4],r[0]))) and hit.reason=='sensitive_event')]
            if article.event_terms or article.source_revision.startswith('jp_primary:'):
                observations = [(s,r) for s,r in observations if s == 'x' and r[4] == article.x_poll]
            if article.origin != 'verified' and article.discovery == 'google_trends':
                observations = [(s,r) for s,r in observations if s == 'google']
            if not observations or article.expires <= now:
                continue
            source, row = min(observations, key=lambda item: (item[0] != 'x', item[1][1]))
            name, _, observed, published, ticket = row
            ranks = tuple(sorted({r[1] for s, r in observations if s == source and r[4] == ticket}))
            if source == 'x':
                provenance = dict(google_poll=0, google_observed=0, google_ranks=(),
                                  discovery='x_'+self.opts.x_region.lower(), discovery_region=self.opts.x_region,
                                  x_poll=ticket, x_observed=observed, x_ranks=ranks)
            else:
                provenance = dict(x_poll=0, x_observed=0, x_ranks=(),
                                  discovery='google_trends', discovery_region=self.opts.google_region,
                                  google_poll=ticket, google_observed=observed, google_ranks=ranks)
            selected[article.topic_key] = replace(article, trend=name,
                expires=min(article.expires, (published or observed)+MAX_SIGNAL_AGE), **provenance)
            selected_terms.update(terms)
            selected_urls.add(article.edition.url)
        return tuple(selected.values())

    def english_articles(self, observations, held, offers, matches, now, research):
        from ravora.english_trend_features import recent_offer
        from ravora.news_followup import verified_articles
        direct, decisions, health = self.english_index.select(
            observations, held, self.get, now, self.slot.end, research and self.active())
        self.source_health.update(health)
        articles = list(direct)
        by_name = {sources.key(row[0]):row[1] for row in observations}
        by_revision = {o.revision:o for o in offers if recent_offer(o.fact,now)}
        ranks = {}
        for name, fact in matches.items():
            revision = fact_revision(fact, 'en')
            rank = by_name.get(name)
            if revision in by_revision and decisions.get(rank)=='no_verified_event':
                ranks.setdefault(revision,[]).append(rank)
        # Existing current-event providers may have independently recognized a second alias.
        for candidate in verified_articles((by_revision[k] for k in ranks),(),now,'en'):
            values = ranks[candidate.discovery]
            fact = by_revision[candidate.discovery].fact
            overlaps = [i for i,a in enumerate(articles) if a.edition.url == fact.citation
                        or a.topic_key == candidate.topic_key
                        or fact.kind=='tv_listing' and a.edition.publisher=='TVmaze'
                        and sources.key(a.edition.title.partition(':')[0])==sources.key(fact.title)
                        or fact.kind in ('rematch_preview','club_fixture','basketball_box')
                        and len(fact.participants)>=2 and a.edition.date==fact.detail
                        and all(sources.key(n) in sources.key(a.edition.title) for n in fact.participants[:2])]
            if len(overlaps)>1:
                for rank in values:
                    decisions[rank] = 'ambiguous'
                continue
            if overlaps:
                i, = overlaps
                values = [*articles[i].x_ranks,*values]
                articles[i] = replace(articles[i],x_ranks=tuple(sorted(values)))
            else:
                observed, poll_id = observations[0][2], observations[0][4]
                articles.append(replace(candidate,edition=replace(candidate.edition,date=fact.detail),
                    source_revision=candidate.discovery,discovery='x_us',
                    x_poll=poll_id,x_observed=observed,x_ranks=tuple(sorted(values)),
                    expires=min(self.slot.end,candidate.expires,observed+MAX_SIGNAL_AGE)))
            for n,rank in enumerate(sorted(values)):
                decisions[rank] = 'same_event' if n else 'matched'
        self.x_feature_poll = observations[0][4] if observations else None
        self.x_feature_decisions = decisions
        spoken = {rank for a in articles for rank in a.x_ranks}
        self.signal_readings = {k:v for k,v in self.signal_readings.items() if v.rank not in spoken and v.rank<=self.opts.round_size}
        return tuple(sorted(articles,key=lambda article:min(article.x_ranks)))

    def offers(self, grouped, details, now, held=(), refreshed=None):
        cards = {}
        matched = {}
        blocked = set(held)
        for term, signals in grouped.items():
            _, checked, encoded = details.get(term,(0,0,None))
            if not encoded or not 0 <= now-checked < MAX_DETAIL_AGE:
                continue
            fact = sources.Fact(**json.loads(encoded))
            if fact.kind == 'fixture_schedule':
                schedule = (refreshed or {}).get(fact.entity.partition('/')[0])
                if now-checked >= FIXTURE_TTL or (schedule is not None and (fact.entity, fact.detail) not in schedule):
                    continue
            if any(matches_subject(fact, h) for h in held):
                blocked.add(term)
                continue
            revision = fact_revision(fact, self.opts.language)
            if self.opts.round_size:
                matched[term] = revision
            entry = cards.setdefault(revision,(fact,[],checked))
            entry[1].extend((s,*v) for s,v in signals.items())
        offers = []
        with self.store.connect() as db, Connection(self.studio.path,readonly=True) as main:
            for rev,(fact,rows,checked) in cards.items():
                polls = sorted({r[-1] for r in rows})
                message_id = 'world-'+rev+'-'+'-'.join(map(str,polls))
                receipt = Comment('ray-initiative',self.session,message_id,'ray','Ray','',now).receipt
                previous = ''
                for prior,version in db.execute('SELECT receipt,revision FROM offers WHERE entity=? AND issued>? ORDER BY issued DESC',
                                                (fact.entity,now-30*86400)):
                    played = main.execute('SELECT i.first_written,t.reply,i.played_at FROM studio_inputs i '
                                          'LEFT JOIN conversation_turns t USING(turn_id) WHERE receipt=?',(prior,)).fetchone()
                    if played and (played[0] is not None or played[2] is not None):
                        if version == rev:
                            break
                        if played[2] and not previous:
                            previous = (played[1] or '')[:160]
                else:
                    observed = max(min(seen,pub) if pub is not None else seen for _,_,_,seen,pub,_ in rows)
                    lifetime = FIXTURE_TTL if fact.kind == 'fixture_schedule' else MAX_DETAIL_AGE
                    expires = min(checked+lifetime, observed+MAX_SIGNAL_AGE, self.slot.end)
                    if fact.kind in news.KINDS and rev in self.news_dialogue:
                        expires = min(expires, self.news_dialogue[rev][0].valid_until)
                    if now >= expires:
                        continue
                    # First detection in the retained source history, including exact spelling variants.
                    terms = sorted({sources.key(r[1]) for r in rows})
                    first = db.execute("""SELECT MIN(p.started) FROM signals s JOIN polls p ON p.id=s.poll
                        WHERE s.term IN (SELECT value FROM json_each(?)) AND
                        ((p.source='google' AND p.region=?) OR (p.source='x' AND p.region=?))""",
                        (json.dumps(terms),self.opts.google_region,self.opts.x_region)).fetchone()[0]
                    db.execute("""INSERT INTO offers VALUES(?,?,?,?,?,?,?,?,?,?,?)
                      ON CONFLICT(receipt) DO NOTHING""",
                      (receipt,self.session,rev,fact.entity,now,first,observed,expires,
                       json.dumps(sorted({r[0] for r in rows})),json.dumps(polls),json.dumps(asdict(fact),ensure_ascii=False)))
                    # Keep provenance immutable from the moment a candidate is published to RAM.
                    saved = db.execute('SELECT expires,fact FROM offers WHERE receipt=?',(receipt,)).fetchone()
                    if now < saved[0]:
                        offers.append(Offer(rev,message_id,sources.Fact(**json.loads(saved[1])),saved[0],min(r[2] for r in rows),previous))
            readings = {}
            checked_polls = set()
            if self.opts.round_size and self.opts.read_unverified_names:
                for term,signals in grouped.items():
                    if 'x' not in signals or term in matched or term in blocked:
                        continue
                    label,rank,seen,_,poll = signals['x']
                    if rank > self.opts.round_size:
                        continue
                    label = unicodedata.normalize('NFKC',label)
                    name = label.removeprefix('#').replace('_',' ')
                    if (not sources.safe_title(name) or contains_personal_details(label)
                            or sources.SENSITIVE_EVENT.search(name) or not 0 <= now-seen < MAX_SIGNAL_AGE):
                        continue
                    digest = sha256(f'{self.opts.x_region}/{self.opts.language}/{term}'.encode()).hexdigest()
                    rev = 'x-signal-'+digest
                    message = 'round-'+rev
                    receipt = Comment('ray-initiative',self.session,message,'ray','Ray','',now).receipt
                    if main.execute('SELECT 1 FROM comment_inbox WHERE receipt=?',(receipt,)).fetchone():
                        self.taken.add(rev)
                    fact = sources.Fact(rev,'X trends','learning','','https://x.com/explore/tabs/trending','x_signal')
                    reading = SignalReading(rev,message,fact,min(seen+MAX_SIGNAL_AGE,self.slot.end),rank,
                                            label=label,poll=poll,observed=seen)
                    if self.opts.language == 'ja' and poll not in checked_polls:
                        checked_polls.add(poll)
                        receipt = Comment('ray-initiative',self.session,reading.poll_key,'ray','Ray','',now).receipt
                        if main.execute('SELECT 1 FROM comment_inbox WHERE receipt=?',(receipt,)).fetchone():
                            self.taken.add(reading.poll_key)
                    readings[rev] = reading
            if not offers and not self.opts.round_size and not self.opts.in_depth:
                for rev, (record, card) in self.news_dialogue.items():
                    provider = {'tv_listing':'tvmaze','moon_phase':'usno'}.get(card.fact.kind)
                    if not provider or rev in cards:
                        continue
                    message_id = 'listing-'+rev
                    receipt = Comment('ray-initiative',self.session,message_id,'ray','Ray','',now).receipt
                    receipts = db.execute('SELECT receipt FROM offers WHERE revision=? AND issued>=?',(rev,now-30*86400))
                    if any(main.execute('SELECT 1 FROM studio_inputs WHERE receipt=? AND first_written IS NOT NULL',
                                        (prior,)).fetchone() for prior, in receipts):
                        continue
                    db.execute('INSERT OR IGNORE INTO offers VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                               (receipt,self.session,rev,card.fact.entity,now,now,now,min(self.slot.end,record.valid_until),
                                json.dumps([provider]),'[]',json.dumps(asdict(card.fact),ensure_ascii=False)))
                    offers.append(Offer(rev,message_id,card.fact,card.expires,1))
        self.signal_readings = readings
        self.valid_revisions = frozenset(cards)
        if self.opts.round_size:
            self.round_matches = tuple((s['x'][4],s['x'][1],matched.get(term)) for term,s in grouped.items()
                                       if 'x' in s and s['x'][1] <= self.opts.round_size)
        return tuple(offers)

    def current(self, offer):
        if not self.active() or self.clock() >= offer.expires:
            return False
        if isinstance(offer,SignalReading):
            if offer.members:
                readings = self.signal_readings
                now = self.clock()
                return all((current := readings.get(member.revision)) == member and current.poll == offer.poll
                           and now < member.expires for member in offer.members)
            latest = self.signal_readings.get(offer.revision)
            # A claimed line remains valid during playout until expiry. A newer
            # checked story or a disappeared trend invalidates it on refresh.
            return latest == offer
        if offer.fact.kind in news.KINDS:
            entry = self.news_dialogue.get(offer.revision)
            return bool(entry and entry[1].expires > self.clock() and
                        (offer.message_id.startswith(('news-', 'listing-')) or offer.revision in self.valid_revisions))
        if offer.message_id.startswith('calendar-'):
            return offer.revision in self.conversation_fixtures
        return offer.revision in self.valid_revisions

    def find_news(self, subject):
        candidates = [offer for record, offer in self.news_dialogue.values()
                      if record.matches(subject, self.round_context if offer.fact.kind=='rematch_preview'
                                        and news.form(subject) in self.round_context else ()) and self.current(offer)]
        return unique_news(candidates)

    def find_current(self, subject):
        # A club can have multiple nearby games. Only a unique, current match answers a named question.
        cards = {c.revision:c for c in (*self.conversation_fixtures.values(), *self.aired, *self.snapshot)
                 if matches_subject(c.fact, subject) and self.current(c)}
        return next(iter(cards.values())) if len(cards) == 1 else None

    def reading_offers(self, article):
        """Use the dialogue resolver's independently matched records for the article's named subject."""
        by_revision = {offer.revision:offer for offer in self.snapshot
                       if offer.fact.citation==article.edition.url and self.current(offer)}
        if article.source_revision and (entry := self.news_dialogue.get(article.source_revision)):
            offer = entry[1]
            if offer.fact.citation == article.edition.url and self.current(offer):
                by_revision[offer.revision] = offer
        for subject in dict.fromkeys((article.edition.subject,article.trend)):
            if not subject:
                continue
            offer = self.find_news(subject) or self.find_current(subject)
            if offer:
                by_revision[offer.revision] = offer
        return tuple(by_revision.values())

    def status(self):
        current = {c.revision for c in self.snapshot if self.current(c)}
        status = dict(state=self.state,sources=self.source_health,eligible=len(current-self.taken))
        if self.opts.article_reading:
            now = self.clock()
            status['completed_topics'] = len(self.completed_topics)
            status['topic_goal'] = self.opts.slot_topic_goal
            status['readable_articles'] = sum(a.expires > now for a in self.articles)
            status['unread_articles'] = sum(a.expires > now and a.edition.url not in self.unavailable_readings
                                            for a in self.articles)
        if self.opts.in_depth:
            status['remaining_topics'] = max(0,self.opts.slot_topic_goal-len(self.completed_topics))
        if self.opts.english_x_features:
            status['x_feature_poll'] = self.x_feature_poll
            status['x_feature_candidates'] = dict(self.x_feature_decisions)
        if self.opts.round_size:
            first_rank = {}
            rows = []
            readings = {r.rank:r for r in self.signal_readings.values() if self.current(r)}
            status['readable_names'] = sum(r.revision not in self.taken for r in readings.values())
            for poll,rank,rev in self.round_matches:
                row = dict(poll=poll,rank=rank)
                if rev is None:
                    reading = readings.get(rank)
                    row['status'] = ('name_claimed' if reading.revision in self.taken else 'name_only') if reading else 'no_verified_record'
                elif rev in first_rank:
                    row.update(status='same_topic',same_as_rank=first_rank[rev])
                else:
                    first_rank[rev] = rank
                    row['status'] = 'claimed' if rev in self.taken else 'eligible' if rev in current else 'unavailable'
                decision = self.x_feature_decisions.get(rank)
                if self.opts.english_x_features and decision in ('matched','same_event','ambiguous','safety_hold'):
                    row['status'] = decision
                rows.append(row)
            status['round_candidates'] = rows
        return status

    def recall_offer(self, subject):
        """Look only at acknowledged cards still backed by a current observation."""
        for offer in reversed(self.aired):
            if not subject or not self.current(offer):
                continue
            if matches_subject(offer.fact, subject):
                return offer
            entry = self.news_dialogue.get(offer.revision)
            if entry and entry[0].matches(subject):
                return offer
        return None

    def recall(self, text):
        from ravora.conversation_grounding import followup_subject
        offer = self.recall_offer(followup_subject(text))
        if offer:
            fact = offer.fact
            return dict(subject=fact.title, detail=fact.detail, evidence_type=fact.kind, entity=fact.entity)

    def choose(self, opening, character, *, exclude=()):
        cards = [c for c in self.snapshot if self.current(c) and c.revision not in self.taken
                 and c.revision not in exclude and c.topic_key not in self.completed_topics]
        if not cards or not self.active() or opening.greeting:
            return opening
        # Existing character interests influence selection. Every unfamiliar subject keeps a chance.
        weights = [(1 + character.opening_interests.get(c.fact.category,0)
                    + (c.fact.category == opening.topic) + (1/c.rank)
                    + character.personality.curiosity * (c.fact.category != character.last_project)) for c in cards]
        card = character.rng.choices(cards,weights=weights,k=1)[0]
        return TopicOpening(card.fact.category, previous=opening.previous, offer=card)


def start(pipeline, slot, config, env_file, path, program_stop, *, preroll=False):
    try:
        opts = options(config,slot,env_file)
        if opts:
            worker = WorldTopics(path, pipeline.inbox.store, pipeline.inbox.session, slot, opts, program_stop=program_stop, preroll=preroll)
            worker.thread.start()
            pipeline.world_topics = worker
            return worker
    except Exception as exc:
        LOG.warning('world topics configuration unavailable: %s', type(exc).__name__)
    return None


def start_scheduled(pipeline, slot, profiles, config, env_file, path, stop, *, preroll=False):
    """Attach the same background collection and voice preparation to live and private slots."""
    options = config.get('world_topics', {})
    worker = start(pipeline, slot, options, env_file, path, stop, preroll=preroll) if isinstance(options,dict) else None
    twitch = config.get('twitch_live', {})
    if twitch.get('conversation_series') is True and getattr(profiles[slot.language][2], 'local', False):
        from ravora.conversation_series import ConversationSeries
        key = 'conversation_series_' + slot.language + '_socket'
        socket = twitch.get(key)
        article_first = bool(worker and worker.opts.article_reading)
        desk = getattr(pipeline, 'upcoming_desk', None)
        def attach(socket):
            if desk is None:
                return start_series(socket)
            # A late voice must not reattach news after the switch to the board.
            with pipeline.lock:
                if pipeline.upcoming_desk is desk:
                    start_series(socket)
        def start_series(socket):
            extra = twitch.get('conversation_series_' + slot.language + '_lookahead_socket')
            try:
                pipeline.series = ConversationSeries(pipeline, profiles[slot.language], preparation_socket=socket,
                                                     lookahead_socket=extra, article_first=article_first)
            except ValueError as exc:
                if str(exc) != 'SERIES_LOOKAHEAD_SOCKET_UNAVAILABLE':
                    raise
                LOG.warning('Reading with one preparation voice: %s', exc)
                pipeline.series = ConversationSeries(pipeline, profiles[slot.language], preparation_socket=socket, article_first=article_first)
        if getattr(profiles[slot.language][2], 'gpu_required', None) == 'ja':
            # Reserve room for Whisper, cuFFT and the encoder on the 8 GB card.
            # A second Kanon process duplicates the entire GPU model. Article
            # rendering already runs off the frame thread with one lookahead.
            attach(None)
        elif socket and (not worker or Path(socket).is_socket()):
            try:
                attach(socket)
            except ValueError as exc:
                LOG.warning('Conversation series unavailable: %s', exc)
        elif worker and (socket or twitch.get('managed_preparation_voice') is True):
            from ravora.preparation_voice import local_voice
            def prepare_voice():
                if not worker.active():
                    return
                try:
                    if socket:
                        deadline = time.monotonic()+90
                        while not Path(socket).is_socket():
                            if worker.stop.wait(.25) or time.monotonic() >= deadline:
                                raise TimeoutError('SERIES_PREPARATION_SOCKET_UNAVAILABLE')
                        if worker.active():
                            attach(socket)
                    else:
                        gpu = slot.language == 'ja' and twitch.get('managed_preparation_voice_ja_gpu') is True
                        image = twitch.get(f'preparation_image_{slot.language}')
                        with local_voice(slot.language, worker.stop, gpu=gpu, image=image) as endpoint:
                            if worker.active():
                                attach(endpoint)
                                LOG.info('Slot preparation voice ready: %s', 'CUDA' if gpu else 'CPU')
                                worker.stop.wait()
                except Exception as exc:
                    LOG.warning('Slot preparation voice unavailable: %s', type(exc).__name__)
            worker.voice_thread = threading.Thread(target=prepare_voice, name='ray-slot-voice', daemon=True)
            worker.voice_thread.start()
        else:
            LOG.warning('Conversation series needs a separate local synthesis socket: %s', key)
    return worker
