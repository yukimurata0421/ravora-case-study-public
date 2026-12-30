"""Validate output, adjust pronunciation and pass complete sentences to synthesis."""

import re
import time
from copy import copy
from dataclasses import replace

from ravora import (
    session_window,
    spoken_taste,
    studio_take,
    viewer_dialogue,
    viewer_subject,
)
from ravora import viewer_recall as viewer_recall_search
from ravora.providers import ProviderError
from ravora.public_privacy import contact_details
from ravora.ray_character import PublicOutput
from ravora.spoken_language import (
    RecordedReply,
    fixed_reply,
    japanese_reply_parts,
    normalize_voice_name,
    readable,
    supports_pace,
    voice_at_pace,
)


def host_greeting_reply(comment, reply):
    """Avoid playing the host's isolated greeting twice on the studio mix."""
    greeting = re.fullmatch(
        r'(今日もよろしくね|今日もよろしく|こんにちは|こんばんは|おはよう)[。！？!?、\s]*', comment.strip()
    )
    if not greeting:
        return reply
    echo = re.match(re.escape(greeting[1]) + r'(?:[。！？!?、\s]+|$)', reply)
    if not echo:
        return reply
    answer = 'こちらこそ！' if 'よろしく' in greeting[1] else '来てくれてうれしいな。'
    return answer + reply[echo.end() :]


class SentenceBuffer:
    def __init__(self, limit=240):
        self.text = ''
        self.limit = limit

    def feed(self, delta, final=False):
        self.text += delta
        out = []
        while self.text:
            cut = None
            for match in re.finditer(r'[。！？]+[」』”]*|[.!?]+["\u201d\u2019\']*(?=\s)', self.text):
                prefix = self.text[: match.end()]
                if re.search(r'\b(?:Mr|Mrs|Ms|Dr|Prof|St|vs|etc)\.$', prefix, re.I) or re.search(
                    r'\b(?:[A-Za-z]\.){1,3}$', prefix
                ):
                    continue
                if match.end() <= self.limit:
                    cut = match.end()
                break
            if cut is None and len(self.text) > self.limit:
                cut = self.text.rfind(' ', 0, self.limit + 1)
                if cut < self.limit // 2:
                    cut = self.limit
            if cut is None:
                if not final:
                    break
                cut = len(self.text)
            sentence = self.text[:cut].strip()
            self.text = self.text[cut:].lstrip()
            if sentence:
                out.append(sentence)
        return out


