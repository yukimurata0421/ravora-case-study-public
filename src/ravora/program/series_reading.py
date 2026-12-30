"""Prepare articles, check for repeats and plan follow-up reading."""

import io
import json
import re
import uuid
import wave
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

from ravora import news_policy
from ravora.article_reading import EditionHeld, feature_sentences
from ravora.gemini_budget import LIMITS as GEMINI_LIMITS
from ravora.program.outline import (
    SeriesOpening,
    estimated_seconds,
    news_reading_seconds,
)
from ravora.providers import ProviderError


def measure_reading(series, article, chapters, turn, epoch, recording=None, *, complete_short=None):
    from ravora.article_reading import measure_feature

    world = series.pipe.world_topics
    with series.lock:
        desk = getattr(series.pipe, 'upcoming_desk', None)
        if desk and series.lang == 'ja' and article.discovery == 'yahoo_jp_news':
            from ravora.japanese_news_quality import exchange_line, without_exchange

            # 前の記事の問いがまだ送出待ちなら次に重ねない。除外分は合成秒・完了判定に含めない。
            pending = (
                series.reading
                and series.reading.article != article
                and any(exchange_line(l) for l in series.reading.lines[series.read_index :])
            )
            if pending or not desk.wants_question(news=True):
                chapters = without_exchange(chapters)
        heard = series.feature_sentences | world.heard_feature_sentences
        if series.reading and series.reading.article.topic_key != article.topic_key:
            for line in series.reading.lines:
                heard.update(feature_sentences(line.text, series.lang))
        elapsed = sum(world.feature_units.get(article.topic_key, {}).values())

    def render(text):
        if recording and text in recording:
            return series._render(turn, (text,), epoch, False, voice=recording)[0][0]
        return series._synthesize_chunk(turn, text, epoch)

    from ravora.news_followup import feature_credit

    credit = feature_credit(article) if not elapsed else None
    from ravora.article_reading import FEATURE_MAX_SECONDS, speech_parts

    if not credit:
        return measure_feature(
            article,
            chapters,
            render,
            series.settings.max_chunks,
            heard,
            elapsed,
            max_seconds=article.planned_minutes * 60 or FEATURE_MAX_SECONDS,
            complete_short=complete_short,
        )
    chunks = {
        text: render(text)
        for text in speech_parts(credit.text, series.lang, max_chunks=series.settings.max_chunks)
    }
    seconds = 0.0
    for clip in chunks.values():
        with wave.open(io.BytesIO(clip[2])) as wav:
            seconds += wav.getnframes() / wav.getframerate()
    reading, audio = measure_feature(
        article,
        chapters,
        render,
        series.settings.max_chunks,
        heard,
        elapsed,
        max_seconds=(article.planned_minutes * 60 or FEATURE_MAX_SECONDS) - seconds,
        credit_words=len(credit.text.split()),
        complete_short=complete_short,
    )
    return replace(reading, lines=(credit, *reading.lines)), {**chunks, **audio}


