"""Warm, synthesize and retry clips for a particular program generation."""

import io
import logging
import re
import uuid
import wave
from concurrent.futures import Future
from pathlib import Path
from tempfile import TemporaryDirectory

from ravora.providers import ProviderError


def warm_next_intro(series, current_url, epoch):
    """Spend idle preparation time on one opening. Selection and admission stay on the normal path."""
    from ravora.article_reading import compose, speech_parts

    world = series.pipe.world_topics
    with series.lock:
        queued = next((r for r in series.prepared_readings if series.reading_current(r)), None)
        choices = [
            a
            for a in world.articles
            if a.edition.url != current_url
            and a.edition.url not in series.finished_articles
            and a.edition.url not in series.held_articles
            and a.expires > world.clock()
        ]
    chunk_limit = 3 if series.lookahead_pool else 1
    if queued:
        article, lines = queued.article, [line.text for line in queued.lines[:chunk_limit]]
    elif choices and not series.prepared_only:
        # Exact content must still match the eventual editorial choice.
        article = next((a for a in choices if a.origin == 'article'), None)
        article = article or next((a for a in choices if a.origin != 'background'), choices[0])
        lines = (
            [line.text for line in compose(article, {}).lines[:chunk_limit]]
            if article.origin in ('article', 'background')
            else article.sentences[:chunk_limit]
        )
    else:
        return
    parts = [
        part
        for line in lines
        for part in speech_parts(line, series.lang, max_chunks=series.settings.max_chunks)
    ]
    # With one voice, warming synchronously must not delay the next editorial decision.
    for text in dict.fromkeys(parts[:chunk_limit]):
        future = Future()
        with series.lock:
            if not series._valid(epoch):
                return
            series.prefetched_intro[(article.edition, article.sentences, text)] = future
        if series.lookahead_pool:
            series.lookahead_pool.submit(series._warm_chunk, article, text, epoch, future)
        else:
            series._warm_chunk(article, text, epoch, future)


def warm_chunk(series, article, text, epoch, future):
    turn = uuid.uuid4().hex
    try:
        series.store.start(
            turn,
            'series-preparation:' + series.lang,
            'Prepare next article opening',
            usage_session=series.pipe.inbox.session,
        )
        clip = series._synthesize_chunk(turn, text, epoch)
        if not series._valid(epoch) or not series.current_edition(article):
            raise ProviderError('SERIES_SUPERSEDED')
        series.store.finish(turn, '', 'prepared', {})
        future.set_result(clip)
    except Exception as exc:
        future.set_exception(exc)
        series.store.finish(turn, '', 'held', dict(reason=type(exc).__name__))


def synthesize_chunk(series, turn, text, epoch):
    if not series.lookahead_pool:
        return series._render(turn, (text,), epoch, False)[0][0]
    # Each socket has exactly one owner during synthesis. Jobs enter the pool in
    # spoken order, so a free voice can take the next chunk of the same sentence.
    while True:
        voice = series.reading_voices.get()
        try:
            return series._render(turn, (text,), epoch, False, voice=voice)[0][0]
        except (ProviderError, OSError) as exc:
            if voice is not series.lookahead_voice or str(exc) == 'SERIES_SUPERSEDED':
                raise
            logging.getLogger(__name__).warning(
                'Continuing with primary reading voice: %s', type(exc).__name__
            )
            series.lookahead_voice = None
        finally:
            if voice is series.voice or voice is series.lookahead_voice:
                series.reading_voices.put(voice)


def render_chunk(series, beat, index, epoch, cached):
    pending = beat.clips[index]
    try:
        with series.lock:
            if not series._valid(epoch) or any(f.done() and f.exception() for f in beat.clips):
                raise ProviderError('SERIES_SUPERSEDED')
        text = beat.lines[index]
        clip = None
        if cached:
            try:
                clip = cached.result()
            except Exception:
                pass  # A failed speculative opening can still use normal synthesis.
        if clip is None:
            clip = series._synthesize_chunk(beat.preparation, text, epoch)
        if not series._valid(epoch) or not series.article_current(beat.article_url):
            raise ProviderError('SERIES_SUPERSEDED')
        failure = None
    except Exception as exc:
        failure = exc
    with series.lock:
        if failure is None:
            pending.set_result(clip)
        else:
            pending.set_exception(failure)
            # The head is resolved at admission or by its active turn, in program order.
        last = all(f.done() for f in beat.clips)
        series.lock.notify()
    if last:
        failure = next((f.exception() for f in beat.clips if f.exception()), None)
        series.store.finish(
            beat.preparation,
            '',
            'held' if failure else 'prepared',
            dict(reason=type(failure).__name__) if failure else dict(article=beat.article_citation),
        )