def enqueue(generation, sentence):
    turn = generation.turn
    controller = turn.controller

    if (
        generation.call_timing is not None
        and isinstance(sentence, PublicOutput)
        and generation.decoder.structured
    ):
        generation.call_timing.setdefault(
            'validated_speech_ms', round((controller.clock() - turn.start) * 1000, 3)
        )
    if generation.speaker.get('world_offer'):
        from ravora.topic_inquiry import breath_groups, from_fact

        offer = generation.speaker['world_offer']
        if not controller.grounding_current(offer) or not isinstance(sentence, PublicOutput):
            turn.metrics['initiative_hold'] = 'WORLD_TOPIC_UNAVAILABLE'
            return
        focus = sentence.speech
        inquiry = from_fact(offer.fact)
        if focus not in inquiry.questions():
            turn.metrics['initiative_hold'] = 'WORLD_TOPIC_ABSTAINED'
            return
        lang = controller.s.language[:2]
        capacity = min(6, controller.s.max_chunks)
        turn.metrics['world_topic_choice'] = focus
        writer = getattr(generation, 'initiative_writer', None)
        if writer:
            account, _ = writer.write_inquiry(offer, focus, lang, capacity, None)
        else:
            account = turn.calls.inquiry(
                offer,
                'topic_composition',
                lambda book: controller.text.write_inquiry(offer, focus, lang, capacity, book),
            )
        if not account:
            turn.metrics['initiative_hold'] = 'WORLD_TOPIC_NO_ACCOUNT'
            return
        parts = [p for role in ('noticed', 'checked', 'perspective') for p in account[role]]
        parts = breath_groups(parts, lang, controller.s.max_chunks)
        if not parts:
            turn.metrics['initiative_hold'] = 'WORLD_TOPIC_INCOMPLETE_WORDING'
            return
        wording = ('' if lang == 'ja' else ' ').join(parts)
        if len(wording) > controller.s.max_reply_chars:
            turn.metrics['initiative_hold'] = 'WORLD_TOPIC_INCOMPLETE_WORDING'
            return
        if writer:
            approved, _ = writer.review_topic_thought(offer, wording, lang, None, focus=focus)
        else:
            approved = turn.calls.inquiry(
                offer,
                'topic_thought_check',
                lambda book: controller.text.review_topic_thought(offer, wording, lang, book, focus=focus),
            )
        turn.metrics['world_topic_review'] = bool(approved)
        if not turn.metrics['world_topic_review']:
            turn.metrics['initiative_hold'] = 'WORLD_TOPIC_THOUGHT_UNVERIFIED'
            return
        turn.metrics['world_topic_inquiry'] = dict(
            focus=focus,
            source=offer.fact.citation,
            observation=inquiry.inspect(focus),
            parts=parts,
            checked=account['checked'],
            perspective=account['perspective'],
        )
        turn.metrics['world_topic_reflection'] = wording
        sentence = replace(sentence, speech=wording)
    if (
        turn.brief
        and turn.ground
        and isinstance(sentence, PublicOutput)
        and turn.ground.repeats_board(sentence.speech)
    ):
        turn.metrics['initiative_hold'] = 'BOARD_OPENING_DUPLICATE'
        return
    if turn.session_mode and turn.eligible and turn.recall.get('clarified'):
        return
    if turn.metrics['first_sentence_ms'] is None:
        turn.metrics['first_sentence_ms'] = round((controller.clock() - turn.start) * 1000, 2)
    if not isinstance(sentence, PublicOutput):
        line = generation.checked_memory_output(sentence, turn.fallback)
        if line is not None:
            turn.put(turn.role_safe_text(line, turn.fallback))
        return
    turn.metrics.setdefault('public_output_ready_ms', round((controller.clock() - turn.start) * 1000, 2))
    if turn.voices:
        detected, confidence = generation.decoder.language_result
        use_model = detected in turn.voices and confidence >= turn.threshold
        language = generation.pinned_language or (detected if use_model else turn.fallback)
        turn.speech = turn.voices[language]
        if turn.typed_host and language == 'ja' and hasattr(turn.speech, 'viewer_reply'):
            turn.speech = copy(turn.speech)
            turn.speech.viewer_reply = True
        turn.metrics['tts_route'] = {
            'input_language': detected,
            'confidence': confidence,
            'threshold': turn.threshold,
            'fallback_language': turn.fallback,
            'language': language,
            'voice': turn.speech.voice,
            'decision': 'local_clear'
            if generation.pinned_language
            else ('model' if use_model else 'fallback'),
        }
    target = language if turn.voices else turn.fallback
    if not (turn.voices and generation.decoder.unsupported_language_requested):
        sentence = generation.checked_memory_output(sentence, target)
        if sentence is None:
            return
    if turn.twitch_viewer and not turn.claimed_role:
        from ravora.twitch_banter import echoed_heckle_reply

        wording = echoed_heckle_reply(turn.comment, sentence.speech, target)
        if wording != sentence.speech:
            if re.search(r'(?:^|[。！？!?]\s*)それ[、,\s]*もう', sentence.speech):
                turn.metrics['twitch_template_removed'] = True
            else:
                turn.metrics['twitch_heckle_echo_replaced'] = True
            sentence = replace(sentence, speech=wording)
    if turn.voices or (turn.initiative and getattr(turn.speech, 'local', False)):
        if turn.voices and generation.decoder.unsupported_language_requested:
            generation.pending = ('available', target)
            return
        if turn.voices:
            sentence = generation.normalize_name(sentence, target)
        if not readable(sentence.speech, target):
            if generation.speaker.get('world_offer'):
                turn.metrics['initiative_hold'] = 'WORLD_TOPIC_LANGUAGE'
                return
            generation.pending = ('repair', target)
            return
    requested_pace = turn.content_pace or generation.decoder.requested_pace
    if turn.voices and requested_pace and not viewer_subject.asked_subject(sentence.speech):
        sentence = generation.apply_pace(sentence, requested_pace, target)
        if not requested_pace.endswith('_and_answer'):
            generation.emit_speech(sentence)
            return
    if turn.twitch_viewer and viewer_subject.asked_subject(sentence.speech):
        generation.emit_speech(sentence)
        return
    if (
        turn.voices
        and generation.decoder.structured
        and not turn.initiative
        and not (turn.ground and turn.ground.bounded(turn.comment))
        and not (turn.session_mode and turn.eligible)
        and (not turn.twitch_viewer or turn.viewer_tone == 'chat')
        and turn.viewer.startswith(('twitch:', 'youtube:'))
        and not isinstance(turn.speech, RecordedReply)
    ):
        question = viewer_dialogue.reciprocal_question(
            turn.comment, sentence.speech, target, turn.generation_decision['recent']
        )
        if question:
            joiner = (
                (' ' if target == 'en' else '')
                if sentence.speech.endswith(tuple('.!?。！？'))
                else ('。' if target == 'ja' else '. ')
            )
            wording = sentence.speech + joiner + question
            if len(wording) <= controller.s.max_reply_chars:
                sentence = PublicOutput(wording, sentence.expression, sentence.motion)
                turn.metrics['reciprocal_question_added'] = True
    if turn.typed_host and target == 'ja':
        from ravora import host_text

        if host_text.single_sentence(turn.comment):
            sentence = PublicOutput(
                host_text.first_sentence(sentence.speech), sentence.expression, sentence.motion
            )
    generation.emit_speech(sentence)


