"""Select and read a topic using the series history and available evidence."""

import uuid
from dataclasses import replace

from ravora.program.outline import (
    TOPIC_SECONDS,
    SeriesOpening,
    estimated_seconds,
    prepare_sections,
)
from ravora.providers import ProviderError
from ravora.ray_character import INTEREST_DESCRIPTIONS
from ravora.ray_memory import character_source_allowed
from ravora.topic_inquiry import from_fact


def long_topic(series, turn, epoch, topic, angle, offer, stance, reason, key, parent, text_only):
    if parent:
        sections = parent.sections
    else:

        def ask(purpose, prompt, data, schema, tokens, temperature):
            if not series._valid(epoch):
                raise ProviderError('SERIES_SUPERSEDED')
            return series._request(turn, purpose, prompt, data, schema, tokens, temperature)

        sections = prepare_sections(ask, from_fact(offer.fact), series.lang, key, stance, reason)
    if not series._valid(epoch):
        raise ProviderError('SERIES_SUPERSEDED')
    first, *later = sections
    clips, seconds = series._render(turn, first.lines, epoch, text_only)
    if text_only:
        seconds = estimated_seconds(first.lines, series.lang)
    seconds += parent.prepared_seconds if parent else 0.0
    trail = (*(parent.questions_asked if parent else ()), first.question)
    observed = tuple(dict.fromkeys((*(parent.observations if parent else ()), first.check)))
    reserve = (*(parent.upcoming if parent else ()), *first.followups)
    explored = {q.casefold() for q in trail}
    unique = {
        s.question.casefold(): s
        for s in reserve
        if s.question.casefold() not in explored and (s.move != 'observation' or s.check not in observed)
    }
    reserve = tuple(unique.values())[:3] if seconds < TOPIC_SECONDS - 30 else ()
    next_part = later[0] if later else None
    successor = next_part or (reserve[0] if reserve else None)
    return SeriesOpening(
        topic,
        angle,
        preparation=turn,
        parent=parent.preparation if parent else '',
        depth=parent.depth + 1 if parent else 0,
        offer=offer,
        question=first.question,
        next_question=successor.question if successor else '',
        next_check=successor.check if successor else '',
        questions_asked=trail,
        observations=observed,
        upcoming=reserve,
        listener_card=first.card,
        reviewed_takes=(*(parent.reviewed_takes if parent else ()), first.take),
        prepared_seconds=seconds,
        stance=stance,
        lines=first.lines,
        clips=tuple(clips),
        sections=tuple(later),
    )


def available_signals(series, world, parent=None):
    with series.lock:
        pending = set(world.taken)
        for beat in (*series.ready, series.active, parent):
            offer = getattr(beat, 'offer', None)
            if offer:
                pending.add(offer.revision)
                if getattr(offer, 'members', ()):
                    pending.add(offer.poll_key)
    return [
        offer
        for offer in sorted(world.signal_readings.values(), key=lambda o: o.rank)
        if offer.revision not in pending
        and (offer.poll, offer.revision) not in series.oversize_signals
        and (series.lang != 'ja' or not offer.poll or offer.poll_key not in pending)
        and world.current(offer)
    ]


def available_signal(series, world, parent, epoch):
    if series._valid(epoch):
        return next(iter(series._available_signals(world, parent)), None)


