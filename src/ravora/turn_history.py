"""Select history, grounding and memories that are still available to this turn."""

import re
import threading
import time
from copy import copy
from functools import partial

from ravora import (
    conversation_grounding,
    session_window,
    studio_take,
    twitch_recall,
    viewer_dialogue,
    viewer_subject,
)
from ravora import viewer_recall as viewer_recall_search
from ravora.dialogue_router import DialogueRoute
from ravora.ray_character import CharacterOpening
from ravora.semantic_memory import speech_background
from ravora.turn_providers import TurnProviders


def load_history(turn):
    controller = turn.controller
    turn.memory_viewer = controller.s.mode + ':' + turn.viewer
    turn.session_mode = bool(
        controller.s.twitch_recall_mode == 'session'
        and getattr(controller.store, 'window', None)
        and controller.s.memory_enabled
        and turn.viewer.startswith('twitch:')
    )
    turn.binding = {}
    turn.developer_speaker = controller.store.start(
        turn.turn_id,
        turn.memory_viewer,
        turn.comment,
        developer_id=controller.s.developer_id,
        window_binding=turn.binding if turn.session_mode else None,
    )
    if turn.live_host:
        turn.metrics['host_timing'] = {'turn_registered': time.time()}
    turn.typed_host = False
    if (
        turn.live_host
        and turn.voices
        and any(getattr(voice, 'streams_program_pcm', False) for voice in turn.voices.values())
    ):
        # The STT console namespaces its text submissions as text:<input id>.
        # Microphone turns have the same host identity but use a bare input id.
        with controller.store.connect() as db:
            origin = db.execute(
                'SELECT message_id FROM comment_inbox WHERE turn_id=? AND source=?',
                (turn.turn_id, 'live-host'),
            ).fetchone()
        turn.typed_host = bool(origin and re.fullmatch(r'text:[0-9a-f]{32}', origin[0]))
    if turn.typed_host and hasattr(turn.voices['en'], 'typed_host_reply'):
        english = copy(turn.voices['en'])
        english.typed_host_reply = True
        turn.voices = {**turn.voices, 'en': english}
    turn.ram_rows = ()
    if turn.session_mode:
        turn.ram_rows = turn.read_window(touch=True)
        turn.metrics['session_window'] = dict(
            hit=bool(turn.ram_rows), input_pairs=len(turn.ram_rows), revision=turn.binding.get('revision')
        )
    if controller.character:
        controller.memory_worker.wake()
    if turn.live_host:
        turn.metrics['host_timing']['history_start'] = time.time()
    turn.history_count = controller.s.memory_turns
    if turn.take:
        # Keep the opening premise available throughout a short studio recording.
        turn.history_count = (
            max(10, turn.history_count) if turn.history_count and controller.s.memory_enabled else 0
        )
    turn.operator_name = getattr(controller.text, 'studio_operator_name', '') if turn.live_host else ''
    last_two = []
    if turn.operator_name and turn.take and turn.history_count:
        turn.history = controller.store.history(
            turn.memory_viewer,
            turn.history_count,
            turn_id=turn.turn_id,
            take=turn.take,
            verbatim=True,
            address_replies=last_two,
        )
    else:
        if turn.operator_name:
            last_two = controller.store.history(
                turn.memory_viewer, 2, turn_id=turn.turn_id, take=turn.take, verbatim=True
            )
        turn.history = turn.prior(turn.history_count)
    turn.subject = conversation_grounding.followup_subject(turn.comment) if not turn.initiative else None
    turn.board = None
    if (
        isinstance(turn.followup, CharacterOpening)
        and turn.followup.board_question
        and controller.character
    ):
        previous = controller.character.last_board
        if previous and previous[0] == turn.followup.board_question:
            turn.board = previous[1]
    turn.cooldown = bool(turn.operator_name) and studio_take.address_on_cooldown(
        turn.operator_name, turn.comment, last_two
    )


def read_window(turn, *, touch=False):
    controller = turn.controller
    if not turn.binding:
        return ()
    return tuple(
        r
        for r in controller.store.window.previous(
            turn.binding['key'], turn.binding['received'], touch=touch
        )
        if r.revision == turn.binding['revision']
    )