def render(series, turn, lines, epoch, text_only, *, voice=None, split_on_error=True):
    voice = voice or series.voice
    operation = (
        'read_recording' if getattr(voice, 'recorded_operation', None) == 'read_recording' else 'synthesize'
    )
    clips = []
    rendered_seconds = 0.0
    if not text_only:
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'line.wav'
            for line in lines:
                if not series._valid(epoch):
                    raise ProviderError('SERIES_SUPERSEDED')
                tts_key = series.store.prepare_call(
                    turn, 'tts', operation, {'characters': len(line)}, model=voice.voice, mode='local'
                )
                series.store.call_state(tts_key, 'dispatched', attempted=True)
                try:
                    timing = voice.create(line, path)
                    with wave.open(str(path), 'rb') as wav:
                        duration = wav.getnframes() / wav.getframerate()
                        if series.awaiting_first_article and 0 < duration <= 25:
                            if wav.getsampwidth() != 2:
                                raise ProviderError('SERIES_OPENING_PCM_FORMAT')
                            import numpy as np

                            samples = np.frombuffer(wav.readframes(wav.getnframes()), dtype='<i2')
                            if samples.max(initial=0) < 33 and samples.min(initial=0) > -33:
                                raise ProviderError('SERIES_SILENT_OPENING')
                    if not 0 < duration <= 25:
                        raise ProviderError('SERIES_LINE_DURATION')
                    rendered_seconds += duration
                    clips.append((tts_key, {**timing, 'duration': duration}, path.read_bytes(), None))
                    series.store.call_state(tts_key, 'accepted')
                except Exception as exc:
                    code = str(exc) if isinstance(exc, ProviderError) else None
                    series.store.call_state(tts_key, 'failed', code=code)
                    if (
                        not split_on_error
                        or series.lang != 'ja'
                        or operation != 'synthesize'
                        or len(line) < 36
                        or code != 'LOCAL_TTS_HTTP_500'
                    ):
                        raise
                    clip, duration = series._render_shorter_parts(turn, line, epoch, voice)
                    clips.append(clip)
                    rendered_seconds += duration
    return clips, rendered_seconds


def render_shorter_parts(series, turn, line, epoch, voice):
    middle = len(line) // 2
    pauses = (
        m.end()
        for m in re.finditer(r'[、。！？」』）\s]', line)
        if len(line) * 2 // 5 <= m.end() <= len(line) * 3 // 5
    )
    cut = min(pauses, key=lambda position: abs(position - middle), default=middle)
    parts, duration = series._render(
        turn, (line[:cut], line[cut:]), epoch, False, voice=voice, split_on_error=False
    )
    if not 0 < duration <= 25:
        raise ProviderError('SERIES_LINE_DURATION')
    merged = io.BytesIO()
    with wave.open(merged, 'wb') as out:
        audio_format = None
        for _, _, data, _ in parts:
            with wave.open(io.BytesIO(data), 'rb') as wav:
                current_format = (wav.getnchannels(), wav.getsampwidth(), wav.getframerate())
                if audio_format is None:
                    audio_format = current_format
                    out.setparams((*audio_format, 0, 'NONE', 'not compressed'))
                if current_format != audio_format:
                    raise ProviderError('SERIES_FEATURE_PCM_FORMAT')
                out.writeframesraw(wav.readframes(wav.getnframes()))
    key, timing, _, _ = parts[0]
    from ravora.ray_v2_voice import join_plans

    plan = join_plans([stamp for _, stamp, _, _ in parts])
    return (key, {**timing, 'duration': duration, 'mouth_plan': plan}, merged.getvalue(), None), duration