def feature(series, article, turn, epoch, *, text_only=False):
    from ravora.news_followup import (
        Library,
        feature_paragraphs,
        feature_sources,
        reviewed_voice,
    )

    world = series.pipe.world_topics
    if not series._valid(epoch) or not series.current_edition(article):
        raise ProviderError('SERIES_SUPERSEDED')
    planned = (getattr(world, 'japanese_program', None) or {}).get(article.topic_key)
    if planned and planned[0] == article:
        chapters = news_policy.checked_chapters(article, planned[1])
        if text_only:
            from ravora.article_reading import FEATURE_MIN_SECONDS, Reading

            lines = tuple(line for chapter in chapters for line in chapter)
            return Reading(
                article, lines, brief=estimated_seconds([l.text for l in lines], 'ja') < FEATURE_MIN_SECONDS
            ), {}
        return series._measure_reading(article, chapters, turn, epoch)
    offers = world.reading_offers(article) if article.origin == 'verified' else ()
    checks = feature_sources(article, Library(world.get, world.clock), offers)

    def ask(*args):
        if not series._valid(epoch) or not series.current_edition(article):
            raise ProviderError('SERIES_SUPERSEDED')
        return series._request(turn, *args)

    with series.lock:
        previous = list(series.feature_titles)
        if series.reading and series.reading.article.topic_key != article.topic_key:
            previous.append(series.reading.article.edition.title)
    if article.origin == 'wiki_background' and isinstance(getattr(world, 'path', None), Path):
        chapters = feature_paragraphs(
            article,
            checks,
            ask,
            previous,
            backgrounds=world.path.with_name('ja-reviewed-backgrounds.sqlite3'),
        )
    else:
        desk = getattr(world, 'japanese_news_desk', None)
        chapters = feature_paragraphs(article, checks, ask, previous, news_bank=getattr(desk, 'bank', None))
    if series.lang == 'ja' and article.discovery == 'yahoo_jp_news':
        from ravora.japanese_news_desk import reading_chapters

        with series.lock:
            recent = list(series.delivery_history)
            if series.reading and series.reading.article != article:
                recent.extend(line.text for line in series.reading.lines[series.read_index :])
        chapters = reading_chapters(
            article, chapters, recent, luna=getattr(series.store, 'luna_only', False) is True
        )
    if text_only:
        from ravora.article_reading import FEATURE_MIN_SECONDS, Reading

        lines = tuple(line for chapter in chapters if chapter for line in chapter)
        if not lines:
            raise EditionHeld(article)
        seconds = estimated_seconds((line.text for line in lines), series.lang)
        return Reading(article, lines, brief=seconds < FEATURE_MIN_SECONDS), {}
    # Approved scripts remain available. Their older Kanon recordings use
    # a different pitch and lack the vowel timings for Ray v2.
    recording = (
        None if getattr(series.voice, 'ray_v2', False) else reviewed_voice(article, checks, series.voice)
    )
    from ravora.news_followup import complete_english_story

    complete_short = (
        (lambda parts, missing: complete_english_story(article, checks, parts, missing, ask))
        if series.lang == 'en'
        else None
    )
    return series._measure_reading(article, chapters, turn, epoch, recording, complete_short=complete_short)


def queue_next_feature(series):
    # All audio for the on-air subject is ready. Its voice can prepare a
    # successor without competing with the audience reply voice.
    if series.slot_close and not series.slot_close.fits(10):
        return
    if series.next_feature:
        article, future = series.next_feature
        if not future.done() or not future.exception():
            return
        if isinstance(future.exception(), EditionHeld):
            series.held_articles[article.edition.url] = article.sentences
            series.pipe.world_topics.unavailable_readings = frozenset(
                series.finished_articles | series.held_articles.keys()
            )
        elif str(future.exception()) != 'SERIES_SUPERSEDED':
            return  # The normal admission path handles provider backoff and budget errors.
        series.next_feature = None
    world = series.pipe.world_topics
    current = series.reading.article
    if len(world.completed_topics) + 1 >= world.opts.slot_topic_goal:
        return
    if getattr(series.pipe, 'upcoming_desk', None) and getattr(world, 'japanese_news_desk', None):
        # 現在の記事を読み終えた時点で特集の時刻になる場合、先に別の短報を合成しない。
        # 再生を始めた一文、未計測の音声、問いの待機は先取りの根拠にしない。
        start = series.read_index + bool(series.active)
        rest = replace(series.reading, lines=series.reading.lines[start:])
        left = news_reading_seconds(rest, series.feature_audio, series.settings.max_chunks, voice_only=True)
        choices = series._available_articles(world, lookahead=left)
    else:
        choices = series._available_articles(world)
    candidate = next((a for a in choices if a.topic_key != current.topic_key), None)
    if not candidate or not series._valid(series.epoch):
        return
    if not series.feature_worker:
        series.feature_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='ray-next-feature')
    series.next_feature = (
        candidate,
        series.feature_worker.submit(series._preflight_feature, candidate, series.epoch),
    )


def preflight_feature(series, article, epoch):
    turn = uuid.uuid4().hex
    series.store.start(
        turn,
        'series-preparation:' + series.lang,
        'Prepare next feature',
        usage_session=series.pipe.inbox.session,
    )
    try:
        result = series._feature(article, turn, epoch)
        series.store.finish(turn, '', 'prepared', dict(article_url=article.edition.url))
        return result
    except Exception as exc:
        series.store.finish(
            turn,
            '',
            'held',
            dict(reason=str(exc) if isinstance(exc, ProviderError) else type(exc).__name__),
        )
        raise


