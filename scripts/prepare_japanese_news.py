"""Prepare a Japanese news or participation program for a scheduled slot.

Run before the slot using an operator-provided schedule.
Each run reads the dated top-picks listing, skips pickups already banked for the slot,
and runs the on-air writer and editor. The default uses ``ja-news-bank.sqlite3`` and the
monthly reply budget. Luna-only sessions use a separate bank for each slot and the same
rolling limits as replies and the Tier list. Both share the slot and short-story caps.
"""
import argparse
from contextlib import ExitStack
import os
from dataclasses import replace
from datetime import datetime, time as daytime
import fcntl
import json
from pathlib import Path
import sqlite3
import sys
import time
import uuid
import tomllib


from ravora.article_reading import EditionHeld
from ravora.japanese_announcements import JST
from ravora.japanese_news_bank import Bank
from ravora.japanese_news_evidence import planned_feature
from ravora.japanese_news_desk import (DEEP_AT, TREND_ARCHIVE, DEEP_MINUTES, SourceBusy, YahooCooldown, deep_suitable,
                                       paragraphs, prioritize_trends, read_pickup, recent_aliases, recent_links, recent_trends,
                                       same_event, same_story, todays_pickups, trend_article, trend_key, trend_revision, widen)
from ravora.providers import ProviderError
from ravora.twitch_schedule import DURATION

STOP_BEFORE = 90  # The slot's own pre-roll starts 120 s before; leave the bank settled.
START_BEFORE = 6 * 3600  # Earlier runs would bank the previous night's news for this evening.
PACE = 1.0  # Seconds between Yahoo requests in one run.
TREND_SEARCH_LIMIT = 12  # Candidate lookups per run, independent of model calls.


def paced(get, interval=PACE, clock=time.monotonic, sleep=time.sleep):
    """``get`` with at least ``interval`` seconds between the start of consecutive requests."""
    last = [None]
    def fetch(url, *args, **kwargs):
        if last[0] is not None:
            wait = last[0] + interval - clock()
            if wait > 0:
                sleep(wait)
        last[0] = clock()
        return get(url, *args, **kwargs)
    return fetch


def slot_start(day, hour):
    return int(datetime.combine(day, daytime(hour), JST).timestamp())


