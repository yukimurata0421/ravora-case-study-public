"""Prepare a short, interruptible continuation of Ray's public conversation."""
import io
import logging
import unicodedata
from hashlib import sha256
import re
from queue import SimpleQueue
from collections import Counter, deque
from concurrent.futures import Future, ThreadPoolExecutor
from copy import copy
from dataclasses import replace
from pathlib import Path
import threading
import time
import uuid
import wave


from ravora.article_reading import feature_sentences
from ravora import news_policy
from ravora.providers import GeminiText, ProviderError

from ravora.program import series_audio, series_planning, series_reading, series_topics
from ravora.program.outline import (
    CARD as CARD,
    CHECK as CHECK,
    GENERAL_CHECK as GENERAL_CHECK,
    JOIN as JOIN,
    JOIN_CHAT as JOIN_CHAT,
    NEWS as NEWS,
    READING as READING,
    READING_REVIEW as READING_REVIEW,
    SHAPE as SHAPE,
    SeriesOpening as SeriesOpening,
    TOPIC_MOVES as TOPIC_MOVES,
    TOPIC_SECONDS as TOPIC_SECONDS,
    TopicSection as TopicSection,
    TopicStep as TopicStep,
    WORDS_OR_CHARS_PER_MINUTE as WORDS_OR_CHARS_PER_MINUTE,
    WRITE as WRITE,
    budgeted_inquiry as budgeted_inquiry,
    estimated_seconds as estimated_seconds,
    news_reading_seconds as news_reading_seconds,
    prepare_sections as prepare_sections,
    read_outline as read_outline,
    review_reading as review_reading,
    spoken_lines as spoken_lines,
    topic_draft_schema as topic_draft_schema,
)