def repeats_news(series, reading, *, followups=None):
    from ravora.japanese_news_desk import event_evidence, repeated_event, report_line

    world = series.pipe.world_topics
    previous = getattr(world, 'news_reports', None)
    if not previous:
        return False
    reports = [line.text for line in reading.lines if report_line(line.check)]
    if not reports:
        return False
    event = event_evidence(reading.article.edition.title, reports)
    for key in world.finished_briefs | world.completed_topics:
        if (
            key in previous
            and key != reading.article.topic_key
            and repeated_event(event_evidence(*previous[key]), event)
        ):
            if followups is not None:
                old = ''.join(previous[key][1])
                # 発表予定から確定へ進んだ、単独で意味が通る報道だけを続報にする。
                for planned, confirmed in (
                    (r'被害届.{0,6}(方向|予定|検討)', r'被害届を(?:出した|提出した)'),
                    (r'開催.{0,5}(検討|予定)', r'開催を(?:決定した|正式に発表した)'),
                    (r'出場.{0,5}(検討|予定)', r'出場を(?:決定した|正式に発表した)'),
                ):
                    if not re.search(planned, old) or re.search(confirmed, old):
                        continue
                    for line in reading.lines:
                        if (
                            report_line(line.check)
                            and re.search(confirmed, line.text)
                            and any(
                                source == line.source and re.search(confirmed, body)
                                for _, body, source, _ in reading.article.source_sections
                            )
                            and not re.search('かどうか|可能性|かもしれ|との噂|なら|仮に|[？?]', line.text)
                            and re.match(r'[^、。]{2,20}(?:は|が)', line.text)
                        ):
                            followups.append(line)
                            break
                    if followups:
                        break
            return True
    return False


def followup_reading(series, reading, report, turn, epoch, text_only):
    from ravora.article_reading import safe_text, speech_parts

    # 主体、媒体、進展が揃わないときは前の話を再放送しない。
    publisher = next((p for _, _, url, p in reading.article.source_sections if url == report.source), '')
    subject = next(
        (q for q in re.findall(r'「([^」]{3,16})」', reading.article.edition.title) if safe_text(q)), ''
    )
    if not publisher or not subject:
        return None
    text = f'さっきの「{subject}」の件、{publisher}によると、{report.text}'
    if not safe_text(text) or len(text) > 140:
        return None
    parts = speech_parts(text, 'ja', max_chunks=series.settings.max_chunks)
    if not parts or len(parts) > series.settings.max_chunks:
        return None
    clips, _ = series._render(turn, parts, epoch, text_only)
    line = replace(report, text=text, check='ja-news/report/update', desk_note='')
    return replace(reading, lines=(line,), brief=True), dict(zip(parts, clips))


def prepare_feature(series, articles, turn, epoch, text_only, pending):
    from ravora.article_reading import EditionHeld

    selected = pending[0] if pending and pending[0] in articles else articles[0]
    candidates = (selected,)
    if series.lang == 'ja':
        candidates += tuple(article for article in articles if article != selected)
    failed_voice = None
    for article in candidates:
        if series.slot_close and not series.slot_close.fits(5):
            break
        if series.lang == 'ja' and not series.current_edition(article):
            continue
        prefetched = pending is not None and article == pending[0]
        try:
            if text_only and article.event_terms and series.lang == 'ja':
                result = series._feature(article, turn, epoch, text_only=True)
            elif prefetched:
                result = pending[1].result()
            else:
                result = series._feature(article, turn, epoch)
            # Recheck prefetched copy here: the predecessor can finish during synthesis.
            followups = []
            if (
                series.lang == 'ja'
                and getattr(series.pipe.world_topics, 'news_reports', None)
                and series._repeats_news(result[0], followups=followups)
            ):
                if followups:
                    update = series._followup_reading(result[0], followups[0], turn, epoch, text_only)
                    if update:
                        return update
                print('JA_NEWS_REPEATED_EVENT_HELD', flush=True)
                raise EditionHeld(article)
        except EditionHeld:
            if series.lang != 'ja':
                raise
            with series.lock:
                series.held_articles[article.edition.url] = article.sentences
                world = series.pipe.world_topics
                world.unavailable_readings = frozenset(
                    series.finished_articles | series.held_articles.keys()
                )
        except ProviderError as exc:
            code = str(exc)
            if code in GEMINI_LIMITS:
                raise EditionHeld(article) from exc
            if (
                series.lang == 'ja'
                and code == 'LOCAL_TTS_HTTP_500'
                and series._valid(epoch)
                and failed_voice is None
            ):
                failed_voice = article
                continue
            if (
                series.lang != 'ja'
                or code != 'SERIES_SUPERSEDED'
                or not series._valid(epoch)
                or (not prefetched and series.current_edition(article))
            ):
                raise
        else:
            if series.slot_close and not series.slot_close.fits(
                news_reading_seconds(*result, series.settings.max_chunks)
            ):
                # Skip only for this slot. No voice failure or completion credit.
                with series.lock:
                    series.deferred_urls.add(article.edition.url)
                continue
            if failed_voice is not None and series._valid(epoch):
                # A successful successor distinguishes an article failure from
                # an unavailable voice. Two errors leave provider backoff in control.
                with series.lock:
                    series.held_articles[failed_voice.edition.url] = failed_voice.sentences
                    world = series.pipe.world_topics
                    world.unavailable_readings = frozenset(
                        series.finished_articles | series.held_articles.keys()
                    )
                print('JA_NEWS_VOICE_ARTICLE_SKIPPED', flush=True)
            return result
    if failed_voice is not None:
        raise ProviderError('LOCAL_TTS_HTTP_500')
    raise ProviderError('SERIES_NO_CURRENT_ARTICLE')