def prepare(bank, slot, get, ask_for, *, clock=time.time, max_new=5, max_ready=80, log=print, fetch_primary=None,
            trends=(), max_trends=5, trend_links=None, trend_aliases=None, max_trend_searches=TREND_SEARCH_LIMIT,
            deep_count=len(DEEP_AT)):
    """One pass. Returns counts. ``ask_for(article)`` returns the budgeted model call.

    ``max_new`` counts stories sent to the writer. The listing is newest first, so a small
    number per run lets each run take what arrived since the last one before older backfill
    can spend the slot's short-story budget.
    """
    now = clock()
    if now >= slot - STOP_BEFORE:
        return dict(status='too_late')
    if now < slot - START_BEFORE:
        return dict(status='too_early')
    yahoo = YahooCooldown()
    get = yahoo.fetch(get, clock)
    counts = dict(new=0, ready=0, held=0, unreadable=0, stopped=None)
    try:
        listed = todays_pickups(get, now)
    except SourceBusy as exc:
        log(f'JA_NEWS_PREP source busy {exc.url} retry_after={exc.retry_after}')
        counts.update(status='source_busy', stopped='source_busy')
        listed = []
    counts['listed'] = len(listed)
    known = bank.known(slot)
    written = 0
    banked = [a.edition.title for _, a in (*bank.ready(slot, 0), *bank.deep(slot, 0))]
    ready = len(banked)
    from ravora.news_policy import political
    for position, (pickup, title) in enumerate(listed):
        if pickup in known:
            continue
        if written >= max_new or ready + counts['ready'] >= max_ready:
            counts['stopped'] = 'limit'
            break
        if clock() >= slot - STOP_BEFORE:
            counts['stopped'] = 'deadline'
            break
        counts['new'] += 1
        # Higher in the listing is newer; keep that order on air.
        order = len(listed) - position
        if political(title):
            bank.record(slot, pickup, order, 'held', reason='politics')
            counts['held'] += 1
            continue
        meta = {}
        try:
            article = read_pickup(pickup, get, clock(), slot + DURATION, meta, fetch_primary)
        except SourceBusy as exc:
            # Not unreadable: left unrecorded so the next run (20 minutes) tries it again.
            counts['new'] -= 1
            log(f'JA_NEWS_PREP source busy {exc.url} limited={exc.limited} retry_after={exc.retry_after}')
            if exc.limited:
                counts['stopped'] = 'source_busy'
                break
            continue
        except (ValueError, OSError, KeyError, TypeError) as exc:
            log(f'JA_NEWS_PREP unreadable {pickup} {type(exc).__name__}')
            article = None
        if article is None:
            bank.record(slot, pickup, order, 'unreadable', reason='no_report')
            counts['unreadable'] += 1
            continue
        written += 1
        if any(same_story(article.edition.title, t) for t in banked):
            # Another publisher's pickup of an event already banked: no model call, never aired twice.
            bank.record(slot, pickup, order, 'held', article, reason='same_event', category=meta.get('category'))
            counts['held'] += 1
            continue
        try:
            lines = [line for chapter in paragraphs(article, ask_for(article), bank) for line in chapter]
        except EditionHeld:
            bank.record(slot, pickup, order, 'held', article, reason='editorial_hold', category=meta.get('category'))
            counts['held'] += 1
            log(f'JA_NEWS_PREP held {title}')
            continue
        except ProviderError as exc:
            # Budget or provider trouble: leave the pickup unrecorded so a later run may retry.
            counts['new'] -= 1
            counts['stopped'] = 'short_budget' if str(exc) == 'JA_NEWS_PREP_SHORT_LIMIT' else str(exc)
            log(f'JA_NEWS_PREP stop {exc}')
            break
        bank.record(slot, pickup, order, 'ready', article, category=meta.get('category'))
        banked.append(article.edition.title)
        counts['ready'] += 1
        log(f'JA_NEWS_PREP ready {title} lines={len(lines)}')
    if counts['stopped'] in (None, 'limit', 'source_busy') and trends:
        counts['trends'] = trend_pass(bank, slot, get, ask_for, trends, banked, clock=clock, limit=max_trends, log=log,
                                      links=trend_links, aliases=trend_aliases, search_limit=max_trend_searches, yahoo=yahoo)
        if counts['stopped'] != 'source_busy' and counts['trends']['stopped'] not in (None, 'limit', 'search_limit'):
            counts['stopped'] = counts['trends']['stopped']
    if yahoo.until > clock() and counts['stopped'] in (None, 'limit'):
        counts['stopped'] = 'source_busy'
    if counts['stopped'] in (None, 'limit', 'short_budget'):
        counts['deep'] = deepen(bank, slot, ask_for, clock=clock, log=log, get=get, count=deep_count,
                                trend_links=trend_links, fetch_primary=paced(fetch_primary) if fetch_primary else None)
    counts['bank'] = bank.summary(slot)
    return counts


