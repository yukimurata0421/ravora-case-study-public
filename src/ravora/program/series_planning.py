"""Plan the next beat. The series still owns admission, interruption and playback."""

import re
import uuid

from ravora.article_reading import EditionHeld
from ravora.gemini_budget import LIMITS as GEMINI_LIMITS
from ravora.program.outline import (
    CARD,
    CHECK,
    GENERAL_CHECK,
    JOIN,
    JOIN_CHAT,
    NEWS,
    READING,
    READING_REVIEW,
    SHAPE,
    TOPIC_SECONDS,
    WORDS_OR_CHARS_PER_MINUTE,
    WRITE,
    SeriesOpening,
    estimated_seconds,
    read_outline,
    review_reading,
    topic_draft_schema,
)
from ravora.providers import ProviderError
from ravora.ray_character import (
    INTEREST_DESCRIPTIONS,
    OPENING_IDEAS,
    PROJECTS,
    SETTING,
    CharacterOpening,
    PublicOutput,
)
from ravora.ray_memory import character_source_allowed
from ravora.topic_inquiry import NEWS_READING, VOICE_GUIDE, from_fact


def prepare(series, parent, epoch, *, text_only=False, stream_reading=False):
    world = series.pipe.world_topics
    with series.lock:
        if (
            getattr(world, 'japanese_program', None) is not None
            and not getattr(world, 'trend_program', False)
            and not series.reading
            and not series._available_articles(world)
        ):
            raise ProviderError('SERIES_TOPIC_GOAL_REACHED')
        if series.in_depth() and not world.needs_topics() and not series.reading:
            series.prepared_readings.clear()
            raise ProviderError('SERIES_TOPIC_GOAL_REACHED')
        while not series.reading and series.prepared_readings:
            candidate = series.prepared_readings.popleft()
            if series.reading_current(candidate):
                series.reading, series.read_index = candidate, 0
                series.research_article = None
        if series.prepared_only and not series.reading:
            raise ProviderError('SERIES_WAITING_FOR_REVIEWED_READING')
    if (
        not getattr(series.pipe, 'upcoming_desk', None)
        and series.in_depth()
        and not series.reading
        and world.completed_topics
        and world.signal_readings
        and getattr(parent, 'stance', '') != 'signal'
    ):
        signal = series._available_signal(world, parent, epoch)
        if signal:
            try:
                return series._read_signal(world, signal, epoch, text_only)
            except (ProviderError, OSError):
                if not series._valid(epoch):
                    raise
                # A missed interlude must not delay the next substantive story.
                series.oversize_signals.update(
                    (s.poll, s.revision) for s in world.signal_readings.values() if s.poll == signal.poll
                )
    if (
        getattr(world, 'articles', ())
        or series.reading
        or series.research_article
        or series.pending_research
    ):
        articles = series._available_articles(world)
        with series.lock:
            if series.reading and not series.reading_current(series.reading):
                series.reading = None
                series.feature_audio.clear()
            if (
                not series.reading
                and not series.research_article
                and not articles
                and series.pending_research
            ):
                series.research_article = series.pending_research.popleft()
            research = series.research_article
            if (
                research
                and articles
                and not series.reading
                and getattr(world, 'needs_topics', lambda: False)()
            ):
                series.pending_research.append(research)
                series.research_article = research = None
        if series.clock() >= series.article_backoff:
            try:
                if not series.reading and research:
                    continued = series.article_current(research.edition.url) and series._research(
                        research, epoch
                    )
                    if not continued:
                        with series.lock:
                            if series._valid(epoch):
                                series.research_article = None
                if series.reading or articles:
                    return series._prepare_reading(articles, epoch, text_only, stream=stream_reading)
            except EditionHeld:
                if series.in_depth():
                    raise
                series.article_backoff = series.clock() + 30
            except (ProviderError, OSError) as exc:
                if not series._valid(epoch):
                    raise
                if series.lang == 'ja' and str(exc) == 'SERIES_NO_CURRENT_ARTICLE':
                    series.article_backoff = series.clock() + 1
                else:
                    series.article_backoff = series.clock() + (300 if 'LIMIT' in str(exc) else 30)
        if series.prepared_only:
            raise ProviderError('SERIES_WAITING_FOR_REVIEWED_READING')
    if series.awaiting_first_article or getattr(series.pipe, 'upcoming_desk', None):
        raise ProviderError('SERIES_WAITING_FOR_REVIEWED_READING')
    if series.in_depth() and world.needs_topics():
        signal = series._available_signal(world, parent, epoch) if world.signal_readings else None
        if signal:
            return series._read_signal(world, signal, epoch, text_only)
        raise ProviderError('SERIES_WAITING_FOR_REVIEWED_READING')
    if not getattr(world, 'signal_readings', None):
        return series._prepare_beat(parent, epoch, text_only=text_only)
    if series.clock() >= series.round_budget_retry_at:
        try:
            return series._prepare_beat(parent, epoch, text_only=text_only)
        except ProviderError as exc:
            if str(exc) not in GEMINI_LIMITS:
                raise
            series.round_budget_reason = str(exc)
            series.round_budget_retry_at = series.clock() + 300
    signal = series._available_signal(world, parent, epoch)
    if signal:
        return series._read_signal(world, signal, epoch, text_only)
    raise ProviderError(series.round_budget_reason)


