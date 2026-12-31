"""Prepare model input, check drafts and account for generated text."""

import asyncio
import time

from ravora.conversation import SentenceBuffer
from ravora.conversation_grounding import (
    current_evidence,
    dialogue_evidence,
    followup_subject,
    opening_evidence,
)
from ravora.edge_grpc import EdgeClients, EdgeError
from ravora.persona import (
    DEVELOPER_SPEAKER,
    japanese_question_direction,
    listener_instruction,
    storage_direction,
)
from ravora.ray_character import (
    CharacterError,
    PublicDecoder,
    PublicOutput,
    public_prompt,
)
from ravora.ray_memory import claim_hook
from ravora.relationships import viewer_details_supplied
from ravora.semantic_memory import load_speech_background
from ravora.voice.errors import error_code


async def generate(response):
    """Recheck context, validate the reply and close the synthesis queue on every exit."""
    session = response.session
    text = response.text
    language = response.language
    lead = response.lead
    draft = response.draft
    token = response.token
    turn = response.turn
    viewer = response.viewer
    key = response.key
    metrics = response.metrics
    reply = response.reply
    call = None
    usage = {}
    generation_started = False
    try:
        if getattr(session.store, 'console_allowance', None) is not None:
            from ravora.developer_reference import held

            if held(text):
                if draft:
                    draft.discard()
                metrics['private_input_held'] = True
                line = (
                    '個人情報や投稿の内容は扱わないようにしているの。'
                    if language == 'ja-JP'
                    else 'I keep sensitive details and viewer messages private.'
                )
                output = PublicOutput(line, 'neutral', 'none')
                reply.append(line)
                metrics.update(
                    characters=len(line),
                    first_text_ms=response.elapsed(),
                    public_output_ready_ms=response.elapsed(),
                )
                await response.emit({'kind': 'character_action', **output.action()})
                await response.emit({'kind': 'text', 'text': line})
                await response.put(output)
                return
        # Bound the final JEV wait independently of provider setup.
        wait_started = time.monotonic()
        if session.early.candidates:
            try:
                await asyncio.wait_for(
                    session.early.final_done.wait(), max(0, response.decision_deadline - wait_started)
                )
            except TimeoutError:
                pass
            metrics['semantic_wait_ms'] = round((time.monotonic() - wait_started) * 1000, 3)
        arrived = session.early.semantic_ready_at
        semantic_decision = (
            session.early.semantic
            if arrived is not None and arrived <= response.decision_deadline
            else None
        )
        # 仮案の照合だけなら、同じ応答用にもう一度 API 呼出を登録しない。
        # 記憶・文脈の参照を記録する前、または実際の再生成前には必ず作る。
        if session.s.voice_cohost_preview and draft and lead.draft:
            if not session.current(token) or not session.source_current(turn):
                raise EdgeError('TURN_CANCELLED')
        else:
            call = response.prepare_reply()
        notes, strategy = (
            session.store.conversation_memories(viewer, text, session.s, judgment=semantic_decision)
            if response.rag
            else ([], 'dialogue_gate')
        )
        notes = session.store.prior_viewer_notes(notes, viewer, session.s.mode, turn)
        if lead:
            prefetched = lead.candidates(text)
            metrics['voice_lead'] = lead.metrics
            lead.metrics['revalidated'] = sum(n['memory_id'] in (prefetched or ()) for n in notes)
        if response.rag and metrics['knowledge_rag'] != 'explicit_recall' and response.developer_speaker:
            notes += session.store.developer_banter_memory(viewer, session.s)
        metrics['memory_strategy'] = strategy
        if response.semantic_enabled:
            session.store.record_semantic_retrieval(
                turn, text, response.candidates, semantic_decision, used=semantic_decision is not None
            )
        if notes and not call:
            call = response.prepare_reply()
        session.store.record_retrievals(turn, notes, context_prepared=True, strategy=strategy, call_id=call)
        metrics['memory_ids'] = [x['memory_id'] for x in notes]

        def read_context():
            if not (
                response.owner_lookup
                or (response.rag and session.s.memory_enabled and session.s.context_enabled)
            ):
                return []
            return session.store.recall_context(
                viewer,
                text,
                scope=session.s.mode,
                developer_id=session.s.developer_id,
                limit=session.s.context_max_items,
                max_chars=session.s.context_max_chars,
                turn_id=turn,
            )

        history, context = load_speech_background(
            session.s,
            text,
            bool(session.early.candidates),
            semantic_decision,
            lambda: session.store.history(
                session.s.mode + ':' + viewer, session.s.memory_turns, turn_id=turn
            ),
            (lambda: []) if response.owner_lookup else read_context,
            selected=notes,
        )
        if response.owner_lookup:
            context = read_context()
        ground = dialogue_evidence(text, history) if not session.initiative and session.character else None
        opening = (
            session.store.opening_history(session.character, session.character_epoch, session.s.mode)
            if session.followup is None
            else []
        )
        if not ground and not history and not session.initiative and followup_subject(text) == '':
            ground = opening_evidence(opening)
        if (
            not ground
            and session.character
            and not session.initiative
            and not notes
            and not response.candidates
        ):
            ground = current_evidence(text, history)

        def grounded_output(output):
            if ground:
                if ground.mode == 'public_opening':
                    if (
                        opening_evidence(
                            session.store.opening_history(
                                session.character, session.character_epoch, session.s.mode
                            )
                        )
                        != ground
                    ):
                        raise EdgeError('CONVERSATION_GROUNDING_SOURCE_REVOKED')
                elif ground.mode not in ('current_turn', 'unresolved_reference'):
                    fresh, _ = load_speech_background(
                        session.s,
                        text,
                        bool(session.early.candidates),
                        semantic_decision,
                        lambda: session.store.history(
                            session.s.mode + ':' + viewer, session.s.memory_turns, turn_id=turn
                        ),
                        lambda: [],
                        selected=notes,
                    )
                    if dialogue_evidence(text, fresh) != ground:
                        raise EdgeError('CONVERSATION_GROUNDING_SOURCE_REVOKED')
                wording = ground.check(output.speech, language[:2], text)
                if wording != output.speech:
                    metrics['conversation_grounding_repaired'] = True
                    return PublicOutput(wording, output.expression, output.motion)
            return output

        own_detail = viewer_details_supplied(history, context, notes)
        if session.followup is not None:
            history = session.store.followup_history(session.followup, session.s.mode)
            context = []
        else:
            history = history + opening
        if context and not call:
            call = response.prepare_reply()
        session.store.record_context_retrievals(turn, context, call_id=call, prepared=True)
        metrics['context_tiers'] = [e['tier'] for e in context]
        metrics['context_items'] = len(context)
        lookup = time.monotonic()
        background = (
            session.store.relationship_context(viewer, scope=session.s.mode, turn_id=turn)
            if session.s.memory_enabled and session.s.relationship_enabled
            else None
        )
        if background is not None:
            background['viewer_details_supplied'] = own_detail
        metrics['relationship_lookup_ms'] = round((time.monotonic() - lookup) * 1000, 3)
        reaction = (session.early.value or {}).get('reaction') if semantic_decision else None
        prompt = session.reply_prompt(
            language, text, spoken=response.developer_speaker and session.early.japanese_voice
        )
        prompt += listener_instruction(strategy, reaction) + storage_direction(
            text, session.s.memory_ttl_days
        )
        if response.developer_speaker:
            prompt += DEVELOPER_SPEAKER
        delivery = None
        classify = session.s.voice_classify_delivery
        if classify and response.developer_speaker and session.early.japanese_voice and session.key == key:
            from ravora.host_delivery import select

            delivery = select(
                text, session.early.delivery.get('partial'), session.early.delivery.get('final')
            )
            if delivery:
                metrics['host_delivery'] = dict(
                    label=delivery.label,
                    partial=delivery.partial,
                    candidate=delivery.candidate,
                    score=delivery.score,
                )
        if classify and session.review_input and session.key == key and not (delivery and delivery.label):
            from ravora.emotion_review import LABELS

            features, _ = session.analyzer.collect(session.review_input[0])
            hint = LABELS.get(features.expression) if features else None
            if hint:
                prompt += f'\n声の表出候補は「{hint}」。誤認もある。言葉と文脈を優先し、分析に触れず、内心・同意・演技指示と解釈しない。'
        character_begin = time.monotonic()
        character_memories = (
            session.memory.character_memories(viewer, response.route, text) if session.character else ()
        )
        hook = (
            await asyncio.to_thread(
                claim_hook, session.store, session.s.mode, viewer, turn, text, response.route.unspoken_hooks
            )
            if response.route.dialogue_policy == 'SHIFT_TO_HOOK'
            else ''
        )
        plan = (
            session.character.plan(
                text,
                character_memories,
                background,
                initiative=session.initiative,
                epoch=session.character_epoch,
                host_speaking=response.developer_speaker,
                hook=hook,
            )
            if session.character
            else None
        )
        structured = bool(plan and getattr(session.clients.generate, 'ray_public_output', False))
        if (
            structured
            and response.developer_speaker
            and session.early.japanese_voice
            and isinstance(session.clients, EdgeClients)
        ):
            from ravora.host_reply import HostReply

            native = getattr(session.local_speech(language), 'native_acting', False) is True
            if response.delivery_job:
                response.delivery_job.offer(text, final=True)
            response.host_reply = HostReply(
                delivery,
                session.s.max_reply_chars,
                kanon=native,
                focus=draft is not None or not classify,
                source=text,
                classify=classify,
            )
        elif delivery:
            prompt += delivery.instruction()
        decoder = (
            PublicDecoder(
                structured=structured,
                buffer=SentenceBuffer(session.s.sentence_chars),
                plan=plan,
                limit=session.s.max_reply_chars,
            )
            if plan
            else None
        )
        if response.host_reply:
            from ravora.ray_character import PUBLIC_PROTOCOL

            decoder.expand_wire = response.host_reply.expand
            prompt += plan.instruction() + '\n' + PUBLIC_PROTOCOL + response.host_reply.instruction()
        elif plan:
            prompt = public_prompt(prompt, plan) if structured else prompt + plan.instruction()
        if plan:
            session.memory.character_referenced(character_memories)
        if language == 'ja-JP' and not session.initiative:
            prompt += japanese_question_direction(session.recent_questions, text)
        metrics['character_prepare_ms'] = round((time.monotonic() - character_begin) * 1000, 3)
        metrics['llm_generate_start_ms'] = round(response.elapsed(), 3)
        timing_args = {}
        if session.luna:
            timing_args['luna_sent'] = session.luna_sent
        if response.host_reply:
            timing_args['host_reply'] = True
            if session.luna:
                timing_args['continuation'] = session.luna_continuation(text)
            if not response.host_reply.classify:
                timing_args['classify_host'] = False
            if response.host_reply.focus:
                timing_args['focus_host_tail'] = True
                if session.luna is None and session.s.voice_hedge_ms != 1300:
                    timing_args['voice_hedge_ms'] = session.s.voice_hedge_ms
        if ground:
            timing_args['grounding'] = ground
            metrics['conversation_grounding'] = ground.mode
        if isinstance(session.clients, EdgeClients):
            timing_args['timings'] = metrics.setdefault(
                'luna_stream' if session.luna else 'gemini_stream', {}
            )
            timing_args['usage'] = usage
        if not session.mock and session.s.monthly_reply_llm_usd:
            if not isinstance(session.clients, EdgeClients):
                raise EdgeError('REPLY_LLM_BUDGET_MODEL_NOT_PRICED')

            def before_send(size, output, attempts):
                if not session.current(token) or not session.source_current(turn):
                    raise EdgeError('TURN_CANCELLED')
                if session.luna:
                    session.luna.dispatch(
                        session.store,
                        call,
                        size,
                        output,
                        attempts,
                        session.s.monthly_reply_llm_usd,
                        lambda: session.current(token) and session.source_current(turn),
                    )
                else:
                    session.store.dispatch_budgeted_reply(
                        call, size, output, attempts, session.s.monthly_reply_llm_usd
                    )
                metrics['provider_requests'] += 1

            timing_args['before_send'] = before_send
        pending = lead.take(text, delivery) if lead and response.host_reply else None
        options = dict(prompt=prompt, history=history, grounding=ground)
        if (
            pending
            and draft
            and not (notes or context or background or response.candidates)
            and (draft.options is None or draft.matches(text, response.host_reply, options))
        ):
            if draft.options is not None:
                draft.authorize()
            candidate = await pending
            if candidate and candidate.matches(text, response.host_reply, options):
                candidate.authorize()
                response.adopted = candidate
                if call:
                    session.store.call_state(call, 'cancelled_before_send')
                call = None
        if draft and lead.draft:
            lead.metrics['adopted'] = bool(response.adopted)
            if not response.adopted:
                if session.listening_face:
                    session.listening_face.withdraw()
                draft.discard()
        if response.adopted:
            stream = response.adopted.replay()
        else:
            if not call:
                call = response.prepare_reply()
            generation_started = True
            model = session.luna.model if session.luna else session.s.gemini_model
            if getattr(session, 'flow', None):
                session.flow.mark('model_send')
            stream = session.clients.generate(
                text,
                **timing_args,
                developer_speaker=response.developer_speaker,
                model=model,
                prompt=prompt,
                history=history,
                memories=notes,
                context=context,
                relationship=background,
                language=language,
            )
        async for delta in stream:
            if not session.current(token) or not session.source_current(turn):
                raise EdgeError('TURN_CANCELLED')
            if metrics['first_text_ms'] is None:
                if getattr(session, 'flow', None):
                    session.flow.mark('model_first')
                metrics['first_text_ms'] = response.elapsed()
            if decoder:
                outputs = decoder.feed(delta)
                if (
                    response.host_reply
                    and not response.adopted
                    and (not ground or ground.mode == 'current_turn')
                ):
                    preview = response.host_reply.preview_output(decoder.raw)
                    if preview and grounded_output(preview) == preview:
                        metrics['preview_ready_ms'] = response.elapsed()
                        await response.put(preview)
                    elif preview:
                        response.host_reply.preview = None
                for output in outputs:
                    output = grounded_output(output)
                    metrics['characters'] += len(output.speech)
                    if metrics['characters'] > session.s.max_reply_chars:
                        raise EdgeError('REPLY_CHARACTER_LIMIT')
                    metrics.setdefault('public_output_ready_ms', response.elapsed())
                    reply.append((' ' if reply else '') + output.speech)
                    await response.emit({'kind': 'character_action', **output.action()})
                    await response.emit({'kind': 'text', 'text': output.speech})
                    await response.put(output)
            else:
                metrics['characters'] += len(delta)
                if metrics['characters'] > session.s.max_reply_chars:
                    raise EdgeError('REPLY_CHARACTER_LIMIT')
                reply.append(delta)
                await response.emit({'kind': 'text', 'text': delta})
                await response.put(delta)
        if decoder:
            for output in decoder.feed('', final=True):
                output = grounded_output(output)
                metrics['characters'] += len(output.speech)
                if metrics['characters'] > session.s.max_reply_chars:
                    raise EdgeError('REPLY_CHARACTER_LIMIT')
                metrics.setdefault('public_output_ready_ms', response.elapsed())
                reply.append((' ' if reply else '') + output.speech)
                await response.emit(
                    {'kind': 'character_action', 'anticipate': bool(response.host_reply), **output.action()}
                )
                await response.emit({'kind': 'text', 'text': output.speech})
                if not response.host_reply or not response.host_reply.preview:
                    await response.put(output)
                if response.host_reply:
                    if response.host_reply.classify:
                        metrics['host_delivery_selected'] = response.host_reply.decision
                        metrics['host_delivery_model'] = response.host_reply.model_choice
                    else:
                        metrics['host_delivery_disabled'] = True
                    if response.host_reply.kanon:
                        metrics['voice_acting'] = response.host_reply.acting
                    metrics['host_capability_corrected'] = response.host_reply.corrected
            metrics['character_state_updates'] = session.character.metrics()['state_updates']
        if call and session.luna:
            session.luna.accept(session.store, call, usage)
        elif call:
            session.store.call_state(call, 'accepted')
    except BaseException as exc:
        if isinstance(exc, CharacterError):
            session.character.format_error()
            metrics['character_output_format_errors'] = 1
            exc = EdgeError(str(exc))
        if call and session.luna:
            session.luna.failed(session.store, call)
        elif call:
            response.failed(call, exc)
        response.errors.append(error_code(exc))
    finally:
        if call and generation_started and not session.luna:
            session.store.call_usage(
                call,
                usage
                if isinstance(session.clients, EdgeClients)
                else getattr(session.clients, 'llm_usage', {}),
            )
        await response.put(None)