def trend_pass(bank, slot, get, ask_for, trends, banked, *, clock, limit, log, links=None, aliases=None,
               search_limit=TREND_SEARCH_LIMIT, yahoo=None):
    """Bound discovery separately and revisit a miss when the input changes."""
    known = bank.known(slot)
    misses = bank.trend_misses(slot)
    trends = prioritize_trends(trends, misses, links or {}, publishers_only=bool(yahoo and clock() < yahoo.until))
    result = dict(searched=0, new=0, ready=0, held=0, unreadable=0, source_busy=0, stopped=None)
    from ravora.news_policy import political
    for row in trends:
        term, source, observed, rank = row
        if political(term):
            result['held'] += 1
            continue
        key = trend_key(term)
        term_links = (links or {}).get(key[6:], ())
        term_aliases = (aliases or {}).get(key[6:], ())
        revision = trend_revision(row, term_links, term_aliases)
        if key in known and (key not in misses or misses[key] == revision):
            continue
        if yahoo and not yahoo.allows_trend(term_links, clock()):
            continue
        if result['new'] >= limit:
            result['stopped'] = 'limit'
            break
        if result['searched'] >= search_limit:
            result['stopped'] = 'search_limit'
            break
        if clock() >= slot - STOP_BEFORE:
            result['stopped'] = 'deadline'
            break
        order = int(observed.timestamp())
        result['searched'] += 1
        try:
            article = trend_article(term, source, observed, rank, get, clock(), slot + DURATION,
                                    term_links, aliases=term_aliases)
        except SourceBusy as exc:
            log(f'JA_NEWS_PREP source busy {exc.url} limited={exc.limited} retry_after={exc.retry_after}')
            result['source_busy'] += 1
            continue
        except (ValueError, OSError, KeyError, TypeError) as exc:
            log(f'JA_NEWS_PREP trend unreadable {term} {type(exc).__name__}')
            article = None
        if article is None:
            try:
                bank.record_trend_miss(slot, key, order, revision)
            except sqlite3.Error as exc:
                # The slot may hold the bank as it opens; this run keeps the miss and the next run retries it.
                log(f'JA_NEWS_PREP trend miss not saved {term} {type(exc).__name__}')
            known.add(key)
            misses[key] = revision
            result['unreadable'] += 1
            continue
        if any(same_story(article.edition.title, t) for t in banked):
            bank.record(slot, key, order, 'held', article, reason='same_event', category='trend')
            known.add(key)
            misses.pop(key, None)
            result['held'] += 1
            continue
        result['new'] += 1
        try:
            lines = [line for chapter in paragraphs(article, ask_for(article), bank) for line in chapter]
        except EditionHeld:
            bank.record(slot, key, order, 'held', article, reason='editorial_hold', category='trend')
            known.add(key)
            misses.pop(key, None)
            result['held'] += 1
            continue
        except ProviderError as exc:
            result['new'] -= 1
            result['stopped'] = 'short_budget' if str(exc) == 'JA_NEWS_PREP_SHORT_LIMIT' else str(exc)
            log(f'JA_NEWS_PREP stop {exc}')
            break
        bank.record(slot, key, order, 'ready', article, category='trend')
        known.add(key)
        misses.pop(key, None)
        banked.append(article.edition.title)
        result['ready'] += 1
        route = dict(article.retrieval).get('route', '')
        log(f'JA_NEWS_PREP trend ready {term} lines={len(lines)} route={route}')
        if route == 'publisher_fallback':
            result['fallback'] = result.get('fallback', 0) + 1
    return result


def decline_all(bank, slot, pickups):
    for pickup in pickups:
        bank.decline(slot, pickup)