class ConversationSeries:
    def __init__(self, pipeline, profile, *, model=None, clock=time.monotonic, depth_limit=None, preparation_socket=None, prepared_only=False, lookahead_socket=None, article_first=False):
        self.pipe = pipeline
        self.settings, _, voice = profile
        self.voice = copy(voice)
        if not getattr(self.voice, 'local', False):
            raise ValueError('SERIES_REQUIRES_LOCAL_VOICE')
        if preparation_socket:
            socket = Path(preparation_socket)
            if not socket.is_absolute() or not socket.is_socket() or socket.resolve() == Path(voice.socket_path).resolve():
                raise ValueError('SERIES_PREPARATION_SOCKET_UNAVAILABLE')
            self.voice.socket_path = str(socket)
            if hasattr(self.voice, 'timeout'):
                # Both CPU voices can exceed a viewer deadline on a long opening.
                # This separate background connection cannot occupy the viewer synthesis socket.
                self.voice.timeout = max(self.voice.timeout, min(45, self.settings.turn_timeout))
        self.lookahead_voice = self.lookahead_pool = None
        self.reading_voices = SimpleQueue()
        if lookahead_socket:
            second = Path(lookahead_socket)
            occupied = {Path(v.socket_path).resolve() for v in (voice, self.voice)}
            if tail := getattr(voice, 'tail_socket', None):
                occupied.add(Path(tail).resolve())
            if not second.is_absolute() or not second.is_socket() or second.resolve() in occupied:
                raise ValueError('SERIES_LOOKAHEAD_SOCKET_UNAVAILABLE')
            self.lookahead_voice = copy(self.voice)
            self.lookahead_voice.socket_path = str(second)
            self.reading_voices.put(self.voice)
            self.reading_voices.put(self.lookahead_voice)
            self.lookahead_pool = ThreadPoolExecutor(2, thread_name_prefix='ray-reading-ahead')
        self.lang = self.settings.language[:2]
        self.store = pipeline.inbox.store
        if getattr(self.store, 'luna_only', False) is True:
            from ravora.luna_news import NewsModel
            self.model = model if model is not None else getattr(pipeline, 'luna_news', None)
            if (not isinstance(self.model, NewsModel) or self.model.store is not self.store
                    or self.lang != self.model.language or self.model.session != pipeline.inbox.session):
                raise ValueError('LUNA_PROGRAM_BINDING')
        else:
            self.model = model or GeminiText(self.settings)
        self.clock = clock
        self.depth_limit = depth_limit
        self.awaiting_first_article = article_first
        self.prepared_only = prepared_only
        self.lock = threading.Condition()
        self.ready = deque()
        self.active = self.aired = None
        self.recent = deque(maxlen=5)
        self.ended_parent = None
        self.rejected_outline = ('',0)
        self.round_budget_retry_at = 0
        self.round_budget_reason = 'LOCAL_MONTHLY_REPLY_LLM_LIMIT'
        self.reading = None
        self.read_index = 0
        self.finished_articles = set()
        self.held_articles = {}
        self.reading_scope = None
        self.skipped_units = set()
        self.heard_facts = set()
        self.heard_questions = set()
        self.head_wait = None
        self.incomplete_reading = None
        self.research_article = None
        self.research_library = None
        self.pending_research = deque()
        self.prefetched_intro = {}
        self.intro_attempt = None
        self.feature_audio = {}
        self.slot_close = None
        self.deferred_urls = set()
        self.measuring_feature = False
        self.feature_worker = None
        self.next_feature = None
        self.feature_titles = []
        self.delivery_history = deque(maxlen=20)
        self.news_airtime = None
        self.feature_sentences = set()
        self.prepared_readings = deque()
        self.prepared_reading_ids = set()
        self.examined_checks = set()
        self.heard_research = set()
        self.research_history = deque(maxlen=12)
        self.article_backoff = 0
        self.round_key = None
        self.round_checks = {}
        self.round_choices = ()
        self.held_revisions = Counter()
        self.oversize_signals = set()
        self.epoch = 0
        self.until = self.after = 0
        self.error = ''
        self.closed = False
        self.thread = threading.Thread(target=self._run, name='ray-conversation-series', daemon=True)
        self.thread.start()

    def in_depth(self):
        opts = getattr(getattr(self.pipe,'world_topics',None),'opts',None)
        return getattr(opts,'in_depth',False) is True

    def stage_reading(self, reading):
        """Admit one already reviewed feature from the private preparation worker for this slot."""
        from ravora.article_reading import safe_text
        article = reading.article
        if (not reading.lines or article.edition.language != self.lang or not self.reading_current(reading)
                or not all(safe_text(line.text) for line in reading.lines)):
            return False
        for line in reading.lines:
            if line.kind == 'text' and (not 1 <= line.number <= len(article.sentences)
                    or line.text != article.sentences[line.number-1]):
                return False
            if line.kind in ('quote','discussion','question','source') and (
                    not line.check or not line.source.startswith('https://')
                    or not re.fullmatch('[0-9a-f]{64}',line.evidence_sha256)):
                return False
            if line.kind not in ('intro','text','reaction','clarification','return','report','brief',
                                 'quote','discussion','question','source','signal'):
                return False
        ident = (article.edition.url,sha256(repr(reading.lines).encode()).digest())
        with self.lock:
            if self.closed or ident in self.prepared_reading_ids:
                return False
            # A source section may already be waiting in another story's queue.
            # Only a completed audio write makes the reservation durable for this slot.
            pending = list(self.prepared_readings)
            if self.reading:
                pending.append(self.reading)
            in_use = {(line.source,line.check,line.evidence_sha256) for item in pending for line in item.lines if line.check}
            seen = self.heard_research | in_use
            lines = tuple(line for line in reading.lines if not line.check
                          or (line.source,line.check,line.evidence_sha256) not in seen)
            if not lines:
                return False
            if len(lines) != len(reading.lines):
                reading = replace(reading,lines=lines)
            self.prepared_readings.append(reading)
            self.prepared_reading_ids.add(ident)
            self.lock.notify()
            return True

    def _scope(self):
        slot = getattr(self.pipe.world_topics, 'slot', None)
        return f'{self.lang}/{slot.start}' if slot else self.pipe.inbox.session

    def _restore_history(self):
        scope = self._scope()
        if scope == self.reading_scope:
            return
        with self.store.connect() as db:
            self.skipped_units = {r[0] for r in db.execute(
                "SELECT unit_key FROM reading_failures WHERE scope=? AND outcome='skipped'",(scope,))}
        self.reading_scope = scope

    def _remaining_facts(self, line):
        from ravora.article_reading import split_sentences
        parts = split_sentences(line.text, self.lang) if line.kind in ('text','quote') else [line.text]
        parts = [part.strip() for part in parts if part.strip()]
        facts = [sha256(''.join(unicodedata.normalize('NFKC', part).casefold().split()).encode()).hexdigest()
                 for part in parts]
        # Only remove a previously aired introduction. Keep the order and wording of the new evidence.
        omit = 0
        if line.kind in ('text','quote'):
            while omit < len(facts) and facts[omit] in self.heard_facts:
                omit += 1
        return (' ' if self.lang == 'en' else '').join(parts[omit:]), omit, facts

    def _move_past_failure(self, beat):
        reading = self.reading
        self.incomplete_reading = reading
        self._invalidate()
        # An independently sourced subsequent question can still stand on its own.
        for index in range(self.read_index + 1, len(reading.lines)):
            line = reading.lines[index]
            if line.kind == 'question' and line.check and line.check != beat.article_citation.get('check'):
                self.read_index = index
                return
        article = reading.article
        self.held_articles[article.edition.url] = article.sentences
        self.pipe.world_topics.unavailable_readings = frozenset(self.finished_articles | self.held_articles.keys())
        self.reading = self.research_article = None
        self.feature_audio.clear()

    def reading_failed(self, beat, reason, *, turn=None, samples=0, chunks=0, phase='preparation'):
        with self.lock:
            if not self.reading or self.read_index != beat.article_index or (
                    self.active is not beat and (not self.ready or self.ready[0] is not beat)):
                return
            self._restore_history()
            with self.store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                previous = db.execute('SELECT count(*) FROM reading_failures WHERE scope=? AND unit_key=?',
                                      (self._scope(),beat.reading_key)).fetchone()[0]
                outcome = 'skipped' if samples or previous or reason == 'SPEECH_CHUNK_LIMIT' else 'retry'
                db.execute("""INSERT INTO reading_failures
                    (preparation,session,scope,unit_key,turn_id,outcome,reason,phase,written_samples,
                     written_chunks,planned_chunks,recorded_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (beat.preparation,self.pipe.inbox.session,self._scope(),beat.reading_key,turn,
                     outcome,reason,phase,samples,chunks,len(beat.lines),time.time()))
            if outcome == 'skipped':
                self.skipped_units.add(beat.reading_key)
                self._move_past_failure(beat)
            else:
                self._invalidate()
            return outcome

    def demand(self):
        with self.lock:
            self.until = self.clock() + 100
            self.lock.notify()

    def peek(self):
        self.demand()
        with self.lock:
            # 初期化中に先読みされた短いトレンド紹介が記事の先頭を塞がないようにする。
            if getattr(self.pipe, 'upcoming_desk', None):
                while self.ready and not getattr(self.ready[0], 'article_url', ''):
                    self.ready.popleft()
                    self.lock.notify()
            if self.clock() < self.after or self.active or not self.ready:
                return None
            beat = self.ready[0]
            if getattr(beat,'article_url','') and (not self.reading
                    or self.reading.article.edition.url != beat.article_url or not self.reading_current(self.reading)):
                self._invalidate()
                self.reading = None
                self.feature_audio.clear()
                return None
            if beat.article_url and beat.article_index != self.read_index:
                # A prior unit never reached its final encoded chunk.
                self._invalidate()
                return None
            if self.slot_close:
                # A viewer conversation may have consumed the time since preflight.
                if beat.article_url and beat.article_index == 0 and not beat.aired_prefix:
                    cost = news_reading_seconds(self.reading, self.feature_audio, self.settings.max_chunks)
                    if not self.slot_close.fits(cost):
                        self.deferred_urls.add(beat.article_url)
                        self.reading = None
                        self.feature_audio.clear()
                        self._invalidate()
                        return None
                else:
                    cost = beat.prepared_seconds or estimated_seconds(beat.spoken_lines, 'ja') * 1.25
                    if beat.article_citation.get('check', '').startswith('ja-news/question/'):
                        cost += 15
                    if not self.slot_close.fits(cost + .6):
                        return None
            if beat.article_url and beat.reading_key:
                self._restore_history()
                if beat.reading_key in self.skipped_units:
                    self._move_past_failure(beat)
                    return None
                if len(beat.lines) > self.settings.max_chunks:
                    self.reading_failed(beat,'SPEECH_CHUNK_LIMIT')
                    return None
                line = self.reading.lines[self.read_index]
                if line.kind == 'question' and self._question_key(line) in self.heard_questions:
                    self._advance_duplicate(skip_question=True)
                    return None
                text, omitted, _ = self._remaining_facts(line)
                if not text.strip():
                    self._advance_duplicate()
                    return None
                if omitted != beat.omitted_sentences:
                    self._invalidate()
                    return None
            if beat.article_url and beat.clips and isinstance(lead := beat.clips[0], Future):
                if lead.cancelled():
                    self._invalidate()
                    return None
                if lead.done() and (error := lead.exception()) is not None:
                    reason = str(error) if isinstance(error,ProviderError) else 'LEAD_RENDER_FAILED'
                    if reason == 'SERIES_SUPERSEDED':
                        self._invalidate()
                        return None
                    self.reading_failed(beat,reason)
                    return None
                if not lead.done():
                    if not self.head_wait or self.head_wait[0] != beat.preparation:
                        self.head_wait = (beat.preparation,self.clock())
                    elif self.clock() - self.head_wait[1] >= 60:
                        self.reading_failed(beat,'LEAD_PROGRESS_TIMEOUT')
                    return None
            if beat.offer and (not self.pipe.world_topics.current(beat.offer) or
                    (not beat.depth and beat.offer.revision in self.pipe.world_topics.taken)):
                self._invalidate()
                return None
            return beat

    def opening_headline(self):
        """Preview the admitted first clip without claiming or advancing the reading."""
        with self.lock:
            if not self.pipe.world_topics.articles:
                return None
            beat = self.peek()
            if beat and beat.current_topic and beat.clips and (beat.article_index == 0 or self.awaiting_first_article):
                return replace(beat.current_topic, phase='standby', unit=0, sentence=0, focus='')

    def bookend(self, kind, lines):
        """通常の音声台帳を通す。話題の消化数、記事の読み位置には触れない。"""
        with self.lock:
            epoch = self.epoch
        turn = uuid.uuid4().hex
        self.store.start(turn, 'series-preparation:ja', kind, usage_session=self.pipe.inbox.session)
        try:
            clips, seconds = self._render(turn, lines, epoch, False)
            if len(clips) != len(lines):
                raise ProviderError('INCOMPLETE_BOOKEND')
            for clip in clips:
                with wave.open(io.BytesIO(clip[2])) as wav:
                    import numpy as np
                    pcm = np.frombuffer(wav.readframes(wav.getnframes()), dtype='<i2')
                    if wav.getsampwidth()!=2 or not np.any((pcm > 32) | (pcm < -32)):
                        raise ProviderError('SILENT_BOOKEND')
        except Exception as exc:
            self.store.finish(turn, '', 'held', dict(reason=type(exc).__name__))
            raise
        self.store.finish(turn, '', 'prepared', dict(bookend=kind))
        return SeriesOpening('learning', preparation=turn, lines=lines, clips=tuple(clips),
                             prepared_seconds=seconds, bookend=kind)

    def news_writer_opened(self):
        with self.lock:
            self.awaiting_first_article = False
            self.lock.notify()

    def claim(self, beat):
        with self.lock:
            if self.ready and self.ready[0] is beat:
                self.active = self.ready.popleft()
                self.lock.notify()

    def _invalidate(self):
        self.epoch += 1
        self.active = self.aired = None
        self.ready.clear()
        self.prefetched_intro.clear()
        self.intro_attempt = None
        self.rejected_outline = ('',0)
        self.lock.notify()

    def interrupt(self, *, keep_reading=False, completed_chunks=0):
        with self.lock:
            if keep_reading and self.reading and self.reading_current(self.reading):
                # Count only complete, encoder-acknowledged chunks. Restart a faded
                # chunk from its beginning. Commit the article only in article_written().
                if self.active and self.active.article_url == self.reading.article.edition.url:
                    if self.active.article_index == self.read_index:
                        beat = self.active
                        if 0 < completed_chunks < len(beat.lines):
                            beat = replace(beat, lines=beat.lines[completed_chunks:],
                                           clips=beat.clips[completed_chunks:],
                                           aired_prefix=beat.aired_prefix + beat.lines[:completed_chunks])
                        self.ready.appendleft(beat)
                    self.active = None
                if self.active is None and all(b.article_url == self.reading.article.edition.url for b in self.ready):
                    self.aired = None
                    self.after = 0
                    self.lock.notify()
                    return
            # Independent, verified subjects can wait through chat. Unheard continuations
            # of the interrupted thought must be discarded. peek() rechecks expiry and admission.
            independent = [b for b in self.ready if b.stance and b.offer and not b.parent
                           and (not self.active or b.offer != self.active.offer)]
            self._invalidate()
            self.ready.extend(independent)
            self.until = 0
            self.after = self.clock() + 8

    def finish(self, beat):
        with self.lock:
            if self.active is beat and beat is not None:
                self.aired, self.active = beat, None
                if self.lang == 'ja' and beat.article_url:
                    self.delivery_history.append(''.join(beat.aired_prefix + beat.lines))
                if not beat.depth:
                    self.recent.append(beat.topic)
                self.after = self.clock()
                # Give the audience a beat. Only autonomous speech observes this
                # pause. The already reviewed next sentence needs no live generation.
                check = (getattr(beat, 'article_citation', None) or {}).get('check', '')
                if check.startswith('ja-news/question/'):
                    desk = getattr(self.pipe, 'upcoming_desk', None)
                    if '/choice-' in check:
                        self.after += 2.5
                    else:
                        self.after += desk.question_played() if desk else .65
                self.lock.notify()

    def news_exhausted(self):
        """Retry waits and in-flight preparation are not evidence of an empty rundown."""
        with self.lock:
            if (self.closed or self.prepared_only or self.measuring_feature or self.ready or self.active
                    or self.clock() < self.article_backoff or self.pending_research or self.research_article
                    or self.next_feature and not self.next_feature[1].done()):
                return False
            return not self.has_scheduled_topic()

    def has_scheduled_topic(self):
        """Only count unplayed editorial material that is still eligible for this program."""
        with self.lock:
            if self.in_depth() and not self.pipe.world_topics.needs_topics():
                return False
            if self.reading and self.reading_current(self.reading):
                return True
            if any(self.reading_current(item) for item in self.prepared_readings):
                return True
            world = self.pipe.world_topics
            if not world:
                return False
            if any(beat.offer and world.current(beat.offer) for beat in self.ready):
                return True
            if self.prepared_only:
                return False
            if self.clock() >= self.article_backoff and self._available_articles(world):
                return True
            if getattr(self.pipe, 'upcoming_desk', None):
                return False
            if self._available_signals(world):
                return True
            selected = {revision for revision, *_ in self.round_choices if self.held_revisions[revision] < 3}
            covered = getattr(world,'completed_topics',())
            return any(o.revision in selected and o.revision not in world.taken and o.topic_key not in covered and world.current(o)
                       for o in world.snapshot)

    def _available_articles(self, world, *, lookahead=0.):
        if self.in_depth() and not world.needs_topics():
            return ()
        from ravora.world_topics import recorded_trend_feature
        now = world.clock()
        candidates = tuple(a for a in world.articles if a.expires > now
                     and a.edition.url not in getattr(self, 'deferred_urls', ())
                     and a.topic_key not in getattr(world, 'completed_topics', ())
                     and a.topic_key not in getattr(world, 'finished_briefs', ())
                     and a.edition.url not in self.finished_articles
                     and self.held_articles.get(a.edition.url) != a.sentences
                     and not news_policy.excluded(a)
                     and (self.lang != 'ja' or not self.in_depth()
                          or recorded_trend_feature(a.citation(0), world.opts)))
        mix = getattr(self, 'news_airtime', None)
        desk = getattr(world, 'japanese_news_desk', None)
        if candidates and desk and getattr(self.pipe, 'upcoming_desk', None):
            # 準備済みの特集を時刻どおり選ぶ。ジャンル調整で特集を後送り・先取りしない。
            deep = tuple(desk.deep)
            due = desk.due_features(now + lookahead, world.slot.start)
            first = tuple(a for a in candidates if a in due)
            shorts = tuple(a for a in candidates if a not in deep and a not in due)
            reserve = tuple(a for a in candidates if a in deep and a not in due)
            return (*first, *(mix.order(shorts) if mix else shorts), *reserve)
        return mix.order(candidates) if mix else candidates

    def article_current(self, url):
        world = self.pipe.world_topics
        reading = self.reading
        if reading and reading.article.edition.url == url:
            return self.reading_current(reading)
        return bool(world and any(a.edition.url == url and a.expires > world.clock() for a in world.articles))

    def current_edition(self, article):
        world = self.pipe.world_topics
        if not world or article.expires <= world.clock() or article.topic_key in getattr(world,'finished_briefs', ()):
            return False
        opts = getattr(world, 'opts', None)
        if getattr(opts, 'in_depth', False) is True:
            from ravora.world_topics import recorded_trend_feature
            if not recorded_trend_feature(article.citation(0), opts):
                return False
        return any(a.edition == article.edition and a.sentences == article.sentences and a.source_sections == article.source_sections
                   and a.source_dates == article.source_dates
                   and (article.origin != 'verified' or (a.discovery, a.source_revision) == (article.discovery, article.source_revision))
                   and (not getattr(getattr(world,'opts',None),'english_x_features',False) or (
                        article.us_trend_feature and a.us_trend_feature
                        and (article.discovery == a.discovery or (article.discovery, a.discovery) == ('google_trends', 'x_us'))
                        and article.source_revision == a.source_revision))
                   and a.expires > world.clock() for a in world.articles)

    def reading_current(self, reading):
        if not self.current_edition(reading.article):
            return False
        now = self.pipe.world_topics.clock()
        return all(not line.evidence_expires or now < line.evidence_expires for line in reading.lines)

    @staticmethod
    def _question_key(line):
        question = ''.join(re.findall(r'\w+',unicodedata.normalize('NFKC',line.question).casefold()))
        return (question,line.evidence_sha256)

    def _advance_duplicate(self, *, skip_question=False):
        self._invalidate()
        line = self.reading.lines[self.read_index]
        self.read_index += 1
        while (skip_question and self.read_index < len(self.reading.lines)
               and self.reading.lines[self.read_index].check == line.check):
            self.read_index += 1
        if self.read_index == len(self.reading.lines):
            article = self.reading.article
            self.held_articles[article.edition.url] = article.sentences
            self.reading = None
            self.feature_audio.clear()

    def article_written(self, beat, *, seconds=0):
        # Called only after the final full PCM frame of the verbatim unit was written.
        with self.lock:
            if (self.active is not beat or not self.reading or self.read_index != beat.article_index
                    or self.reading.article.edition.url != beat.article_url):
                return
            line = self.reading.lines[self.read_index]
            if (seconds > 0 and self.lang == 'ja' and self.reading.article.discovery == 'yahoo_jp_news'):
                from ravora.japanese_news_radio import AirTime
                if not getattr(self, 'news_airtime', None):
                    self.news_airtime = AirTime()
                self.news_airtime.add(self.reading.article, seconds)
            if beat.reading_key and line.kind in ('text', 'quote'):
                _, _, facts = self._remaining_facts(line)
                self.heard_facts.update(facts)
            if line.check and line.kind in ('discussion','quote'):
                revision = (line.source,line.check,line.evidence_sha256)
                self.heard_research.add(revision)
                self.examined_checks.add(revision)
            if line.kind == 'discussion' and line.question and line.evidence_sha256:
                if self.read_index+1 == len(self.reading.lines) or self.reading.lines[self.read_index+1].check != line.check:
                    self.heard_questions.add(self._question_key(line))
            if line.kind == 'discussion' and (not self.research_history or self.research_history[-1][0]!=line.question):
                self.research_history.append((line.question,line.text[:120]))
            if self.feature_audio:
                self.feature_sentences.update(feature_sentences(line.text,self.lang))
            self.awaiting_first_article = False
            self.read_index += 1
            if self.read_index == len(self.reading.lines):
                if getattr(self,'incomplete_reading',None) is self.reading:
                    self.held_articles[beat.article_url] = self.reading.article.sentences
                    self.reading = self.incomplete_reading = None
                    self.feature_audio.clear()
                    self.lock.notify()
                    return False
                if self.feature_audio:
                    self.feature_titles.append(self.reading.article.edition.title)
                    self.feature_audio.clear()
                self.finished_articles.add(beat.article_url)
                self.pipe.world_topics.unavailable_readings = frozenset(self.finished_articles | self.held_articles.keys())
                root = self.reading.article
                if self.in_depth() or getattr(self,'prepared_only',False):
                    self.research_article = None
                elif line.kind=='discussion' and (self.pending_research or any(a.edition.url not in self.finished_articles
                        and a.expires>self.pipe.world_topics.clock() for a in self.pipe.world_topics.articles)):
                    self.pending_research.append(root)
                    self.research_article = None
                else:
                    self.research_article = root
                self.reading = None
            self.lock.notify()
            return self.reading is None

    def resume_topic(self, aired_reading):
        """Project the same cursor the worker will synthesize, only for an already audible edition."""
        from ravora.article_reading import OnAirTopic
        with self.lock:
            if (self.closed or not aired_reading or self.reading is not aired_reading
                    or self.clock() < self.article_backoff or not self.reading_current(aired_reading)
                    or not self.pipe.world_topics.active()):
                return None
            if self.ready and self.ready[0].article_url != aired_reading.article.edition.url:
                return None
            line = aired_reading.lines[self.read_index]
            article = aired_reading.article
            sentence = 0
            if (line.kind in ('text', 'quote') and 1 <= line.number <= len(article.sentences)
                    and line.text == article.sentences[line.number - 1]):
                sentence = line.number
            return OnAirTopic.from_article(article, line.kind, self.read_index + 1, sentence, check=line.check)

    def stop_preparing(self):
        """送出スレッドでは新たな先読みだけを止め、ワーカーの回収は終了時に行う。"""
        with self.lock:
            self.closed = True
            self._invalidate()

    def close(self):
        self.stop_preparing()
        self.thread.join(timeout=self.settings.timeout + 2)
        if self.feature_worker:
            self.feature_worker.shutdown(wait=True,cancel_futures=True)
        if self.lookahead_pool:
            self.lookahead_pool.shutdown(wait=True)

    def _valid(self, epoch):
        with self.lock:
            return not self.closed and self.epoch == epoch and self.clock() < self.until

    def _run(self):
        backoff = failures = 0
        waiting_since = None
        while True:
            with self.lock:
                if self.closed:
                    return
                now = self.clock()
                last_unit = self.ready[-1] if self.ready else self.active
                reading_pending = bool(getattr(last_unit, 'article_url', ''))
                if self.in_depth() and self.feature_audio and self.reading and not self.prepared_only:
                    self._queue_next_feature()
                ahead_index = None
                if reading_pending and self.reading and last_unit.article_url == self.reading.article.edition.url:
                    candidate = last_unit.article_index + 1
                    if self.read_index <= candidate < len(self.reading.lines):
                        ahead_index = candidate
                last_line = (reading_pending and self.reading and last_unit.article_url == self.reading.article.edition.url
                             and last_unit.article_index == len(self.reading.lines) - 1)
                warm_intro = last_line and not self.in_depth() and self.intro_attempt is not self.reading
                awaiting_program = self.prepared_only and not self.reading and not self.prepared_readings
                if (awaiting_program or (reading_pending and ahead_index is None and not warm_intro) or len(self.ready) >= 3
                        or now < max(backoff,self.after) or now >= self.until):
                    self.lock.wait(1)
                    continue
                if warm_intro:
                    self.prefetched_intro.clear()
                    self.intro_attempt = self.reading
                parent = self.ready[-1] if self.ready else self.active or self.aired
                epoch = self.epoch
            try:
                if warm_intro:
                    self._warm_next_intro(last_unit.article_url, epoch)
                    continue
                beat = (self._prepare_reading((),epoch,False,index=ahead_index,stream=True) if ahead_index is not None
                        else self._prepare(parent, epoch, stream_reading=True))
                if beat.article_url:
                    # Reserve the source order before either voice finishes. peek()
                    # admits only a ready lead; the audible cursor moves in article_written().
                    self._publish_ready(beat, epoch)
                    if not beat.lines or len(beat.lines) > self.settings.max_chunks:
                        self.store.finish(beat.preparation,'','held',dict(reason='reading_omitted_before_audio'))
                        continue
                    if beat.clips and not isinstance(beat.clips[0],Future):
                        continue  # The complete feature was already synthesized and measured.
                    for index, text in enumerate(beat.lines):
                        with self.lock:
                            story = self.reading.article if self.reading else None
                            cached = self.prefetched_intro.pop((story.edition,story.sentences,text),None) if story else None
                        if self.lookahead_pool:
                            self.lookahead_pool.submit(self._render_chunk, beat, index, epoch, cached)
                        else:
                            self._render_chunk(beat, index, epoch, cached)
                else:
                    self._publish_ready(beat, epoch)
                failures = 0
                waiting_since = None
            except Exception as exc:
                with self.lock:
                    if self.epoch != epoch:
                        backoff = failures = 0
                        continue
                    self.error = str(exc) if isinstance(exc, ProviderError) else type(exc).__name__
                    if parent and not parent.upcoming and self.epoch == epoch and self.error in (
                            'SERIES_TOPIC_EXHAUSTED','SERIES_GROUNDING_HOLD','SERIES_PERSPECTIVE_HOLD','SERIES_JOIN_UNCLEAR','SERIES_MISSING_OBSERVATION') and failures:
                        self.ended_parent = parent.preparation
                    failures = min(failures+1,5)
                    backoff = self.clock() + (300 if 'LIMIT' in self.error else 2**failures)
                    world = self.pipe.world_topics
                    if (self.lang == 'ja' and not self.prepared_only and getattr(world, 'japanese_news_desk', None)
                            and self.error == 'SERIES_WAITING_FOR_REVIEWED_READING'):
                        now = self.clock()
                        if waiting_since is None:
                            waiting_since = now
                        elif now - waiting_since >= 10:
                            source = world.source_health.get('yahoo_jp_news', {})
                            reason = ('provider_backoff' if now < self.article_backoff else
                                      'preparing' if self.next_feature or self.measuring_feature else
                                      'source_wait' if source.get('outcome') != 'ok' else 'empty')
                            logging.getLogger(__name__).info(
                                'JA_NEWS_WAIT reason=%s playable=%d held=%d', reason,
                                len(self._available_articles(world)), len(self.held_articles))
                            waiting_since = now
                        # 選択のみを再評価する。外部取得、費用制限、音声再試行は別の期限に従う。
                        backoff = now + 1

    def _publish_ready(self, beat, epoch):
        controller = getattr(getattr(self.pipe, 'bridge', None), 'controller', None)
        engine = getattr(controller, 'ray_emotions', None)
        if (engine and self.lang == 'ja' and beat.article_url and beat.lines and beat.current_topic
                and self._valid(epoch) and self.article_current(beat.article_url)):
            engine.prime(beat.lines[0], beat.current_topic.section or beat.current_topic.phase)
        with self.lock:
            if not self._valid(epoch):
                raise ProviderError('SERIES_SUPERSEDED')
            self.ready.append(beat)
            self.error = ''
            self.lock.notify()

    def _warm_next_intro(self, current_url, epoch):
        """Spend idle preparation time on one opening. Selection and admission stay on the normal path."""
        return series_audio.warm_next_intro(self, current_url, epoch)

    def _warm_chunk(self, article, text, epoch, future):
        return series_audio.warm_chunk(self, article, text, epoch, future)

    def _synthesize_chunk(self, turn, text, epoch):
        return series_audio.synthesize_chunk(self, turn, text, epoch)

    def _render_chunk(self, beat, index, epoch, cached):
        return series_audio.render_chunk(self, beat, index, epoch, cached)

    def _request(self, turn, purpose, prompt, data, schema, tokens, temperature):
        world = getattr(self.pipe,'world_topics',None)
        slot = getattr(getattr(world,'slot',None),'start',None)
        prewrite_slot = None
        if self.lang == 'ja' and isinstance(slot,(float,int)) and world.clock() < slot:
            from datetime import datetime
            from ravora.japanese_announcements import JST
            if datetime.fromtimestamp(slot,JST).hour == 19:
                prewrite_slot = slot
        return budgeted_inquiry(self.store,self.settings,self.model,turn,purpose,prompt,data,schema,tokens,temperature,
                                prewrite_slot=prewrite_slot)

    def _render(self, turn, lines, epoch, text_only, *, voice=None, split_on_error=True):
        return series_audio.render(
            self, turn, lines, epoch, text_only, voice=voice, split_on_error=split_on_error
        )

    def _render_shorter_parts(self, turn, line, epoch, voice):
        return series_audio.render_shorter_parts(self, turn, line, epoch, voice)

    def _long_topic(self, turn, epoch, topic, angle, offer, stance, reason, key, parent, text_only):
        return series_topics.long_topic(
            self, turn, epoch, topic, angle, offer, stance, reason, key, parent, text_only
        )

    def _available_signals(self, world, parent=None):
        return series_topics.available_signals(self, world, parent)

    def _available_signal(self, world, parent, epoch):
        return series_topics.available_signal(self, world, parent, epoch)

    def _round_choice(self, world, parent, epoch):
        return series_topics.round_choice(self, world, parent, epoch)

    def _signal_digest(self, world, first, epoch, text_only):
        return series_topics.signal_digest(self, world, first, epoch, text_only)

    def _read_signal(self, world, offer, epoch, text_only):
        return series_topics.read_signal(self, world, offer, epoch, text_only)

    def _measure_reading(self, article, chapters, turn, epoch, recording=None, *, complete_short=None):
        return series_reading.measure_reading(
            self, article, chapters, turn, epoch, recording, complete_short=complete_short
        )

    def _feature(self, article, turn, epoch, *, text_only=False):
        return series_reading.feature(self, article, turn, epoch, text_only=text_only)

    def _queue_next_feature(self):
        return series_reading.queue_next_feature(self)

    def _preflight_feature(self, article, epoch):
        return series_reading.preflight_feature(self, article, epoch)

    def _repeats_news(self, reading, *, followups=None):
        return series_reading.repeats_news(self, reading, followups=followups)

    def _followup_reading(self, reading, report, turn, epoch, text_only):
        return series_reading.followup_reading(self, reading, report, turn, epoch, text_only)

    def _prepare_feature(self, articles, turn, epoch, text_only, pending):
        return series_reading.prepare_feature(self, articles, turn, epoch, text_only, pending)

    def _prepare_reading(self, articles, epoch, text_only, *, index=None, stream=False):
        return series_reading.prepare_reading(self, articles, epoch, text_only, index=index, stream=stream)

    def _research(self, article, epoch):
        return series_reading.research(self, article, epoch)

    def _prepare(self, parent, epoch, *, text_only=False, stream_reading=False):
        return series_planning.prepare(self, parent, epoch, text_only=text_only, stream_reading=stream_reading)

    def _prepare_beat(self, parent, epoch, *, text_only=False):
        return series_planning.prepare_beat(self, parent, epoch, text_only=text_only)