def round_choice(series, world, parent, epoch):
    offers = tuple(o for o in world.snapshot if world.current(o))
    signal = (
        series._available_signal(world, parent, epoch) if getattr(world, 'signal_readings', None) else None
    )
    if signal and getattr(parent, 'stance', '') in ('drawn', 'unmoved', 'brief'):
        return signal, 'signal', ''
    identity = tuple(o.revision for o in offers)
    if identity != series.round_key:
        choices = []
        opening_checks = {}
        if offers:
            turn = uuid.uuid4().hex
            series.store.start(
                turn,
                'series-preparation:' + series.lang,
                'Choose regional conversation topics',
                usage_session=series.pipe.inbox.session,
            )
            item = {
                'type': 'object',
                'properties': {
                    'index': {'type': 'integer'},
                    'stance': {'type': 'string', 'enum': ['drawn', 'unmoved', 'brief']},
                    'reason': {'type': 'string'},
                    'opening_check': {'type': 'string'},
                },
                'required': ['index', 'stance', 'reason', 'opening_check'],
            }
            prompt = (
                'You are Ray planning how to talk about each independently checked record. '
                'Return every index exactly once in your preferred speaking order. For each, say what '
                'draws you in or leaves you cooler. If you feel neutral, choose brief and identify one '
                'specific detail or honest question you could mention in passing. Give your own reason. '
                'A less compelling aspect is not a dislike of people '
                'or fans. Do not invent memories, habits, a rivalry, results or why something is trending. '
                'You can be unfamiliar with a subject and still consider a specific detail. '
                'Talk about the subjects as a broadcaster. Keep sources and database design off air. '
                'Where prior results exist, explore what they make you wonder about the new matchup; '
                'do not extrapolate outcomes. Use the zero-based index. Consider differences: '
                'a concrete distinction you would like to follow. In opening_check copy the corresponding '
                'key from that record’s checks. Do not invent disinterest to fill a quota. Curiosity can start '
                'outside your usual interests. Give a concise reason in the requested language.'
            )
            try:
                result = series._request(
                    turn,
                    'round_selection',
                    prompt,
                    dict(
                        language=series.lang,
                        public_interests=INTEREST_DESCRIPTIONS,
                        current_interests=dict(series.pipe.bridge.controller.character.opening_interests),
                        records=[
                            dict(index=i, fact=o.fact.evidence(), checks=from_fact(o.fact).questions())
                            for i, o in enumerate(offers)
                        ],
                    ),
                    {'type': 'array', 'items': item},
                    1100,
                    0.65,
                )
                if not isinstance(result, list):
                    raise ProviderError('SERIES_ROUND_SELECTION')
                seen = set()
                for row in result:
                    idx = row.get('index') if isinstance(row, dict) else None
                    if (
                        type(idx) is int
                        and 0 <= idx < len(offers)
                        and idx not in seen
                        and row.get('stance') in ('drawn', 'unmoved', 'brief')
                        and isinstance(row.get('reason'), str)
                        and 1 <= len(row['reason']) <= 360
                        and character_source_allowed(row['reason'])
                    ):
                        choices.append((offers[idx].revision, row['stance'], row['reason']))
                        inquiry = from_fact(offers[idx].fact)
                        if row.get('opening_check') in inquiry.questions():
                            opening_checks[offers[idx].revision] = row['opening_check']
                        seen.add(idx)
                # The editor orders coverage. An omitted or malformed preference says nothing
                # about the character's feelings and must not remove an eligible record.
                choices.extend(
                    (o.revision, 'brief', '')
                    for i, o in sorted(enumerate(offers), key=lambda ix: ix[1].rank)
                    if i not in seen
                )
                series.store.finish(
                    turn,
                    '',
                    'prepared',
                    {
                        'round_selection': choices,
                        'eligible_revisions': identity,
                        'returned_count': len(result),
                        'rejected_count': len(result) - len(seen),
                        'unranked_count': len(offers) - len(seen),
                    },
                )
            except Exception:
                series.store.finish(turn, '', 'held', {})
                raise
        series.round_key, series.round_choices = identity, tuple(choices)
        series.round_checks = opening_checks
    with series.lock:
        pending = {b.offer.revision for b in series.ready if b.offer}
        covered = {b.offer.topic_key for b in series.ready if b.offer}
        covered.update(getattr(world, 'completed_topics', ()))
        if parent and parent.offer:
            pending.add(parent.offer.revision)
            covered.add(parent.offer.topic_key)
    for revision, stance, reason in series.round_choices:
        if revision not in pending and revision not in world.taken and series.held_revisions[revision] < 3:
            offer = next((o for o in offers if o.revision == revision), None)
            if offer and offer.topic_key not in covered and series._valid(epoch):
                return offer, stance, reason
    return (signal, 'signal', '') if signal else (None, '', '')