def deepen(bank, slot, ask_for, *, clock=time.time, count=len(DEEP_AT), min_chapters=3, log=print, get=None,
           max_tries=14, trend_links=None, fetch_primary=None):
    """Promote banked stories into the slot's deep dives.

    Stories are taken one per Yahoo category while possible, those already holding more
    reports first. With ``get``, reports of the same event by other publishers are added
    from Yahoo News search. A story needs at least two sources, and is promoted only if at
    least ``min_chapters`` chapters pass the editor, including the opening account and
    Ray's reasoned view. Otherwise it stays short news. ``max_tries`` bounds one run."""
    have = len(bank.deep(slot, 0))
    result = dict(have=have, written=0, declined=0, stopped=None)
    candidates = [c for c in bank.candidates(slot) if deep_suitable(c[2]) and (get or len(c[2].source_sections) >= 2)]
    candidates.sort(key=lambda c: -min(len(c[2].source_sections), 2))
    # Two pickups can lead to the same report; it is tried, and declined, once.
    twins = {}
    for pickup, _, article in candidates:
        twins.setdefault(article.edition.url, []).append(pickup)
    deep_urls = {a.edition.url for _, a in bank.deep(slot, 0)}
    candidates = [c for c in candidates if twins[c[2].edition.url][0] == c[0] and c[2].edition.url not in deep_urls]
    used = bank.deep_categories(slot)
    ordered = [c for c in candidates if c[1] not in used and not used.add(c[1])]
    ordered += [c for c in candidates if c not in ordered]
    for tries, (pickup, category, article) in enumerate(ordered):
        if have >= count:
            break
        if tries >= max_tries:
            result['stopped'] = 'tries'
            break
        if clock() >= slot - STOP_BEFORE:
            result['stopped'] = 'deadline'
            break
        deep = planned_feature(replace(article, planned_minutes=DEEP_MINUTES), slot=slot)
        try:
            ask = ask_for(deep)
            if same_event(deep, [a for _, a in bank.deep(slot, 0)], bank.ask(deep, ask)) >= 0:
                decline_all(bank, slot, twins[article.edition.url])
                result['declined'] += 1
                log(f'JA_NEWS_PREP deep same event {article.edition.title}')
                continue
            if get is not None:
                try:
                    links = (trend_links or {}).get(trend_key(deep.trend)[6:], ()) if deep.trend_observation else ()
                    wider = widen(deep, get, clock(), bank.ask(deep, ask), links=links, fetch_primary=fetch_primary)
                except SourceBusy as exc:
                    # Not a one-source story, just an unanswered search: try it again next run.
                    log(f'JA_NEWS_PREP deep source busy {exc.url} limited={exc.limited}')
                    if exc.limited:
                        result['stopped'] = 'source_busy'
                        break
                    continue
                except (ValueError, OSError, KeyError, TypeError):
                    wider = deep
                if wider is not deep:
                    log(f'JA_NEWS_PREP deep sources {len(deep.source_sections)}->{len(wider.source_sections)} {article.edition.title}')
                    deep, ask = wider, ask_for(wider)
            if len(deep.source_sections) < 2:
                decline_all(bank, slot, twins[article.edition.url])
                result['declined'] += 1
                log(f'JA_NEWS_PREP deep one source {article.edition.title}')
                continue
            speech_store = getattr(bank, 'speech_store', None)
            judge = getattr(bank, 'perspective_judge', None) if getattr(bank, 'luna_only', False) is True else None
            learn = judge is not None and getattr(bank, 'learn_failures', False) is True
            if speech_store is not None:
                from ravora.ray_speech import plan_article, prepared
                deep = plan_article(speech_store, slot, deep, perspective_judge=judge, learn_failures=learn)
            chapters = list(paragraphs(deep, ask, bank))
            if judge is not None and len(chapters) >= min_chapters:
                from ravora.ray_perspectives import review
                rejected = bank.rejection_handler(deep) if learn else None
                lines = [line for chapter in chapters for line in chapter]
                if not review(deep, lines, judge, rejected=rejected):
                    raise EditionHeld(deep)
                if getattr(bank, 'require_feature_audit', False):
                    from ravora.llm.jev.features import seal
                    seal(bank, deep, lines)
        except EditionHeld:
            decline_all(bank, slot, twins[article.edition.url])
            result['declined'] += 1
            log(f'JA_NEWS_PREP deep declined {article.edition.title} source verification')
            continue
        except ProviderError as exc:
            result['stopped'] = str(exc)
            log(f'JA_NEWS_PREP deep stop {exc}')
            break
        kinds = {line.check.split('/')[1] for chapter in chapters for line in chapter}
        names = {line.check.split('/')[2].split('-')[0] for chapter in chapters for line in chapter}
        if len(chapters) < min_chapters or 'what' not in names or 'ray' not in names or not {'report', 'view'} <= kinds:
            decline_all(bank, slot, twins[article.edition.url])
            result['declined'] += 1
            log(f'JA_NEWS_PREP deep declined {article.edition.title} chapters={len(chapters)}')
            continue
        have += 1
        bank.promote(slot, pickup, have, deep)
        if speech_store is not None:
            prepared(speech_store, slot, deep, [line for chapter in chapters for line in chapter])
        result['written'] += 1
        log(f'JA_NEWS_PREP deep {have} {article.edition.title} chapters={len(chapters)} category={category}')
    result['have'] = have
    return result


