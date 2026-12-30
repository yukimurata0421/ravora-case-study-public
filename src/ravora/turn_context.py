"""Build reply context and a character plan for the active turn."""

import random
import re
import time
from dataclasses import replace

from ravora import (
    conversation_grounding,
    ray_self_disclosure,
    session_window,
    spoken_taste,
    studio_take,
    viewer_dialogue,
    viewer_subject,
)
from ravora.persona import (
    JAPANESE_QUESTION_WINDOW,
    asked_listener_in_japanese,
    japanese_question_direction,
)
from ravora.providers import GeminiText, ProviderError
from ravora.ray_memory import claim_hook
from ravora.relationships import relationship_text, viewer_details_supplied
from ravora.semantic_memory import speech_background
from ravora.spoken_language import supports_pace


def prepare_context(turn, key, *, repair=False):
    controller = turn.controller

    # Refresh before dispatch: a removed source cannot survive in the
    # adapter's context from an earlier turn.
    if turn.use_viewer_recall:
        notes, method = [], 'twitch_' + turn.viewer_recall
        selected = (
            turn.candidates[0]['memory_id']
            if turn.candidates and turn.viewer_recall == 'sqlite'
            else (turn.generation_decision.get('value') or {}).get('memory_id')
        )
        if turn.session_mode:
            fresh = (
                turn.lookup(controller.store, turn.viewer, turn.comment, controller.s, turn.turn_id)
                if turn.candidates
                else []
            )
            notes = list(turn.candidates) if fresh == turn.candidates else []
            if turn.candidates:
                turn.recall['outcome'] = 'selected' if notes else 'no_longer_eligible'
        elif selected:
            fresh = turn.lookup(controller.store, turn.viewer, turn.comment, controller.s, turn.turn_id)
            notes = [note for note in fresh if note['memory_id'] == selected and note in turn.candidates]
            turn.recall['outcome'] = 'selected' if notes else 'no_longer_eligible'
        turn.recall['prompt_items'] = len(notes)
    else:
        notes, method = (
            controller.store.conversation_memories(
                turn.viewer, turn.comment, controller.s, judgment=turn.generation_decision.get('value')
            )
            if turn.rag
            else ([], 'dialogue_gate')
        )
        notes = controller.store.prior_viewer_notes(notes, turn.viewer, controller.s.mode, turn.turn_id)
    if (
        turn.rag
        and turn.metrics['knowledge_rag'] != 'explicit_recall'
        and turn.developer_speaker
        and isinstance(controller.text, GeminiText)
    ):
        notes += controller.store.developer_banter_memory(turn.viewer, controller.s)
    if turn.take:
        notes = studio_take.within_take(controller.store, turn.take, notes, turn.turn_id)
        method = 'studio_take'
    if isinstance(controller.text, GeminiText):
        controller.text.set_retrieval_strategy(method, reaction=turn.generation_decision.get('reaction'))
    elif hasattr(controller.text, 'set_retrieval_strategy'):
        controller.text.set_retrieval_strategy(method)
    supported = hasattr(controller.text, 'set_memories')
    if supported:
        controller.text.set_memories(notes)
    controller.store.record_retrievals(
        turn.turn_id, notes, context_prepared=supported, strategy=method, call_id=key
    )
    if turn.use_viewer_recall and turn.candidates:
        decision = (
            turn.generation_decision.get('value')
            if turn.viewer_recall == 'jev'
            else {'memory_id': selected}
        )
        if turn.session_mode:
            decision = {'memory_ids': [n['memory_id'] for n in notes]}
        controller.store.record_semantic_retrieval(
            turn.turn_id, turn.comment, turn.candidates, decision, used=bool(notes and supported)
        )
    if turn.semantic_enabled:
        controller.store.record_semantic_retrieval(
            turn.turn_id,
            turn.comment,
            turn.candidates,
            turn.generation_decision.get('value'),
            used=turn.generation_decision.get('value') is not None,
        )
    context = (
        controller.store.recall_context(
            turn.viewer,
            turn.comment,
            scope=controller.s.mode,
            developer_id=controller.s.developer_id,
            limit=controller.s.context_max_items,
            max_chars=controller.s.context_max_chars,
            turn_id=turn.turn_id,
        )
        if not turn.take
        and not turn.session_mode
        and (
            turn.rag
            or (
                turn.developer_speaker
                and getattr(controller.store, 'needs_reference', lambda _: False)(turn.comment)
            )
        )
        and controller.s.memory_enabled
        and controller.s.context_enabled
        else []
    )
    pace_questions = controller.s.language == 'ja-JP' and not turn.initiative
    if turn.session_mode:
        began = time.perf_counter()
        turn.ram_rows = session_window.validated(
            controller.store, turn.binding.get('key'), turn.read_window()
        )
        turn.metrics['session_window'].update(
            sent_pairs=len(turn.ram_rows), validate_ms=round((time.perf_counter() - began) * 1000, 3)
        )
    recent = turn.prior(turn.history_count)
    if (
        turn.public_ground
        and turn.public_ground.offer
        and not controller.grounding_current(turn.public_ground.offer)
    ):
        raise ProviderError('CONVERSATION_GROUNDING_SOURCE_REVOKED')
    turn.generation_decision['grounding_notes'] = notes
    turn.ground = None if turn.use_viewer_recall and turn.eligible else turn.resolve_grounding(recent)
    if (
        not turn.ground
        and not turn.initiative
        and (turn.viewer_reply or turn.live_host)
        and not notes
        and not turn.candidates
        and not (turn.use_viewer_recall and turn.eligible)
    ):
        turn.ground = conversation_grounding.current_evidence(turn.comment, recent)
    if turn.ground:
        turn.metrics['conversation_grounding'] = turn.ground.mode
        if turn.ground.offer:
            turn.metrics['world_topic_resume'] = turn.ground.offer.fact.entity
            turn.metrics['world_topic_revision'] = turn.ground.offer.revision
    turn.generation_decision['recent'] = recent
    if pace_questions:
        cadence_history = (
            recent
            if controller.s.memory_turns >= JAPANESE_QUESTION_WINDOW
            else turn.prior(JAPANESE_QUESTION_WINDOW)
        )
        questions = [asked_listener_in_japanese(line) for role, line in cadence_history if role == 'model']
        turn.generation_decision['japanese_turn'] = japanese_question_direction(
            questions[-JAPANESE_QUESTION_WINDOW:], turn.comment
        )
    turn.generation_history, context = speech_background(
        controller.s,
        turn.comment,
        bool(turn.candidates) and not turn.use_viewer_recall,
        turn.generation_decision.get('value'),
        recent,
        context,
        selected=notes,
    )
    own_detail = viewer_details_supplied(turn.generation_history, context, notes)
    if turn.take:
        turn.generation_history = recent
        turn.metrics['studio_take'] = {
            'number': turn.take[1],
            'history_replies': sum(r == 'model' for r, _ in recent),
        }
    elif turn.followup is not None:
        turn.generation_history = controller.store.followup_history(turn.followup, controller.s.mode)
        context = []
    elif not (turn.viewer_reply and recent):
        turn.generation_history = turn.generation_history + controller.store.opening_history(
            controller.character, turn.character_epoch, controller.s.mode
        )
    context_supported = hasattr(controller.text, 'set_context')
    if context_supported:
        controller.text.set_context(context)
    controller.store.record_context_retrievals(
        turn.turn_id, context, call_id=key, prepared=context_supported
    )
    begin = time.monotonic()
    background = (
        controller.store.relationship_context(turn.viewer, scope=controller.s.mode, turn_id=turn.turn_id)
        if not turn.take
        and not turn.audience
        and controller.s.memory_enabled
        and controller.s.relationship_enabled
        else None
    )
    if background is not None:
        background['viewer_details_supplied'] = own_detail
    relationship_supported = hasattr(controller.text, 'set_relationship')
    if relationship_supported:
        controller.text.set_relationship(background)
    turn.metrics['relationship_lookup_ms'] = round((time.monotonic() - begin) * 1000, 3)
    turn.metrics['relationship_context_chars'] = len(relationship_text(background)) if background else 0
    turn.metrics['relationship_context_prepared'] = bool(background and relationship_supported)
    turn.metrics['context_tiers'] = [e['tier'] for e in context]
    turn.metrics['context_items'] = len(context)
    turn.metrics['memory_ids'] = [m['memory_id'] for m in notes]
    turn.metrics['memory_context_prepared'] = supported
    turn.metrics['memory_strategy'] = method
    character_begin = time.monotonic()
    memories = (
        controller.memory_worker.character_memories(turn.viewer, turn.route, turn.comment)
        if controller.character and not turn.audience and not turn.take
        else ()
    )
    if not turn.current():
        raise ProviderError('TURN_CANCELLED')
    if repair:
        return  # Sources have been revalidated. Keep the plan and hook already claimed by this turn.
    turn.prepare_character(recent, memories, background)
    turn.metrics['character_prepare_ms'] = round((time.monotonic() - character_begin) * 1000, 3)