def signal_digest(series, world, first, epoch, text_only):
    from datetime import datetime

    from ravora.twitch_schedule import JST

    members = [
        first,
        *(
            o
            for o in series._available_signals(world)
            if o.poll == first.poll and o.revision != first.revision
        ),
    ][:3]
    stamp = datetime.fromtimestamp(first.observed, JST)
    lead = f'{stamp.hour}時{stamp.minute:02d}分に取得した、Xの日本のトレンドです。'
    turn = uuid.uuid4().hex
    series.store.start(
        turn,
        'series-preparation:ja',
        'Prepare regional trend digest',
        usage_session=series.pipe.inbox.session,
    )
    try:
        while members:
            caption = lead + '、'.join('「' + m.label + '」' for m in members) + '。'
            ranks = '、'.join(f'{m.rank}位' for m in members)
            close = f'この時刻の順位は、紹介した順に{ranks}です。次の更新でどんな名前が入るでしょうか。ここからは番組の話題に戻ります。'
            try:
                clips, seconds = series._render(turn, (caption, close), epoch, text_only)
            except ProviderError as exc:
                if str(exc) != 'SERIES_LINE_DURATION':
                    raise
            else:
                duration = estimated_seconds((caption, close), 'ja') if text_only else seconds
                if duration <= 30:
                    break
            members.pop()
        if not members:
            with series.lock:
                series.oversize_signals.add((first.poll, first.revision))
            raise ProviderError('SERIES_LINE_DURATION')
        if not series._valid(epoch) or not all(world.current(m) for m in members):
            raise ProviderError('SERIES_SUPERSEDED')
        if clips:
            key, timing, wav, pcm = clips[0]
            clips[0] = (key, {**timing, 'trend_caption': caption}, wav, pcm)
        digest = replace(first, message_id=first.poll_key, members=tuple(members))
        series.store.finish(
            turn,
            '',
            'text_validated' if text_only else 'prepared',
            dict(
                stance='signal',
                poll=first.poll,
                observed=first.observed,
                revisions=[m.revision for m in members],
            ),
        )
        return SeriesOpening(
            first.fact.category,
            '',
            preparation=turn,
            offer=digest,
            stance='signal',
            lines=(lead, close),
            local_caption=caption,
            clips=tuple(clips),
            prepared_seconds=duration,
        )
    except Exception as exc:
        series.store.finish(turn, '', 'held', dict(reason=type(exc).__name__))
        raise


def read_signal(series, world, offer, epoch, text_only):
    region = world.opts.x_region
    if series.lang == 'ja' and region == 'JP' and offer.poll:
        return series._signal_digest(world, offer, epoch, text_only)
    if series.lang == 'ja':
        location = {'JP': '日本', 'US': '米国', 'WORLD': '世界'}.get(region, '世界')
        lead = f'Xの{location}のトレンドから、一つ読みます。'
        first = f'{lead}「{offer.label}」。'
        if any(c.isdecimal() for c in offer.label):
            limit = '名前の中の数字が目に留まった。何を表す数字なのか、背景まで確かめてから話したいな。'
        elif '_' in offer.label:
            limit = '区切りのところでちょっと読み方に迷った。どういう場面で使う言葉なのかは、まだ分かっていません。'
        elif offer.label.startswith('#'):
            limit = (
                'タグを見かけると、誰がどんな場面で使ったのか知りたくなるね。そこはまだ分かっていません。'
            )
        else:
            limit = '名前を見ただけだと、今日はどうしてこの言葉なのか、私にはまだ分からないな。'
    else:
        location = {'JP': 'Japan', 'US': 'the United States'}.get(region, 'the world')
        lead = f"Here's a name on X's list of trends for {location}."
        first = f'{lead} {offer.label}.'
        if any(c.isdecimal() for c in offer.label):
            limit = (
                "The number caught my eye. I'd want to know what it refers to before making anything of it."
            )
        elif offer.label.startswith('#'):
            limit = "That tag makes me wonder how people are using it. I haven't confirmed the story behind it yet."
        elif ' ' in offer.label:
            limit = (
                "I can read the name. What I don't have yet is a specific piece of news to put beside it."
            )
        else:
            limit = "The name alone doesn't tell me why it came up today. That's the part I'd want to know."
    turn = uuid.uuid4().hex
    series.store.start(
        turn,
        'series-preparation:' + series.lang,
        'Read regional trend name',
        usage_session=series.pipe.inbox.session,
    )
    try:
        clips, seconds = series._render(turn, (first, limit), epoch, text_only)
        if not series._valid(epoch) or not world.current(offer):
            raise ProviderError('SERIES_SUPERSEDED')
        if clips:
            key, timing, wav, pcm = clips[0]
            clips[0] = (key, {**timing, 'trend_caption': first}, wav, pcm)
        beat = SeriesOpening(
            offer.fact.category,
            '',
            preparation=turn,
            offer=offer,
            stance='signal',
            lines=(lead, limit),
            local_caption=first,
            clips=tuple(clips),
            prepared_seconds=seconds or estimated_seconds((first, limit), series.lang),
        )
        series.store.finish(
            turn,
            '',
            'text_validated' if text_only else 'prepared',
            dict(revision=offer.revision, stance='signal'),
        )
        return beat
    except Exception:
        series.store.finish(turn, '', 'held', dict(revision=offer.revision, stance='signal'))
        raise