def prepare_additions(bank, slot, ask_for, deadline):
    """Add independently reviewed passages to short deep dives. No on-air writes."""
    from ravora.japanese_news_edit import expanded, revise
    from ravora.japanese_news_desk import _paragraphs

    def missing(*_):
        raise LookupError

    def time_left():
        return time.monotonic() < deadline and time.time() < slot - 240

    if not time_left():
        return 0
    count = count_regular = 0
    deep = bank.deep(slot, slot)
    # 深掘りを優先し、残りの時間と短報枠で通常解説を補う。
    extra = bank.ready(slot, slot) if len(deep) >= len(DEEP_AT) or time.time() >= slot - 3600 else []
    for position, (_, article) in enumerate((*deep, *extra)):
        if not time_left():
            break
        try:
            base = revise(article, _paragraphs(article, missing, bank))
            if not article.planned_minutes and count_regular >= 20:
                break
            writer = ask_for(article)
            def write(*args):
                if not time_left():
                    raise LookupError
                return writer(*args)
            corner = {0:'design', 1:'switch'}.get(position) if len(deep) >= len(DEEP_AT) else None
            added = len(expanded(article, base, bank, write, corner=corner)) - len(base)
            count += added
            if not article.planned_minutes:
                count_regular += added
        except (EditionHeld, LookupError):
            continue
    return count


def news_writer(store, settings, model, slot):
    from ravora.conversation_series import budgeted_inquiry
    def ask_for(article):
        def ask(purpose, prompt, data, schema, tokens, temperature):
            turn = uuid.uuid4().hex
            news_stage = purpose
            radio = purpose.startswith('ja_radio_')
            extra = radio or (purpose == 'ja_deep_plan' and 'supplement_slot' in dict(article.retrieval)) or purpose in (
                                'ja_deep_dialogue_write', 'ja_deep_dialogue_review',
                                'ja_deep_angle_plan', 'ja_deep_angle_write', 'ja_deep_angle_review')
            if extra:
                from ravora.japanese_news_bank import request_key
                key = request_key(purpose, prompt, data, schema, tokens, temperature)
                if not article.planned_minutes:
                    purpose = 'ja_news_write' if purpose.endswith('_write') else 'ja_news_review'
                turn = f'ja-extra-{slot}-{article.source_revision}-{key}'
                if getattr(store,'luna_only',False) is True:
                    turn = store.extra_turn(slot,turn)
            try:
                store.start(turn, 'series-preparation:ja', article.topic_key, usage_session=f'ja-news-prep-{slot}')
            except sqlite3.IntegrityError:
                if not extra:
                    raise
                # An interrupted/unknown prior request must not be sent again.
                raise LookupError from None
            try:
                value = budgeted_inquiry(store, settings, model, turn, purpose, prompt, data, schema, tokens, temperature,
                                         news_prep_slot=slot, compact=radio, news_stage=news_stage)
            except Exception as exc:
                store.finish(turn, '', 'held', dict(reason=str(exc) if isinstance(exc, ProviderError) else type(exc).__name__))
                raise
            store.finish(turn, '', 'prepared', dict(article_url=article.edition.url, purpose=purpose))
            return value
        return ask

    return ask_for