def prepare_character(turn, recent, memories, background):
    controller = turn.controller
    hook = (
        claim_hook(
            controller.store,
            controller.s.mode,
            turn.viewer,
            turn.turn_id,
            turn.comment,
            turn.route.unspoken_hooks,
        )
        if not turn.take and turn.route.dialogue_policy == 'SHIFT_TO_HOOK'
        else ''
    )
    plan = (
        controller.character.plan(
            turn.comment,
            memories,
            background,
            initiative=turn.initiative,
            epoch=turn.character_epoch,
            host_speaking=turn.live_host or turn.developer_speaker,
            hook=hook,
        )
        if controller.character
        else None
    )
    if plan and turn.viewer_reply:
        pace_languages = tuple(lang for lang, voice in (turn.voices or {}).items() if supports_pace(voice))
        preference_topics = (
            viewer_dialogue.topics_in(turn.comment)
            if viewer_dialogue.asks_ray_preference(turn.comment)
            else ()
        )
        plan = plan.for_viewer(pace_languages, preference_topics)
    dialogue_mode = ''
    disclosure, public_lines = '', ()
    labels, exchange_count = (), 0
    if turn.session_mode and turn.voices and plan is not None:
        disclosure, public_lines = ray_self_disclosure.disclosure(
            turn.comment,
            recent,
            controller.s.language[:2],
            luna=getattr(controller.store, 'luna_only', False) is True,
        )
        dialogue_mode = 'self_disclosure' if disclosure else viewer_dialogue.kind(turn.comment)
        if not dialogue_mode and viewer_dialogue.asks_choice_reason(turn.comment, recent):
            dialogue_mode = 'choice_reason'
        if turn.twitch_viewer and not turn.claimed_role and not turn.eligible:
            ask = viewer_subject.clarification_for(turn.comment, recent)
            confirmation = viewer_subject.confirmation_answer(turn.comment, recent) if not ask else None
            subject_lines = (
                viewer_subject.QUESTIONS[ask]
                if ask
                else confirmation or viewer_subject.viewer_selection(turn.comment, recent)
            )
            if confirmation:
                if viewer_subject.self_confirmation(turn.comment):
                    subject = 'viewer'
                elif viewer_subject.ray_confirmation(turn.comment):
                    subject = 'ray'
                else:
                    subject = 'other'
                turn.generation_decision['confirmed_subject'] = subject
            if subject_lines:
                target = turn.reply_language() or ('ja' if re.search(r'[ぁ-龯]', turn.comment) else 'en')
                disclosure, dialogue_mode = '', ''
                public_lines = (subject_lines[target],)
                turn.generation_decision['public_line'] = public_lines[0]
                turn.generation_decision['public_language'] = target
        if not public_lines:
            public_lines = viewer_dialogue.capability_choices(
                dialogue_mode, turn.comment, recent, controller.s.language[:2]
            )
        if (
            dialogue_mode in ('day', 'shift', 'story', 'joke', 'wish', 'recap')
            and turn.ram_rows
            and controller.s.memory_turns
        ):
            turn.topic_evidence = viewer_dialogue.session_topics(
                controller.store, turn.binding, turn.turn_id
            )
            labels, exchange_count = turn.topic_evidence
    if turn.typed_host and plan and controller.s.language.startswith('ja'):
        from ravora import host_text

        anchor = host_text.anchored_history(turn.comment, recent)
        line = host_text.character_answer(
            turn.comment, recent, luna=getattr(controller.store, 'luna_only', False) is True
        )
        if line:
            turn.generation_decision['public_line'] = (
                host_text.first_sentence(line) if host_text.single_sentence(turn.comment) else line
            )
        if anchor:
            turn.generation_history = anchor
            turn.generation_decision['host_anchor'] = anchor
        turn.generation_decision['host_direction'] = host_text.direction(turn.comment, anchor)
        turn.metrics['host_answer'] = dict(authored=bool(line), anchor_pairs=len(anchor) // 2)
    if (
        plan
        and controller.s.memory_enabled
        and turn.viewer.startswith(('twitch:', 'youtube:'))
        and not disclosure
        and not (turn.session_mode and turn.eligible)
    ):
        turn.taste = spoken_taste.recall(controller.store, controller.s.mode, turn.comment, recent)
    if isinstance(controller.text, GeminiText):
        controller.text.grounded_choices = (
            public_lines
            or viewer_dialogue.grounded_choices(
                dialogue_mode, turn.comment, recent, labels, controller.s.language[:2]
            )
            if turn.session_mode and turn.voices and plan is not None
            else ()
        )
        if public_lines and not turn.eligible:
            # Both sources above accept whole authored questions. An entirely
            # Japanese question such as たとえば？ also identifies its language.
            language = turn.reply_language()
            if (
                not language
                and re.fullmatch(r'[ぁ-ゖァ-ヺ一-龯々ー、。？！?! 　]+', turn.comment)
                and re.search(r'[ぁ-ゖ]', turn.comment)
            ):
                language = 'ja'
            if language == controller.s.language[:2]:
                turn.generation_decision['public_line'] = random.choice(public_lines)
    if dialogue_mode:
        instruction = disclosure or viewer_dialogue.direction(
            dialogue_mode,
            labels,
            exchange_count,
            viewer_dialogue.topics_in(turn.comment),
            controller.s.language[:2],
        )
        if dialogue_mode == 'wish' and len(recent) >= 2 and viewer_dialogue.kind(recent[-2][1]) == 'wish':
            instruction = 'Continue the concrete wish in your immediately previous answer; give one specific first step.'
        plan = viewer_dialogue.apply_plan(plan, dialogue_mode, instruction)
        turn.metrics['viewer_dialogue'] = dict(mode=dialogue_mode, topics=labels)
    if turn.taste:
        if isinstance(controller.text, GeminiText):
            controller.text.grounded_choices = ()
        plan = replace(
            plan,
            delivery=(plan.delivery + ' ' + spoken_taste.direction(turn.taste, turn.comment)).strip(),
            has_spoken_taste=True,
        )
    if (
        plan
        and turn.session_mode
        and turn.voices
        and not turn.eligible
        and not disclosure
        and spoken_taste.choice_with_reason(turn.comment)
    ):
        turn.generation_decision['choice_lead'] = True
        if isinstance(controller.text, GeminiText):
            controller.text.grounded_choices = ()
        plan = replace(
            plan,
            delivery=(
                plan.delivery + ' Lead with the selected option and one short reason '
                'in a single short sentence. End that sentence before any optional aside or question.'
            ).strip(),
        )
    if (
        turn.taste
        and plan
        and turn.session_mode
        and turn.voices
        and controller.program_pcm
        and not turn.initiative
        and isinstance(controller.text, GeminiText)
        and controller.s.language.startswith('ja')
        and getattr(turn.voices['ja'], 'local', False)
        and (
            turn.voices['ja'].voice == 'ja-JP-Aivis-Kanon-Normal'
            or getattr(turn.voices['ja'], 'studio_02', False)
        )
    ):
        lead = spoken_taste.predictable_lead(turn.comment, turn.taste)
        if lead:
            turn.generation_decision['known_lead'] = lead
            ask_back = not any(
                asked_listener_in_japanese(line) for role, line in recent[-4:] if role == 'model'
            )
            controller.text.grounded_choices = spoken_taste.known_reply_options(
                turn.comment, lead, ask_back
            )
            plan = replace(plan, delivery=plan.delivery + ' Start with this exact spoken text: ' + lead)
    if hasattr(controller.text, 'set_character_plan'):
        controller.text.set_character_plan(plan)
    turn.generation_decision['character_plan'] = plan
    controller.memory_worker.character_referenced(memories)