def prior(turn, count):
    controller = turn.controller
    if turn.session_mode:
        return session_window.messages(turn.ram_rows, count)
    if turn.take:
        return controller.store.history(
            turn.memory_viewer, count, turn_id=turn.turn_id, take=turn.take, verbatim=True
        )
    return controller.store.history(turn.memory_viewer, count, turn_id=turn.turn_id)


def resolve_grounding(turn, recent):
    controller = turn.controller
    if turn.public_ground and turn.public_ground.offer:
        if controller.grounding_current(turn.public_ground.offer):
            return turn.public_ground
        return None
    if turn.board:
        exchange = controller.store.followup_exchange(
            turn.board.turn,
            turn.board.owner,
            controller.s.mode,
            opening=CharacterOpening(turn.board.topic).message,
        )
        if exchange:
            return conversation_grounding.Grounding(ray_words=exchange[1][:600], mode='same_board')
    if turn.public_ground:
        return turn.public_ground
    if not turn.initiative and turn.semantic_enabled and turn.candidates and not turn.take:
        recent, _ = speech_background(
            controller.s,
            turn.comment,
            True,
            turn.generation_decision.get('value'),
            recent,
            [],
            selected=turn.generation_decision.get('grounding_notes', ()),
        )
    evidence = (
        conversation_grounding.dialogue_evidence(turn.comment, recent) if not turn.initiative else None
    )
    if not evidence and not recent and not turn.take and turn.subject == '':
        opening = controller.store.opening_history(
            controller.character, turn.character_epoch, controller.s.mode
        )
        return conversation_grounding.opening_evidence(opening)
    return evidence


def grounding_current(turn):
    controller = turn.controller
    if turn.ground.offer:
        return controller.grounding_current(turn.ground.offer)
    if (
        turn.session_mode
        and turn.ram_rows
        and turn.ground.mode in ('continue', 'same_subject')
        and not turn.public_ground
    ):
        # The caller validates these exact owner-scoped rows before dispatching any speech.
        return True
    if turn.public_ground or turn.ground.mode in ('current_turn', 'unresolved_reference'):
        return True
    if (
        turn.history_count > 1
        and not turn.session_mode
        and not turn.take
        and not turn.semantic_enabled
        and not turn.ground.earlier_request
        and (turn.ground.mode == 'same_subject' or (turn.ground.mode == 'continue' and turn.subject == ''))
    ):
        if turn.resolve_grounding(turn.prior(1)) == turn.ground:
            return True
        # More rows may have been omitted by the one-pair privacy scan.
    return turn.resolve_grounding(turn.prior(turn.history_count)) == turn.ground