def duration_key(slot, text, engine=None):
    from hashlib import sha256
    from ravora.ray_v2_voice import INTONATION, PITCH_RATIO, RATE, SEMITONES
    from ravora.aivis_voice import KANON_STYLE
    if (engine or os.environ.get('RAVORA_TWITCH_JA_TTS')) == 'irodori':
        from ravora.irodori_protocol import VOICE
        profile = (slot, VOICE, 48000, text)
    else:
        profile = (slot, KANON_STYLE, RATE, SEMITONES, PITCH_RATIO, INTONATION, text)
    return 'ja-duration-' + sha256(json.dumps(profile, ensure_ascii=False).encode()).hexdigest()


def measured_chunks(store, slot):
    with store.connect() as db:
        rows = db.execute("""SELECT id,status,metrics FROM conversation_turns
            WHERE usage_session=? AND viewer='ray-ja-duration'""", (f'ja-news-prep-{slot}',))
        return {key: json.loads(metrics).get('seconds') if status == 'prepared' else None
                for key, status, metrics in rows}


def measure_voice(store, settings, bank, slot, deadline):
    """事前原稿の音声秒数だけを記録。失敗・中断済みの同一チャンクを再送しない。"""
    from tempfile import TemporaryDirectory
    import wave
    import numpy as np
    from ravora.aivis_voice import KanonSpeech
    from ravora.ray_emotion import news_chunks

    if settings.twitch_ja_tts == 'irodori':
        from ravora.irodori_speech import IrodoriSpeech
        voice = IrodoriSpeech(settings)
    elif settings.twitch_ja_tts == 'aivis':
        voice = KanonSpeech(settings)
    else:
        return dict(reason='voice_profile')
    voice.enable_ray_v2()
    voice.tail_socket = None
    voice.gpu_required = 'ja'
    voice.timeout = min(8, voice.timeout)
    known = measured_chunks(store, slot)
    count = 0
    with TemporaryDirectory() as tmp:
        path = Path(tmp)/'duration.wav'
        for _, data in news_chunks(bank, slot, settings.max_chunks):
            if time.monotonic() >= deadline or time.time() >= slot - 240:
                break
            text = data['current']
            key = duration_key(slot, text, settings.twitch_ja_tts)
            if key in known:
                continue
            try:
                store.start(key, 'ray-ja-duration', '', usage_session=f'ja-news-prep-{slot}')
            except sqlite3.IntegrityError:
                continue
            call = store.prepare_call(key,'tts','synthesize',dict(characters=len(text)),model=voice.voice,mode='local')
            store.call_state(call, 'dispatched', attempted=True)
            try:
                voice.create(text, path)
                with wave.open(str(path), 'rb') as wav:
                    seconds = wav.getnframes()/wav.getframerate()
                    if (wav.getframerate() != voice.sample_rate or wav.getsampwidth()!=2 or wav.getnchannels()!=1
                            or not 0 < seconds <= 25):
                        raise ProviderError('INVALID_TTS_RESULT')
                    samples = np.frombuffer(wav.readframes(wav.getnframes()), dtype='<i2')
                    if not np.any((samples >= 33) | (samples <= -33)):
                        raise ProviderError('SILENT_TTS_RESULT')
            except Exception as exc:
                code = str(exc) if isinstance(exc, ProviderError) else type(exc).__name__
                store.call_state(call,'failed',code=code)
                store.finish(key,'','held',dict(reason=code))
                return dict(measured=count,reason=code)
            store.call_state(call,'accepted')
            store.finish(key,'','prepared',dict(seconds=seconds))
            known[key] = seconds
            count += 1
            time.sleep(.1)
    return dict(measured=count)