def prepare_beat(series, parent, epoch, *, text_only=False):
    character = series.pipe.bridge.controller.character
    world = series.pipe.world_topics
    roundup = bool(getattr(getattr(world, 'opts', None), 'round_size', 0))
    stance = reason = ''
    follow = bool(
        parent
        and parent.next_question
        and (series.depth_limit is None or parent.depth + 1 < series.depth_limit)
        and parent.preparation != series.ended_parent
        and (not parent.offer or world.current(parent.offer))
    )
    pending_round = None
    agenda = ()
    skipped = 0
    if follow and roundup:
        if parent.offer:
            if series.rejected_outline[0] == parent.preparation:
                skipped = series.rejected_outline[1]
            agenda = parent.upcoming[skipped:]
            follow = bool(agenda or parent.sections)
        else:
            # Only a selected, available story can pre-empt an ordinary conversation.
            pending_round = series._round_choice(world, parent, epoch)
            follow = pending_round[0] is None
    if follow:
        topic, angle, offer = parent.topic, parent.angle, parent.offer
        stance = parent.stance
    else:
        with series.lock:
            recent = set(series.recent)
        if parent:
            recent.add(parent.topic)
        with character.lock:
            choices = [t for t in OPENING_IDEAS if t not in recent]
            topic = character.rng.choices(
                choices, weights=[max(0.2, character.opening_interests.get(t, 0.5)) for t in choices]
            )[0]
            angle = character.rng.choice(OPENING_IDEAS[topic])
            opening = CharacterOpening(topic, angle)
            if world and not roundup:
                unavailable = {rev for rev, holds in series.held_revisions.items() if holds >= 3}
                opening = world.choose(opening, character, exclude=unavailable)
        offer = getattr(opening, 'offer', None)
        if roundup:
            offer, stance, reason = pending_round or series._round_choice(world, parent, epoch)
        if offer and (not parent or offer != parent.offer):
            topic, angle = offer.fact.category, ''
        else:
            offer = None
    if stance == 'signal':
        return series._read_signal(world, offer, epoch, text_only)
    record = {}
    used = ()
    remaining = ()
    if offer:
        inquiry = from_fact(offer.fact)
        used = parent.observations if follow else ()
        # A new reading may revisit a known fact, but it cannot present it as a new discovery.
        choices = [k for k in inquiry.questions() if stance or k not in used]
        if not choices:
            raise ProviderError('SERIES_TOPIC_EXHAUSTED')
        preferred = series.round_checks.get(offer.revision)
        if follow:
            preferred = inquiry.choose_for(parent.next_question)
            if stance:
                preferred = parent.next_check if parent.sections else agenda[0].check
        key = preferred if preferred in choices else choices[0]
        used = used if key in used else (*used, key)
        remaining = tuple(k for k in choices if k not in used)
        record = inquiry.inspect(key)
        if stance:
            record['other_verified_details'] = {
                k: inquiry.checks[k] for k in inquiry.questions() if k != key
            }
    step = agenda[0] if agenda else None
    takes = parent.reviewed_takes if stance and follow else ()
    seconds = parent.prepared_seconds if stance and follow else 0.0
    upcoming = agenda[1:]
    data = {
        'language': series.lang,
        'persona': SETTING,
        'interest': topic if offer else PROJECTS.get(topic, topic),
        'starting_point': angle,
        'verified_record': record,
        'previous_lines': parent.lines if follow else (),
        'open_question': step.question if step else parent.next_question if follow else '',
    }
    trail = parent.questions_asked if follow else ()
    data['questions_already_explored'] = trail
    if offer:
        # The What-If Notebook is a format for imaginative play. It is not source material.
        data.pop('persona')
        data['public_character_interests'] = INTEREST_DESCRIPTIONS
        data['finding_to_say'] = inquiry.anchors(key)
        data['available_followup_checks'] = remaining
    turn = uuid.uuid4().hex
    series.store.start(
        turn,
        'series-preparation:' + series.lang,
        'Prepare next public conversation',
        usage_session=series.pipe.inbox.session,
    )
    try:
        if stance and stance != 'brief' and (parent.sections if follow else len(inquiry.questions()) >= 4):
            beat = series._long_topic(
                turn, epoch, topic, angle, offer, stance, reason, key, parent if follow else None, text_only
            )
            series.store.finish(
                turn,
                '',
                'text_validated' if text_only else 'prepared',
                dict(parent=beat.parent, depth=beat.depth, revision=offer.revision, stance=stance),
            )
            return beat
        style = WRITE + ' ' + VOICE_GUIDE
        if not offer:
            style += (
                ' Keep technical ideas explicitly hypothetical. Do not claim you tested a device, '
                'or that all people or languages react the same way. Use a specific example you can '
                'carry forward even if the listener missed the previous turn.'
            )
        if offer:
            style = (
                NEWS
                + ' '
                + VOICE_GUIDE
                + (
                    ' Speak as Ray, curious and conversational, in the supplied language. Aim for three or four spoken lines; '
                    'Use a third line to finish the thought if it needs one. Make question name the point of THIS beat. '
                    'In the first two, name the work/event and say the selected checked finding out loud. '
                    'The first pair should stand on its own even on a continuation. Name the work or its specific theme '
                    'song in every pair; a contributor’s name alone cannot identify the work. Base your take on the relationship '
                    'between those facts. A film credit allows discussing who does what; never describe or imagine '
                    'a scene, how the song sounds or where it plays. Put one example of the specified finding_to_say '
                    'in the first two lines. The last lines can explore a distinction or a concrete implication. '
                    'available_followup_checks contains labels for later research; do not supply their answers here. '
                    'If a new question leads to one of these labels, put it only in next_question; otherwise '
                    'leave next_question empty. Write any question as an actual sentence in the spoken language, never '
                    'as a field name. Never repeat a question already explored. No greeting or stage directions.'
                )
            )
        if series.lang == 'ja':
            style += ' Use natural spoken Japanese, usually 35–55 characters per line.'
            if offer:
                style += (
                    ' 友達に今わかったことを話す声で。「作品の深み」「気になるところです」だけで終わらず、'
                    '一文目で作品と発表を、二文目で何がひっかかったかを。三文目では、これから作品に触れるときに'
                    'どんな言葉・視点・担当の違いに注目したいか、その理由を一つ話して。過去に聴いた、以前はこう思った'
                    'という回想を作らない。書き下ろしもタイアップになりうる。未試聴の作品の音や映像は補わない。'
                )
        schema = SHAPE
        if stance:
            schema = topic_draft_schema(inquiry.questions(), follow)
            data.pop('available_followup_checks')
            data['own_editorial_choice'] = (
                dict(stance=stance, reason=reason) if not follow else {'stance': stance}
            )
            data['check_for_this_turn'] = key
            data['already_said'] = takes
            data['purpose_of_this_turn'] = step.move if step else 'opening reaction'
            data['remaining_questions'] = [s.question for s in upcoming]
            # Budget this turn against the remaining story, never pad a thin story to fill it.
            slots = len(upcoming) + 1 if follow else 7
            turn_seconds = max(20, min(53, (TOPIC_SECONDS - seconds) / slots))
            data['approximate_length_this_turn'] = (
                f'{round(turn_seconds * WORDS_OR_CHARS_PER_MINUTE[series.lang] / 60)} '
                + ('Japanese characters' if series.lang == 'ja' else 'English words')
            )
            style = (
                VOICE_GUIDE
                + """
Speak casually in the requested language. This is one part of a roughly five-minute conversation about
one news item. Write four to six comfortable spoken sentences, each its own line. Use the approximate
length for THIS turn. Give your idea room: take one concrete example or distinction a step further. In the first two, name the
subject, say the specific checked detail, and tell us what caught your attention. The first line may be
replayed alone as a recap, so keep it under 75 Japanese characters or 135 English characters. Think
through what that detail changes in how you see the subject. For a continuation answer open_question
using the cited detail; an interpretation can refer to a fact the listener already heard. The editorial reason is inspiration. Only verified_record supplies facts.
Use a cited preview as a dated snapshot. When opening a scheduled matchup whose record has scheduled_date,
give that date once as the scheduled game day. Do not position it as still upcoming or announce a result.
Use digits for measurements. A listing cannot establish what happened. A score cannot establish tactics.
Keep questions about things you have not seen open. No invented details, favourite memories, or
stock lines about not having enough data. For an unmoved take name the specific contrast you personally
care about. Say why it matters. Never say field names, scheduled pair, series tally, or describe the research, the calendar as a
document, or your writing instructions. Write in everyday language. 資料や数字への感想ではなく、そこに載った
出来事を話して。「記録には～と記されています」「気になります」を繰り返さず、日常の話し言葉で
その違いのどこが面白いのかを一つ具体的に説明して。次に確かめたいことが残っていたら自然な疑問を一つ。英語の項目名を発話しない。
In the opening, use outline to propose six to eight subsequent, genuinely different questions if this
subject warrants it. For a rich story, spread the conversation over the different checked details. Do not
spend several beats on synonyms for the opening feeling. Compare distinct observations before revisiting
one. Every step must be intelligible if the preceding question is skipped. A thin subject may finish early. Tie each question to one of the
actual check keys. Plan an emotional reaction, the evidence that explains it, another plausible reading
and something you personally hope for. Choose the order and the actual thoughts yourself; finish with a
specific wish or a detail that could change your mind. Questions are private editorial cues, not claims.
In a continuation, answer THIS question; connect to the last thought without reciting the title and
summary like a bulletin. Introduce an intelligible angle early so a newcomer can join. You may compare
hypothetical possibilities or express a wish tied to this event. Make it audible as YOUR wish. Never
invent play, scenes, intentions or eyewitness memories. Do not turn the whole story into an analogy.
Set finish_topic true only if this subject has no more distinct, grounded angles worth pursuing."""
            )
            if stance == 'brief':
                schema = {
                    'type': 'object',
                    'properties': {k: SHAPE['properties'][k] for k in ('question', 'lines')},
                    'required': ['question', 'lines'],
                }
                data.pop('approximate_length_this_turn')
                style = (
                    VOICE_GUIDE + ' Give one short, conversational take in the requested language. '
                    'Use two or three lines. Name the subject and the checked detail early. Keep the first '
                    'line within 75 Japanese or 135 English characters for spoken recall. Say in your own '
                    'words what you make of that detail, why it leaves you cool, or one specific question '
                    'it raises. A neutral reaction is fine. For a dated listing describe only what was '
                    'announced. Never invent an outcome, a reason it trended or a preference to fill time. '
                    'Only verified_record is factual evidence. Put the angle in question.'
                )
        if not stance:
            style += (
                ' Speak to someone beside you. Start with the subject and the detail. Then stay with it '
                'long enough to say what it lets you distinguish, choose or picture and why. Put that '
                'interpretation in the spoken lines. A follow-up question can live in next_question. '
                'Finish on the thought itself. Public character interests are tastes, never evidence; '
                'do not borrow an analogy from that list. Show what a difference means to you by contrasting '
                'two specific ways to look at this subject. If related_observation is supplied, you can use it '
                'alongside the main finding. Keep the second detail for later if it adds nothing. '
                '普段の話し言葉で、最後は何を比べたいか、'
                '自分ならどこを見るか、どちらを選ぶかなど、具体的な中身まで言って着地する。'
            )
        if offer and offer.fact.kind == 'rematch_preview':
            style += (
                ' Attribute the win count in the opening pair to the pregame preview. Say who was '
                'level going into the game; no current series standing or game result was supplied.'
            )
        if offer and not follow:
            style += NEWS_READING
        draft = series._request(
            turn, 'series_write', style, data, schema, 2400 if stance and not follow else 1600, 0.88
        )
        if not isinstance(draft, dict):
            raise ProviderError('SERIES_EMPTY')
        lines = draft.get('lines')
        if (
            not isinstance(lines, list)
            or not (2 if offer else 3) <= len(lines) <= min(6, series.settings.max_chunks)
            or not all(
                isinstance(x, str) and 4 <= len(x) <= 400 and character_source_allowed(x) for x in lines
            )
            or len(set(lines)) != len(lines)
            or not draft.get('question')
            or not all(
                isinstance(draft.get(k), str)
                and len(draft[k]) <= 350
                and (not draft[k] or character_source_allowed(draft[k]))
                for k in (('question',) if stance else ('question', 'next_question'))
            )
        ):
            raise ProviderError('SERIES_INVALID_DRAFT')
        if stance and stance != 'brief' and not follow:
            upcoming = read_outline(draft.get('outline'), inquiry.questions(), draft['question'])
        if step:
            if type(draft.get('finish_topic')) is not bool:
                raise ProviderError('SERIES_INVALID_DRAFT')
            if draft['finish_topic']:
                upcoming = ()
        if offer:
            lines = [inquiry.voice_text(key, line, series.lang) for line in lines]
            draft['lines'] = lines
            if (
                offer.fact.kind == 'film_theme'
                and series.lang == 'ja'
                and not inquiry.names_film(' '.join(lines[:2]))
            ):
                raise ProviderError('SERIES_JOIN_UNCLEAR')
            if not inquiry.audible_check(key, dict(checked=lines[:2], perspective=lines)):
                raise ProviderError('SERIES_MISSING_OBSERVATION')
        if offer and any(
            re.search(r'\b(?:[a-z]+_[a-z_]+|verified record|series themes)\b|シリーズ\s*themes', line, re.I)
            for line in lines
        ):
            raise ProviderError('SERIES_GROUNDING_HOLD')
        if stance and not follow and len(lines[0]) > (75 if series.lang == 'ja' else 135):
            raise ProviderError('SERIES_JOIN_UNCLEAR')
        for line in lines:
            PublicOutput.validate({'speech': line, 'expression': 'neutral', 'motion': 'none'}, limit=400)
        if not series._valid(epoch):
            raise ProviderError('SERIES_SUPERSEDED')
        review = CHECK if offer else GENERAL_CHECK
        review_data = dict(language=series.lang, spoken=lines, previous_lines=data['previous_lines'])
        if not offer:
            review += (
                ' Reject unsupported explanations of how the physical world, plants, animals, or devices behave, or claims about real people, without '
                'evidence, including supposed test results. It is fine to propose and explore a design '
                'or an experiment, explicitly as an idea. Use only spoken lines for the decision.'
            )
        if offer:
            review += (
                ' Treat ONLY verified_record as evidence. Check the draft line by line. Reject an '
                'assertion about music, arrangement, a scene, ending, timing, motives or plot absent '
                'from the record, even when softened with an adjective or embedded in a comparison. '
                'Reject imaginative tangents. Personal interpretation of a title or distinction between '
                'two credits is fine. Reject generic praise, a mere restatement of the news, or a claim that '
                'listening changed without specifying how. There must be a concrete contrast, question or '
                'interpretation explained in speech. The first two lines must tell the event and the checked finding.'
            )
            if stance and offer.fact.kind == 'broadcast_listing':
                review = (
                    GENERAL_CHECK
                    + ' Review a conversation about a dated listing. Use only verified_record for facts. '
                    'Accept personal curiosity or disinterest when the first two lines identify the '
                    'subject and tie the reaction to a specific verified detail. A clock crossing midnight, '
                    'two scheduled airings, or contrasting previous league scores can be that detail. '
                    'Reject an invented detail, a claim that a scheduled event occurred, or a premise '
                    'about what aired in a time slot. A schedule contains no match venue. Reject a named '
                    'stadium for a match, unsupported rivalry or tactics. An explicitly open question is fine. '
                    'Differentiate impressions from claims about a programme or an audience.'
                )
            elif stance:
                review += (
                    ' A schedule contains no match venue. Reject any claim locating a match at a named '
                    'stadium. Prior scores cannot establish rivalry, style of play or tactics. Distinguish '
                    'Ray wondering about those things from a factual assertion. For a clock-based take '
                    'the listener should hear the actual times or what is unusual about them.'
                )
            review += (
                ' Reject reading out metadata labels or a reason that boils down to missing information. '
                'An ordinary time slot alone is not a reason for disinterest. On a continuation accept '
                'a previously mentioned fact as context if the checked finding adds a new distinction.'
            )
            review_data = {
                'language': series.lang,
                'verified_record': record,
                'spoken': lines,
                'previous_lines': data['previous_lines'],
            }
        if stance:
            review_data.update(earlier_takes=takes, purpose=data['purpose_of_this_turn'])
            review += (
                ' Earlier takes are only for checking novelty. Hold a paraphrase of an earlier '
                'take even if it ends with a different question. Reusing a verified detail for a '
                'different judgment is fine. A hypothetical alternative or an explicit personal '
                'hope about the event is allowed. Never accept an imagined detail as an event '
                'or a prediction as a confirmed result. For a wish the listener must hear what '
                'Ray wants and why. For a feeling the listener must hear what prompted it.'
            )
        if offer and not follow:
            review += (
                ' For the opening, check that a listener can tell the reported fact or dated plan '
                'from Ray’s own reaction. Hold a lead that turns an announcement into a result.'
            )
        verdict = series._request(
            turn, 'series_check', review + READING_REVIEW, review_data, READING, 384, 0
        )
        review_reading(verdict, lines)
        if stance:
            if verdict['take'].strip().casefold() in (t.casefold() for t in takes):
                raise ProviderError('SERIES_PERSPECTIVE_HOLD')
            takes = (*takes, verdict['take'].strip())
        listener_rule = JOIN if offer else JOIN_CHAT
        if stance:
            listener_rule += (
                ' A specific reason why Ray is unmoved is equally valid. Extract that concrete '
                'aspect as focus. For scheduled events accept a named team or clearly named show.'
            )
        card = series._request(turn, 'series_listener', listener_rule, {'lines': lines[:2]}, CARD, 240, 0)
        snippets = tuple(card.get(k) for k in ('subject', 'focus')) if isinstance(card, dict) else ()
        if (
            len(snippets) != 2
            or any(
                not isinstance(x, str)
                or not 2 <= len(x.strip()) <= 96
                or not any(x in line for line in lines[:2])
                for x in snippets
            )
            or snippets[0] == snippets[1]
        ):
            raise ProviderError('SERIES_JOIN_UNCLEAR')
        if (
            offer
            and offer.fact.kind == 'film_theme'
            and series.lang == 'ja'
            and not inquiry.names_film(snippets[0])
        ):
            # The blind listener may have correctly named a musician but missed which work this is about.
            if inquiry.names_film(snippets[1]):
                snippets = snippets[::-1]
            else:
                raise ProviderError('SERIES_JOIN_UNCLEAR')
        if offer and snippets[1].strip(' 「」『』“”.。') in (
            offer.fact.title,
            offer.fact.composer,
            *offer.fact.participants,
        ):
            raise ProviderError('SERIES_JOIN_UNCLEAR')
        if (
            offer
            and offer.fact.kind == 'film_theme'
            and any(offer.fact.title in line for line in lines[:2])
        ):
            # The song can identify the story for the editor. On screen keep the work's spoken title.
            snippets = offer.fact.title, snippets[1]
        clips, rendered_seconds = series._render(turn, lines, epoch, text_only)
        question = data['open_question'] or draft['question']
        trail = (*trail, question)[-8:]
        next_question = '' if stance else draft['next_question'].strip()
        next_check = ''
        if offer:
            # A companion observation already spoken cannot supply a fresh beat on the next turn.
            covered = tuple(
                k for k in remaining if inquiry.anchors(k) and inquiry.audible_check(k, {'checked': lines})
            )
            used += covered
            remaining = tuple(k for k in remaining if k not in covered)
            if stance:
                seconds += rendered_seconds if clips else estimated_seconds(lines, series.lang)
                # An observation already heard is only useful again for a new personal reading.
                upcoming = tuple(
                    s
                    for s in upcoming
                    if (s.move != 'observation' or s.check not in used)
                    and s.question.casefold() not in (q.casefold() for q in trail)
                )
                if seconds >= TOPIC_SECONDS - 30 and len(upcoming) > 1:
                    upcoming = upcoming[-1:]
                if upcoming:
                    next_check, next_question = upcoming[0].check, upcoming[0].question
            else:
                proposed = inquiry.choose_for(next_question)
                if next_question and proposed in remaining:
                    next_check = proposed
                else:
                    next_question = ''
        if next_question.casefold() in (q.casefold() for q in trail):
            next_question = ''
        beat = SeriesOpening(
            topic,
            angle,
            preparation=turn,
            parent=parent.preparation if follow else '',
            depth=parent.depth + 1 if follow else 0,
            offer=offer,
            question=question,
            next_question=next_question,
            questions_asked=trail,
            listener_card=snippets,
            observations=used,
            stance=stance,
            next_check=next_check if next_question else '',
            upcoming=upcoming,
            reviewed_takes=takes,
            prepared_seconds=seconds,
            lines=tuple(lines),
            clips=tuple(clips),
        )
        series.store.finish(
            turn,
            '',
            'text_validated' if text_only else 'prepared',
            dict(
                parent=beat.parent,
                depth=beat.depth,
                revision=offer.revision if offer else None,
                stance=stance,
            ),
        )
        return beat
    except Exception as exc:
        if (
            offer
            and isinstance(exc, ProviderError)
            and str(exc)
            in (
                'SERIES_JOIN_UNCLEAR',
                'SERIES_GROUNDING_HOLD',
                'SERIES_PERSPECTIVE_HOLD',
                'SERIES_MISSING_OBSERVATION',
                'SERIES_INVALID_DRAFT',
            )
            and series._valid(epoch)
        ):
            if step:
                # Drop this unheard angle, retaining the last accepted beat as the parent.
                series.rejected_outline = (parent.preparation, skipped + 1)
            else:
                series.held_revisions[offer.revision] += 1
        series.store.finish(
            turn,
            '',
            'held',
            dict(
                code=str(exc) if isinstance(exc, ProviderError) else type(exc).__name__,
                revision=offer.revision if offer else None,
                stance=stance,
            ),
        )
        raise