def apply_pace(generation, sentence, request, language):
    turn = generation.turn
    controller = turn.controller

    if not request or not turn.current() or isinstance(turn.speech, RecordedReply):
        return sentence
    pace = request.removesuffix('_and_answer')
    supported = supports_pace(turn.speech, pace)
    if supported:
        turn.speech = voice_at_pace(turn.speech, pace)
    turn.metrics['voice_delivery'] = dict(
        requested=pace, supported=supported, applied=False, voice=turn.speech.voice
    )
    if not request.endswith('_and_answer'):
        turn.generation_decision['pace_only'] = True
        if supported:
            wording = 'この速さはどうかな？' if language == 'ja' else 'How does this pace sound?'
        else:
            wording = (
                '速さは今のままだよ。短く話すね。'
                if language == 'ja'
                else 'My speed is fixed. I can keep it short.'
            )
        return replace(sentence, speech=wording)
    if not supported:
        limitation = '速さは今のままだよ。' if language == 'ja' else 'My speed is fixed. '
        if len(limitation + sentence.speech) <= controller.s.max_reply_chars:
            return replace(sentence, speech=limitation + sentence.speech)
    return sentence


def normalize_name(generation, sentence, target):
    turn = generation.turn
    text = normalize_voice_name(sentence.speech, target)
    if text == sentence.speech:
        return sentence
    turn.metrics['tts_name_normalized'] = True
    return PublicOutput(text, sentence.expression, sentence.motion)


def checked_memory_output(generation, sentence, language):
    turn = generation.turn
    controller = turn.controller

    if turn.ground:
        if not turn.grounding_current():
            raise ProviderError('CONVERSATION_GROUNDING_SOURCE_REVOKED')
        original = sentence.speech if isinstance(sentence, PublicOutput) else sentence
        wording = turn.ground.check(original, language, turn.comment)
        if wording != original:
            turn.metrics['conversation_grounding_repaired'] = True
            sentence = replace(sentence, speech=wording) if isinstance(sentence, PublicOutput) else wording
    if 'host_anchor' in turn.generation_decision:
        from ravora import host_text

        if (
            host_text.anchored_history(turn.comment, turn.prior(turn.history_count))
            != turn.generation_decision['host_anchor']
        ):
            raise ProviderError('HOST_CONTEXT_SOURCE_REVOKED')
    if (
        turn.taste
        and spoken_taste.recall(
            controller.store, controller.s.mode, turn.comment, turn.generation_decision['recent']
        )
        != turn.taste
    ):
        raise ProviderError('CHARACTER_MEMORY_SOURCE_REVOKED')
    if turn.session_mode and turn.ram_rows:
        live_rows = turn.read_window()
        if (
            not all(r in live_rows for r in turn.ram_rows)
            or session_window.validated(controller.store, turn.binding['key'], turn.ram_rows)
            != turn.ram_rows
        ):
            raise ProviderError('VIEWER_MEMORY_SOURCE_REVOKED')
    if (
        turn.topic_evidence is not None
        and viewer_dialogue.session_topics(controller.store, turn.binding, turn.turn_id)
        != turn.topic_evidence
    ):
        raise ProviderError('VIEWER_MEMORY_SOURCE_REVOKED')
    if turn.session_mode and turn.eligible:
        began = time.monotonic()
        answered = turn.semantic_done.wait(0.020)
        turn.recall['verify_wait_ms'] = round((time.monotonic() - began) * 1000, 3)
        decision = turn.semantic_result.get('value') or {}
        ids = [n['memory_id'] for n in turn.candidates]
        if len(ids) > 1:
            confirmed = decision.get('reference') == 'combined' and decision.get('memory_ids') == ids
        elif ids:
            confirmed = decision.get('memory_id') == ids[0]
        else:
            confirmed = decision.get('reference') == 'none'
        if (
            not answered
            or decision.get('reference') in (None, 'unavailable')
            or turn.metrics.get('memory_ids') != ids
        ):
            raise ProviderError('VIEWER_MEMORY_REPLY_HELD')
        fresh = (
            turn.lookup(controller.store, turn.viewer, turn.comment, controller.s, turn.turn_id)
            if ids
            else []
        )
        if not all(n in fresh for n in turn.candidates):
            raise ProviderError('VIEWER_MEMORY_SOURCE_REVOKED')
        if turn.recall.get('clarified'):
            return None
        if not confirmed or (not ids and not turn.ram_rows):
            reference = decision.get('reference')
            reason = {'none': 'no_supporting_report', 'uncertain': 'low_confidence'}.get(
                reference, 'different_evidence'
            )
            kind = viewer_recall_search.clarification_kind(turn.comment)
            line, turn.speech = fixed_reply(kind, language, turn.speech)
            turn.recall.update(
                clarified=True,
                clarification_reason=reason,
                clarification_kind=kind,
                recorded=isinstance(turn.speech, RecordedReply),
            )
            return PublicOutput(line) if isinstance(sentence, PublicOutput) else line
    if turn.taste and isinstance(sentence, PublicOutput):
        name = spoken_taste.name_only(turn.comment, turn.taste, language)
        wording = name or spoken_taste.reason_reply(turn.comment, sentence.speech)
        if wording != sentence.speech:
            return PublicOutput(wording, sentence.expression, sentence.motion)
    return sentence