def newsroom(stack, root, config, state, account, settings, slot, hour):
    """事前準備の生成と再編集、音声の計測を同じ原稿保管庫に固定する。"""
    from ravora.conversation import MemoryStore
    from ravora.luna_program import JapaneseProgram, local_settings, selected
    from ravora.providers import GeminiText
    from ravora.twitch_schedule import Slot
    window = Slot(slot, 'ja-19') if hour == 19 else None
    policy = selected(config,window,root)
    if not settings.api_enabled:
        raise SystemExit('text provider unavailable')
    if policy is not None:
        if (Path(root)/'state').resolve(strict=True) != Path(state).resolve(strict=True):
            raise ValueError('LUNA_LEDGER_MISMATCH')
        local = local_settings(replace(settings,comment_source='twitch',youtube_read_enabled=False)).validate()
        program = JapaneseProgram.open(state,window,policy,account=account)
        return local, program.store, program.preparation(stack), program.preparation_bank(local)
    if not settings.gemini_key:
        raise SystemExit('text provider unavailable')
    store = MemoryStore(account)
    store.scheduled_budget = True
    return settings, store, GeminiText(settings), Bank(state/'ja-news-bank.sqlite3', speech_store=store)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--config', type=Path, help='Studio TOML, defaults to studio.toml if present')
    p.add_argument('--hour', type=int, default=19)
    p.add_argument('--date', type=lambda v: datetime.strptime(v, '%Y-%m-%d').date(), help='slot date (JST); default today')
    p.add_argument('--state', type=Path, required=True, help='directory holding world_topics.sqlite3')
    p.add_argument('--account-db', type=Path, help='conversation.sqlite3 (budget ledger)')
    p.add_argument('--env-file', type=Path)
    p.add_argument('--measure-voice', action='store_true', help='Measure prepared speech with the local GPU voice')
    p.add_argument('--max-new', type=int, default=5, help='pickups to write in this run')
    p.add_argument('--max-ready', type=int, default=80, help='banked stories per slot')
    p.add_argument('--trends', type=Path, default=TREND_ARCHIVE,
                   help='hourly trend archive (google-hours/ and hours/)')
    p.add_argument('--max-trends', type=int, default=5, help='trends to write in this run')
    p.add_argument('--max-trend-searches', type=int, default=TREND_SEARCH_LIMIT, help='trend candidates to search in this run')
    args = p.parse_args()
    started = time.monotonic()
    from ravora.desk_show import NEWS_MINUTES, program_mode
    config_path = args.config or Path('studio.toml')
    root = config_path.resolve().parent
    config = tomllib.loads(config_path.read_text()) if args.config or config_path.is_file() else {}
    mode = program_mode(config) if args.hour == 19 else None
    if mode:
        from ravora.desk_sources import prepare as prepare_desk
        from ravora.twitch_schedule import Slot, PREPARE_SECONDS
        window = Slot(slot_start(args.date or datetime.now(JST).date(), args.hour), 'ja-19')
        args.state.mkdir(parents=True, exist_ok=True)
        preroll = time.time() >= window.start - PREPARE_SECONDS
        result = prepare_desk(args.state, window, mode, config, env=args.env_file, preroll=preroll)
        print('JA_DESK_PREP ' + json.dumps(dict(slot=window.start, program=mode, **result)))
        if mode != 'news_tier':
            return
    if not args.account_db or not args.env_file:
        p.error('News preparation requires --account-db and --env-file')
    from ravora.budget_status import scheduled_limits
    from ravora.japanese_primary import fetch_public
    from ravora.jev_models import SCHEDULED_MODELS
    from ravora.settings import load_settings
    from ravora.world_sources import fetch

    slot = slot_start(args.date or datetime.now(JST).date(), args.hour)
    settings = load_settings(args.env_file, mode='cloud', live_studio=True)
    settings = replace(settings, monthly_reply_llm_usd=scheduled_limits(settings)['reply_llm_usd'])

    args.state.mkdir(parents=True, exist_ok=True)
    with (args.state/'.ja-news-prep.lock').open('a') as lock, ExitStack() as stack:
        fcntl.flock(lock, fcntl.LOCK_EX)
        settings, store, model, bank = newsroom(stack, root, config, args.state, args.account_db,
                                                settings, slot, args.hour)
        ask_for = news_writer(store, settings, model, slot)
        now = time.time()
        result = prepare(bank, slot, paced(fetch), ask_for,
                         max_new=args.max_new, max_ready=args.max_ready, fetch_primary=fetch_public,
                         trends=recent_trends(args.trends, now), max_trends=args.max_trends,
                         trend_links=recent_links(args.trends, now), trend_aliases=recent_aliases(args.trends, now),
                         max_trend_searches=args.max_trend_searches,
                         deep_count=sum(m < NEWS_MINUTES for m in DEEP_AT) if mode == 'news_tier' else len(DEEP_AT))
        if args.hour == 19 and slot - START_BEFORE <= time.time() < slot - 240:
            try:
                from ravora.japanese_news_radio import prepare_radio
                result['extra_chapters'] = prepare_radio(bank, slot, ask_for, started + 11*60)
            except (ProviderError, sqlite3.Error, OSError, ValueError) as exc:
                result['extra_stopped'] = str(exc) if isinstance(exc, ProviderError) else type(exc).__name__
        if (mode == 'news_tier' and args.hour == 19 and not getattr(store,'luna_only',False)
                and (root/'news-feature.json').is_file()):
            try:
                from ravora.llm.news import prepare as prepare_features
                result['luna_features'] = prepare_features(
                    root, bank, store, settings, slot, min(started + 12*60, time.monotonic()+110))
            except Exception as exc:
                result['luna_features'] = ['fallback',type(exc).__name__]
        if args.measure_voice and args.hour == 19 and slot - START_BEFORE <= time.time() < slot - 240:
            deadline = min(started + 13*60, time.monotonic() + 120)
            if time.monotonic() < deadline:
                try:
                    result['voice'] = measure_voice(store, settings, bank, slot, deadline)
                except (OSError, ValueError, sqlite3.Error, ProviderError) as exc:
                    result['voice'] = dict(reason=type(exc).__name__)
        # The writer and editor have priority. Finish before the 18-minute unit timeout
        # and before the live newsroom starts. An expression outage cannot hold a story.
        if (args.hour == 19 and settings.jev_key and settings.jev_model == 'jev-1.14.0'
                and slot - START_BEFORE <= time.time() < slot - 130):
            from ravora.ray_emotion import prepare_news
            try:
                deadline = min(started + 16*60, time.monotonic() + min(120, slot-time.time()-130))
                result['expressions_prepared'] = prepare_news(store, settings, bank, slot, deadline)
            except Exception as exc:
                result['expressions_unavailable'] = type(exc).__name__
        if getattr(store,'luna_only',False):
            from ravora.luna_budget import status
            with store.connect() as db:
                result['luna_budget'] = status(db,model.limits,time.time())
    print('JA_NEWS_PREP_RESULT ' + json.dumps(dict(slot=slot,
          generation='luna' if getattr(store,'luna_only',False) else 'gemini', **result), ensure_ascii=False))
    busy_notice(args.state/'.ja-news-prep-busy.json', slot, result)


BUSY_RUNS = 2  # One refused run can be a blip; two in a row (40 minutes) needs a person.


def busy_notice(path, slot, result, send=None):
    """Notify once per slot when Yahoo has rate limited BUSY_RUNS runs in a row."""
    try:
        state = json.loads(path.read_text())
    except (OSError, ValueError):
        state = {}
    if state.get('slot') != slot:
        state = dict(slot=slot, runs=0, notified=False)
    if 'source_busy' in (result.get('status'), result.get('stopped')):
        state['runs'] += 1
    else:
        state['runs'] = 0
    if state['runs'] >= BUSY_RUNS and not state['notified']:
        if send is None:
            send = lambda message: print(message, file=sys.stderr) is None
        hour = datetime.fromtimestamp(slot, JST).strftime('%m/%d %H時')
        state['notified'] = bool(send(f'⚠️ RAVORA: {hour}枠の事前準備がYahoo!に{state["runs"]}回続けて制限されています（429/503）。'
                                      f'材料: {json.dumps(result.get("bank", {}), ensure_ascii=False)}'))
    path.write_text(json.dumps(state))
    return state


if __name__ == '__main__':
    main()