def prepare_reading(series, articles, epoch, text_only, *, index=None, stream=False):
    from ravora.article_reading import EditionHeld, plan, speech_parts

    turn = uuid.uuid4().hex
    series.store.start(
        turn,
        'series-preparation:' + series.lang,
        'Read a licensed article',
        usage_session=series.pipe.inbox.session,
    )
    try:
        with series.lock:
            reading = series.reading
        if reading is None:
            interests = dict(series.pipe.bridge.controller.character.opening_interests)
            from ravora.article_reading import Line, Reading

            originals = tuple(a for a in articles if a.origin == 'article')
            background = tuple(a for a in articles if a.origin == 'background')
            bulletins = tuple(a for a in articles if a.origin not in ('article', 'background'))
            candidates = originals or (() if bulletins else background)
            cache = {}
            if series.in_depth():
                with series.lock:
                    pending, series.next_feature = series.next_feature, None
                series.measuring_feature = True
                try:
                    reading, cache = series._prepare_feature(articles, turn, epoch, text_only, pending)
                finally:
                    series.measuring_feature = False
            elif candidates:
                reading = plan(
                    candidates[:3], series.lang, interests, lambda *args: series._request(turn, *args)
                )
            else:
                a = bulletins[0]
                reading = Reading(
                    a,
                    tuple(
                        Line('report' if a.origin == 'bulletin' else a.origin, 0, t) for t in a.sentences
                    ),
                )
            with series.lock:
                if not series._valid(epoch):
                    raise ProviderError('SERIES_SUPERSEDED')
                series.reading, series.read_index = reading, 0
                series.feature_audio = cache
        elif (
            series.in_depth()
            and not series.feature_audio
            and not (text_only and reading.article.event_terms and series.lang == 'ja')
        ):
            from itertools import groupby

            chapters = (tuple(lines) for _, lines in groupby(reading.lines, key=lambda line: line.check))
            reading, cache = series._measure_reading(reading.article, chapters, turn, epoch)
            with series.lock:
                if not series._valid(epoch):
                    raise ProviderError('SERIES_SUPERSEDED')
                series.reading, series.feature_audio = reading, cache
        index = series.read_index if index is None else index
        line = reading.lines[index]
        news_policy.check_line(reading.article, line)
        with series.lock:
            series._restore_history()
            speech, omitted, _ = series._remaining_facts(line)
        unit_key = sha256(
            json.dumps(
                (
                    reading.article.edition.url,
                    line.source,
                    line.check,
                    line.kind,
                    line.number,
                    line.evidence_sha256,
                    line.text,
                ),
                ensure_ascii=False,
            ).encode()
        ).hexdigest()
        parts = speech_parts(speech, series.lang, max_chunks=series.settings.max_chunks) if speech else ()
        if unit_key in series.skipped_units:
            parts = ()
        if len(parts) > series.settings.max_chunks and not stream:
            raise ProviderError('SPEECH_CHUNK_LIMIT')
        if series.feature_audio:
            clips = [series.feature_audio[text] for text in parts]
            seconds = sum(clip[1].get('duration', 0) for clip in clips)
        elif stream:
            clips, seconds = tuple(Future() for _ in parts), 0.0
        else:
            clips, seconds = series._render(turn, parts, epoch, text_only)
        url = reading.article.edition.url
        if not series._valid(epoch) or not series.reading_current(reading):
            raise ProviderError('SERIES_SUPERSEDED')
        citation = dict(
            reading.article.citation(line.number),
            kind=line.kind,
            unit_key=unit_key,
            topic_key=reading.article.topic_key,
        )
        if series.feature_audio:
            citation['in_depth'] = True
            if reading.brief:
                citation['brief'] = True
                citation['brief_end'] = index + 1 == len(reading.lines)
        if line.source_urls:
            citation['research_urls'] = line.source_urls
        if line.source:
            citation.update(
                research_url=line.source,
                question=line.question,
                check=line.check,
                evidence_sha256=line.evidence_sha256,
            )
        if line.kind == 'quote' or omitted:
            citation['quote'] = speech
        if omitted:
            citation['omitted_sentences'] = omitted
        if line.kind == 'clarification':
            citation['clarification_url'] = next(
                url for n, url, _ in reading.article.edition.clarifications if n == line.number
            )
        from ravora.article_reading import OnAirTopic

        e = reading.article.edition
        # Public, display-only fields. Neither queued text nor the investigation ledger goes on stage.
        focus = line.question or (citation['quote'] if line.kind == 'reaction' else '')
        topic = OnAirTopic.from_article(
            reading.article,
            line.kind,
            index + 1,
            line.number,
            focus=focus,
            check=line.check,
            desk_note=line.desk_note,
            source_url=line.source or citation.get('clarification_url') or e.url,
        )
        if not stream or series.feature_audio:
            series.store.finish(
                turn, '', 'text_validated' if text_only else 'prepared', dict(article=citation)
            )
        return SeriesOpening(
            'learning',
            preparation=turn,
            lines=parts,
            clips=tuple(clips),
            prepared_seconds=seconds,
            article_url=url,
            article_index=index,
            article_citation=citation,
            current_topic=topic,
            reading_key=unit_key,
            omitted_sentences=omitted,
        )
    except EditionHeld as exc:
        with series.lock:
            series.held_articles[exc.article.edition.url] = exc.article.sentences
            if series.reading and series.reading.article == exc.article:
                series.reading = None
                series.feature_audio.clear()
            series.pipe.world_topics.unavailable_readings = frozenset(
                series.finished_articles | series.held_articles.keys()
            )
        series.store.finish(turn, '', 'held', dict(reason=str(exc), article_url=exc.article.edition.url))
        raise
    except Exception as exc:
        series.store.finish(
            turn,
            '',
            'held',
            dict(reason=str(exc) if isinstance(exc, ProviderError) else type(exc).__name__),
        )
        raise