def emit_speech(generation, sentence):
    turn = generation.turn
    controller = turn.controller

    language = turn.metrics.get('tts_route', {}).get('language', turn.fallback)
    if (
        language == 'ja'
        and generation.speaker.get('on_air_cue')
        and generation.cue.verify
        and not isinstance(turn.speech, RecordedReply)
        and not turn.take
        and not turn.claimed_role
    ):
        wording = generation.cue.checked(sentence.speech, ' '.join(turn.original_pieces))
        if wording != sentence.speech:
            turn.metrics['on_air_fact_guard'] = True
            if not wording:
                return
            sentence = replace(sentence, speech=wording)
    if (
        turn.live_host
        and language == 'ja'
        and not turn.take
        and not generation.characters
        and not isinstance(turn.speech, RecordedReply)
    ):
        answer = host_greeting_reply(turn.comment, sentence.speech)
        if answer != sentence.speech:
            turn.metrics['host_greeting_echo_removed'] = True
            sentence = replace(sentence, speech=answer)
    direction = getattr(controller.text, 'cohost_direction', None) if turn.live_host else None
    if direction:
        if direction.affect and 'host_acoustics_quality' not in turn.metrics:
            # Persist only lightweight acoustic status/quality in normal turn metrics;
            # temporary features/estimates stay within the turn.
            turn.metrics['host_acoustics_quality'] = direction.affect.get('quality', 'ready')
        if turn.metrics.get('cohost_guard'):
            return
        verdict = getattr(controller.text, 'cohost_verdict', None)
        if not generation.characters and verdict:
            direction = controller.text.cohost_owner.resolve(direction, verdict)
            controller.text.cohost_direction = direction
        if direction.reaction in ('stop', 'resume') and direction.variant in 'DEF':
            if generation.characters:
                return
            first = re.split(r'(?<=[。！？.!?])', sentence.speech.strip(), maxsplit=1)[0]
            sentence = PublicOutput(first)
        if direction.quarantine:
            turn.metrics['cohost_bit'] = True
        if guard := direction.guard(sentence.speech, language):
            controller.text.cohost_guarded = True
            turn.metrics['cohost_bit'] = True
            turn.metrics['cohost_guard'] = True
            if generation.characters:
                return
            sentence = PublicOutput(guard)
    safe = turn.role_safe_text(sentence.speech, language)
    if safe != sentence.speech:
        sentence = PublicOutput(safe)
    if turn.cooldown:
        sentence = replace(
            sentence, speech=studio_take.without_address(sentence.speech, turn.operator_name)
        )
    if turn.twitch_viewer and viewer_subject.asked_subject(sentence.speech):
        turn.metrics['subject_clarification'] = True
    if contact_details(sentence.speech):
        raise ProviderError('PUBLIC_SPEECH_REJECTED')
    generation.characters += len(sentence.speech)
    if generation.characters > controller.s.max_reply_chars:
        raise ProviderError('REPLY_CHARACTER_LIMIT')
    pieces = [sentence.speech]
    reversal = (
        turn.live_host
        and not turn.original_pieces
        and getattr(controller.text, 'reversal_turn', None) == turn.turn_id
        and getattr(turn.speech, 'ray_v2', False)
        and sentence.expression != 'concerned'
        and not turn.metrics.get('cohost_guard')
    )
    cohost_lead = direction and direction.variant in 'DEF'
    if (
        (turn.typed_host or cohost_lead or reversal or turn.viewer.startswith('twitch:'))
        and controller.program_pcm
        and controller.s.max_chunks >= 2
        and not isinstance(turn.speech, RecordedReply)
        and turn.metrics.get('tts_route', {}).get('language') == 'ja'
    ):
        # The producer has validated the full reply. The consumer numbers and
        # publishes each sentence while the previous one plays.
        if cohost_lead and turn.voice_turn and not reversal:
            parts = japanese_reply_parts(sentence.speech, spoken_host=True)
        else:
            parts = japanese_reply_parts(sentence.speech)
        if turn.generation_decision.get('choice_lead'):
            parts = spoken_taste.choice_reply_parts(sentence.speech, parts)
        short_answer = (
            getattr(controller, 'series_interruption', False)
            and len(parts) == 2
            and re.search(r'[。！？][」』）]?$', parts[0])
        )
        if reversal:
            from ravora import studio_operator

            turn.reversal_tail = studio_operator.reversal_tail(parts)
        if (
            turn.reversal_tail
            or turn.typed_host
            or cohost_lead
            or (
                not turn.live_host
                and (
                    short_answer
                    or not hasattr(turn.speech, 'can_release_lead')
                    or turn.speech.can_release_lead(parts)
                )
            )
        ):
            pieces = parts
    if turn.initiative and controller.program_pcm and generation.decoder.structured:
        # The complete structured response has passed validation. Each media
        # segment can now finish independently, including a streaming prefix.
        pieces = SentenceBuffer(limit=len(sentence.speech)).feed(sentence.speech, final=True)
        pieces = pieces[: controller.s.max_chunks]
    if turn.brief:
        # Mini-talk mode: up to N short, sentence-interruptible segments.
        # Long comma-chained clauses are split at natural punctuation so Kanon/Kokoro
        # segments reliably stay under the per-segment interruptibility budget.
        max_segs = max(1, int(getattr(controller, 'initiative_max_sentences', 3)))
        selected = int(turn.metrics.get('initiative_lines_selected', 0))
        if selected >= max_segs:
            return
        if account := turn.metrics.get('world_topic_inquiry'):
            pieces = account['parts']
            if ''.join(''.join(pieces).split()) != ''.join(sentence.speech.split()):
                turn.metrics['initiative_hold'] = 'WORLD_TOPIC_INCOMPLETE_WORDING'
                return
            turn.metrics['initiative_lines_selected'] = len(pieces)
            turn.metrics['initiative_line_selected'] = True
            for part in pieces:
                turn.original_pieces.append(part)
                turn.publish('character_action', **sentence.action())
                turn.put(PublicOutput(part, sentence.expression, sentence.motion))
            return
        raw_pieces = SentenceBuffer(limit=len(sentence.speech)).feed(sentence.speech, final=True)
        pieces = []
        for line in raw_pieces:
            if len(pieces) + selected >= max_segs:
                break
            japanese = controller.s.language.startswith('ja') or bool(re.search(r'[ぁ-ヿ一-鿿]', line))
            if len(line) > 55 if japanese else len(line.split()) > 22 or len(line) > 150:
                if not pieces and selected == 0:
                    turn.metrics['initiative_hold'] = 'INITIATIVE_TEXT_TOO_LONG'
                    return
                break
            sub = [line]
            if japanese and len(line) > 26:
                m = re.search(r'[、…]', line[8:-6])
                if m:
                    cut = 8 + m.end()
                    sub = [line[:cut].strip(), line[cut:].strip()]
            elif not japanese and len(line.split()) > 12:
                m = re.search(r'(?:,\s+|\s+[—–]\s+|;\s+)', line[16:-12])
                if m:
                    cut = 16 + m.end()
                    sub = [line[:cut].strip(), line[cut:].strip()]
            for part in sub:
                if part and len(pieces) + selected < max_segs:
                    pieces.append(part)
        if not pieces:
            return
        if generation.speaker.get('world_offer') and ''.join(''.join(pieces).split()) != ''.join(
            sentence.speech.split()
        ):
            turn.metrics['initiative_hold'] = 'WORLD_TOPIC_INCOMPLETE_WORDING'
            return
        turn.metrics['initiative_lines_selected'] = selected + len(pieces)
        turn.metrics['initiative_line_selected'] = True
    for piece in pieces:
        turn.original_pieces.append(piece)
        turn.publish('character_action', **sentence.action())
        turn.put(PublicOutput(piece, sentence.expression, sentence.motion))