def select_memories(turn):
    controller = turn.controller
    recent_for_route = (
        turn.history if controller.s.memory_turns >= 4 or not controller.character else turn.prior(4)
    )
    if not turn.take and not (turn.viewer_reply and recent_for_route):
        recent_for_route = recent_for_route + controller.store.opening_history(
            controller.character, turn.character_epoch, controller.s.mode
        )
    if turn.live_host:
        turn.metrics['host_timing']['route_start'] = time.time()
    turn.route = (
        controller.character.route(
            turn.character_epoch,
            turn.comment,
            recent_for_route,
            initiative=turn.initiative,
            viewer_reply=turn.viewer_reply,
        )
        if controller.character
        else DialogueRoute()
    )
    turn.audience = turn.viewer.startswith('audience:')
    turn.rag = turn.route.allow_retrieval(turn.metrics, turn.comment) and not turn.audience
    if turn.live_host:
        turn.metrics['host_timing']['route_end'] = time.time()
    turn.viewer_recall = (
        controller.s.twitch_recall_mode
        if turn.viewer.startswith('twitch:') and controller.s.memory_enabled
        else 'off'
    )
    turn.public_recap = (
        turn.public_ground and turn.public_ground.mode == 'previous_topic' and turn.public_ground.ray_words
    )
    turn.private_reply = False
    if getattr(controller.store, 'luna_public_interactions', False) is True:
        from ravora.llm import recall

        turn.private_reply = not turn.public_recap and recall.requested(turn)
    turn.use_viewer_recall = turn.viewer_recall != 'off'
    turn.semantic_enabled = (
        turn.rag
        and controller.s.memory_enabled
        and controller.s.semantic_memory_mode != 'off'
        and not turn.use_viewer_recall
        and not turn.take
    )
    # Only committed evidence enters the context. The dispatch step rechecks it.
    turn.metrics['memory_wait_ms'] = 0.0
    turn.semantic_done = threading.Event()
    turn.semantic_result = {}
    turn.generation_decision = {}
    if turn.use_viewer_recall:
        turn.lookup = twitch_recall.candidates
        if turn.session_mode:
            turn.lookup = partial(viewer_recall_search.candidates, multiple=True)
        begin = controller.clock()
        turn.eligible = turn.rag and twitch_recall.asks_for_memory(turn.comment)
        if (
            turn.session_mode
            and turn.rag
            and viewer_recall_search.COMPARISON.search(turn.comment)
            and (not turn.ram_rows or viewer_recall_search.has_named_topics(turn.comment))
        ):
            from ravora.gemini_memory import source_block_reason

            # A comparison can refer to the two people in this very exchange.
            # Explicit recall still requires its normal verified sources.
            recent_pairs = session_window.validated(
                controller.store, turn.binding.get('key'), turn.ram_rows
            )
            immediate_subject = viewer_subject.clarification_for(
                turn.comment, session_window.messages(recent_pairs, controller.s.memory_turns)
            )
            turn.eligible = turn.eligible or (
                (not immediate_subject or viewer_recall_search.OLDER.search(turn.comment))
                and not twitch_recall.asks_memory_advice(turn.comment)
                and not viewer_dialogue.asks_ray_preference(turn.comment)
                and not (
                    getattr(controller, 'luna_live', None) and controller.luna_live.standalone_choice(turn)
                )
                and not source_block_reason(turn.comment)
            )
        if turn.session_mode and turn.ram_rows and viewer_recall_search.recent_reference(turn.comment):
            turn.eligible = False
        if turn.public_recap:
            turn.eligible = False
        if turn.eligible and turn.subject is not None:
            # An actual named, on-air reference is separate from the listener's personal memories.
            scoped = (
                turn.prior(turn.history_count)
                if not turn.session_mode
                else session_window.messages(
                    session_window.validated(controller.store, turn.binding.get('key'), turn.ram_rows),
                    turn.history_count,
                )
            )
            if turn.resolve_grounding(scoped):
                turn.eligible = False
        if turn.private_reply:
            turn.eligible = False
        turn.candidates = (
            turn.lookup(controller.store, turn.viewer, turn.comment, controller.s, turn.turn_id)
            if turn.eligible
            else []
        )
        turn.recall = turn.metrics['twitch_recall'] = dict(
            mode=turn.viewer_recall,
            candidate_count=len(turn.candidates),
            sqlite_ms=round((controller.clock() - begin) * 1000, 3) if turn.eligible else 0,
            wait_ms=0,
            outcome='pending' if turn.candidates else 'empty' if turn.eligible else 'skipped',
            prompt_items=0,
        )
        memories = []
    else:
        memories, _ = (
            controller.store.conversation_memories(turn.viewer, turn.comment, controller.s)
            if turn.rag and not turn.take
            else ([], 'dialogue_gate')
        )
        turn.candidates = (
            controller.store.episode_candidates(
                turn.viewer,
                turn.comment,
                scope=controller.s.mode,
                limit=controller.s.semantic_candidate_limit,
                max_chars=controller.s.semantic_max_chars,
            )
            if turn.semantic_enabled
            else []
        )
    turn.wait_for_selection = bool(turn.candidates) and (
        turn.viewer_recall == 'jev'
        if turn.use_viewer_recall
        else controller.s.semantic_memory_mode == 'jev'
    )
    turn.previous_message = (
        controller.store.semantic_previous_message(
            turn.viewer, scope=controller.s.mode, turn_id=turn.turn_id
        )
        if turn.candidates and not turn.use_viewer_recall
        else ''
    )
    turn.topic_evidence = None
    turn.taste = ()
    turn.lead_render = None
    turn.spec_render = None
    turn.generation_history = turn.history
    turn.calls = TurnProviders(controller, turn.turn_id, turn.metrics, turn.current, turn.publish)
    turn.publish(
        'request_prepared',
        comment_characters=len(turn.comment),
        history_turns=len(turn.history) // 2,
        memory_items=len(memories),
        mode=controller.s.mode,
    )
    return True