def research(series, article, epoch):
    from ravora.article_reading import Reading
    from ravora.news_followup import Library, explore

    world = series.pipe.world_topics
    if not callable(getattr(world, 'get', None)):
        return False
    if not series.research_library:
        series.research_library = Library(world.get, world.clock)
    with series.lock:
        examined = set(series.examined_checks)
        history = tuple(series.research_history)

    def live_offers():
        return world.reading_offers(article)

    choices = [
        c for c in series.research_library.checks(article, live_offers()) if c.revision not in examined
    ]
    if not choices:
        return False
    turn = uuid.uuid4().hex
    series.store.start(
        turn,
        'series-preparation:' + series.lang,
        'Check a question after reading',
        usage_session=series.pipe.inbox.session,
    )
    try:

        def ask(*args):
            if not series._valid(epoch):
                raise ProviderError('SERIES_SUPERSEDED')
            return series._request(turn, *args)

        verified = {}

        def verify(picked):
            if not series._valid(epoch) or not series.current_edition(article):
                raise ProviderError('SERIES_SUPERSEDED')
            verified.update(series.research_library.verify(article, picked, live_offers()))
            return verified

        selected, lines = explore(article, choices, history, series.lang, ask, verify=verify)
        with series.lock:
            if not series._valid(epoch) or not series.current_edition(article):
                raise ProviderError('SERIES_SUPERSEDED')
            series.examined_checks.update(
                verified.get(c.key, c).revision for c in choices if c.key in selected
            )
            if lines:
                series.reading, series.read_index = Reading(article, lines), 0
        series.store.finish(
            turn,
            '',
            'prepared' if lines else 'held',
            dict(
                story=article.edition.url,
                examined=selected,
                approved=list(dict.fromkeys(line.check for line in lines)),
                checked_sources=[
                    dict(key=c.key, url=c.url, evidence=c.evidence) for c in verified.values()
                ],
            ),
        )
        if selected and not lines and len(set(selected)) < len(choices):
            raise ProviderError('NEWS_DISCUSSION_HELD')
        return bool(lines)
    except Exception as exc:
        if str(exc) != 'NEWS_DISCUSSION_HELD':
            series.store.finish(turn, '', 'held', {})
        raise
