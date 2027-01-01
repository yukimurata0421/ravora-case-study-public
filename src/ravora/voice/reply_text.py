"""本人用の応答生成。資料と下書きの再照合、モデル呼出と実績の記録を担当する。"""

import asyncio
import re
import time
from dataclasses import replace

from ravora import voice_trace
from ravora.conversation_grounding import (
    current_evidence,
    dialogue_evidence,
    followup_subject,
    opening_evidence,
)
from ravora.developer_identity import viewer_key
from ravora.edge_grpc import EdgeClients, EdgeError
from ravora.luna_transport import VoiceLinkError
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
from ravora.reference_trace import capture as capture_reference
from ravora.relationships import viewer_details_supplied
from ravora.reply_generation import SentenceBuffer
from ravora.semantic_memory import load_speech_background
from ravora.voice import utterance
from ravora.voice.errors import error_code


def _rejected_voice_reply(text):
    """不適合な先行出力の代わり。認識確定後の単独の表情依頼にだけ演技で応じる。"""
    words = re.sub(r'\s+', '', text)
    if utterance.NAMED_REQUEST.fullmatch(words):
        for request, line, face in (
            ('笑って', 'ふふっ。', 'joy'),
            ('喜んで', 'わあ、うれしい！', 'joy'),
            ('驚いて', 'えっ、びっくり！', 'surprise'),
            ('怒って', 'もう、ぷんぷんよ。', 'concerned'),
            ('泣いて', 'ううっ、ぐすん。', 'concerned'),
            ('楽しんで', 'わくわくするね！', 'joy'),
        ):
            if request in words:
                return PublicOutput(line, face, 'none')
    return PublicOutput('ごめんね、今の返事をうまくまとめられなかったわ。', 'concerned', 'none')


async def _matching_draft(
    response, delivery, options, context, *, confirmed_owner, message_for_reply, notes, background
):
    """下書きの要求と参照元が確定時も一致する場合にだけ、その案を返す。"""
    session = response.session
    lead = response.lead
    draft = response.draft
    text = response.text
    # Lunaの送信内容は表出推定に依存しない。確定後の推定で再解釈し、
    # 実際の要求・履歴・根拠は下の matches で別途照合する。
    pending = (
        lead.take(text, delivery, delivery_in_prompt=not session.luna)
        if lead and response.host_reply
        else None
    )
    if pending and draft and draft.options is None and draft.finalizing:
        # まだ照合すべき要求本文がない。最終資料を待つ要求をここで待たない。
        draft.discard()
        pending = None
    if (
        pending
        and draft
        and not (notes or background or response.candidates)
        and (
            (draft.options is None and not context)
            or draft.matches(text, response.host_reply, options, context)
        )
    ):
        if draft.options is not None:
            if session.session_memory and confirmed_owner and message_for_reply == text:
                draft.bind_final(context)
            draft.authorize()
        candidate = await pending
        if candidate and candidate.matches(text, response.host_reply, options, context):
            if not await candidate.revalidate(context):
                raise EdgeError('CONVERSATION_GROUNDING_SOURCE_REVOKED')
            return candidate
    elif (
        not pending
        and draft
        and response.host_reply
        and confirmed_owner
        and session.session_memory
        and message_for_reply == text
        and not (notes or background or response.candidates)
    ):
        return await draft.final_pending(text, response.host_reply, options, context)
    return None


async def generate(response):
    """一つの応答の本文を検証し、合成キューに渡す。送信結果が未確定のときは再送しない。"""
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
        confirmed_owner = False
        message_for_reply = text
        if getattr(session.store, 'console_allowance', None) is not None:
            from ravora.developer_reference import (
                held,
                local_privacy_reply,
                owner_message,
            )
            from ravora.luna_budget import ConsoleLimits
            from ravora.public_privacy import contact_details

            confirmed_owner = bool(
                response.developer_speaker
                and not session.mock
                and not session.initiative
                and viewer == session.store.console_owner == viewer_key('developer', session.s.developer_id)
                and isinstance(getattr(session.luna, 'limits', None), ConsoleLimits)
                and session.luna.limits == session.store.console_allowance
            )
            current_message = (
                owner_message(text)
                if confirmed_owner
                else ''
                if held(text) or contact_details(text)
                else text
            )
            if current_message and current_message != text:
                metrics['private_viewer_masked'] = True
                message_for_reply = current_message
                if draft:
                    draft.discard()
            if not current_message:
                if draft:
                    draft.discard()
                metrics['private_input_held'] = True
                voice_trace.mark('protected')
                if language != 'ja-JP':
                    line = 'I keep viewer information, messages and credentials private.'
                elif confirmed_owner:
                    line = local_privacy_reply(text)
                else:
                    line = '視聴者の情報や投稿、認証情報は伏せてお話しするね。'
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
        owner_text = (
            response.typed
            and confirmed_owner
            and language == 'ja-JP'
            and getattr(session.luna, 'owner_trial', None)
        )
        if (
            owner_text
            and message_for_reply == text
            and getattr(session.store, 'owner_nano_local', False)
            and getattr(session.store, 'wiki_socket', None)
        ):
            from ravora import jawiki

            jawiki.start(session.store.wiki_socket, lambda: session.input_current(key), metrics, typed=True)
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
        material = draft.take_material(text) if response.spoken_lookup and draft else None

        def read_context():
            if not (
                response.owner_lookup
                or (response.rag and session.s.memory_enabled and session.s.context_enabled)
            ):
                return []
            extra = dict(continuation=session.luna_continuation(text)) if response.spoken_lookup else {}
            if (
                session.session_memory
                and response.spoken_lookup
                and confirmed_owner
                and message_for_reply == text
            ):
                extra['voice_session'] = session.inbox.session
            if material is not None:
                extra['preview'] = material
            return session.store.recall_context(
                viewer,
                text,
                scope=session.s.mode,
                developer_id=session.s.developer_id,
                limit=session.s.context_max_items,
                max_chars=session.s.context_max_chars,
                turn_id=turn,
                **extra,
            )

        def read_background():
            return load_speech_background(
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

        parallel = (response.spoken_lookup and response.owner_lookup and session.session_memory
                    and getattr(session.luna, 'owner_trial', None) == 'B3')
        if not parallel:
            history, context = read_background()
        if response.spoken_lookup:
            # 確定した本人の入力と現在の参照権限で再検索する。応答待ちもマイクを止めない。
            # 同一発話の確定後に独立した読取を開始する。履歴も参照権限も取り直す。
            async def final_context():
                with capture_reference(metrics, 'final', dispatched=bool(session.luna_sent)):
                    return await asyncio.to_thread(read_context)
            if parallel:
                (history, _), context = await asyncio.gather(
                    asyncio.to_thread(read_background), final_context())
            else:
                context = await final_context()
            if material is not None:
                metrics['material_reused'] = material.reused
                metrics['search_plan_reused'] = material.plan_reused
                if material.plan_reused:
                    voice_trace.mark('db_cache', 1, 0, 6)
            voice_trace.mark('db_count', len(context), 2)
            if not session.current(token) or not session.source_current(turn):
                raise EdgeError('TURN_CANCELLED')
        elif response.owner_lookup:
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
            and (session.early.japanese_voice or owner_text)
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
                focus=bool(owner_text) or draft is not None or not classify,
                source=text,
                classify=classify,
            )
            if session.luna and confirmed_owner and message_for_reply == text:
                response.host_reply.bind_edit_intervals(context)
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
            if confirmed_owner:
                timing_args['confirmed_owner'] = True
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

            def reserve(size, output, attempts):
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

            def publish(size, output, attempts):
                if (
                    session.luna
                    and session.session_memory
                    and (not session.current(token) or not session.source_current(turn))
                ):
                    raise EdgeError('TURN_CANCELLED')
                voice_trace.mark('model_send', size, output)
                metrics['provider_requests'] += 1

            def before_send(*args):
                reserve(*args)
                publish(*args)

            if session.luna and session.session_memory:
                from ravora.luna_transport import VoiceReservation

                before_send = VoiceReservation(reserve, publish)
            timing_args['before_send'] = before_send
        response.adopted = await _matching_draft(
            response,
            delivery,
            dict(prompt=prompt, history=history, grounding=ground),
            context,
            confirmed_owner=confirmed_owner,
            message_for_reply=message_for_reply,
            notes=notes,
            background=background,
        )
        if response.adopted:
            response.adopted.authorize()
            # 再発声後に未応答の要求へ合流した場合も、送信元の時刻をたどれるようにする。
            voice_trace.mark(
                'adopt',
                int(bool(response.adopted.voice)),
                lead.metrics.get('draft_pending_source', 0),
                branch=response.adopted.trace_number,
            )
            if call:
                session.store.call_state(call, 'cancelled_before_send')
            call = None
        if draft and lead.draft:
            lead.metrics['adopted'] = bool(response.adopted)
            if lead.metrics.get('overlap_draft'):
                lead.metrics['overlap_adopted'] = bool(response.adopted and lead.attempts == 1)
            if not response.adopted:
                if session.listening_face:
                    session.listening_face.withdraw()
                draft.discard()
                if (
                    confirmed_owner
                    and session.session_memory
                    and draft.total_requests
                    and session.s.monthly_reply_llm_usd
                ):
                    timing_args['before_send'] = replace(timing_args['before_send'], discarded_draft=True)
        if response.adopted:
            stream = response.adopted.replay()
        else:
            if not call:
                call = response.prepare_reply()
            generation_started = True
            model = session.luna.model if session.luna else session.s.gemini_model
            voice_trace.mark('model', int(session.mock))
            # 視聴者の節を除いた場合は、継続文・前の資料からも復元しない。
            if message_for_reply != text:
                if not confirmed_owner or getattr(session.clients, 'luna', None) is not session.luna:
                    raise EdgeError('LUNA_VOICE_INPUT_HELD')
                timing_args.pop('continuation', None)
                timing_args.pop('grounding', None)
                stream = session.clients.generate(
                    message_for_reply,
                    **timing_args,
                    developer_speaker=True,
                    model=model,
                    language=language,
                )
            else:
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
            if not response.adopted:
                voice_trace.mark(
                    'model_first' if metrics['first_text_ms'] is None else 'model_delta', len(delta)
                )
            if metrics['first_text_ms'] is None:
                metrics['first_text_ms'] = response.elapsed()
            if decoder:
                outputs = decoder.feed(delta)
                if (
                    response.host_reply
                    and not response.adopted
                    and (not ground or ground.mode == 'current_turn')
                ):
                    if (
                        session.luna
                        and session.s.voice_local_overlap
                        and response.host_reply.kanon
                        and getattr(response.local_voice, 'route', None) == 'irodori'
                        and not response.host_reply.preview
                        and not response.local_line
                    ):
                        line = response.host_reply.closed_speech(decoder.raw)
                        if (
                            not line
                            and response.head is None
                            and getattr(session.luna, 'first_sentence', False)
                        ):
                            from ravora.local_voice import IrodoriStream, PrivateHead

                            prefix = response.host_reply.sentence_prefix(decoder.raw)
                            if prefix and isinstance(response.local_voice, IrodoriStream):
                                first = PublicOutput(prefix[0], 'neutral', 'none')
                                if grounded_output(first) == first:
                                    ticket = response.prepare(
                                        'tts', 'synthesize_parts', response.local_voice.voice, local=True
                                    )
                                    response.head = PrivateHead(
                                        response.local_voice,
                                        *prefix,
                                        ticket,
                                        lambda: session.current(token) and session.source_current(turn),
                                    )
                                    metrics['first_sentence_ready_ms'] = response.elapsed()
                        if line:
                            candidate = PublicOutput(line, 'neutral', 'none')
                            if grounded_output(candidate) == candidate:
                                response.local_line = line
                                metrics['local_line_ready_ms'] = response.elapsed()
                                voice_trace.mark('tts_ready')
                                await response.put(candidate)
                    preview = (
                        None if response.local_line else response.host_reply.preview_output(decoder.raw)
                    )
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
        if not response.adopted:
            voice_trace.mark('model_end')
        if call and session.luna and getattr(session.store, 'owner_settlement', None) is not None:
            from ravora.luna_settlement import handoff

            received = handoff(session.store, call, usage)
            call = None  # 以降の取消・出力検査は受領済みの料金に影響させない。
            await received
        elif call and session.luna and confirmed_owner and session.session_memory:
            # 本人用の同期台帳でも、受領済みの料金は回答の最終検査より先に精算する。
            session.luna.accept(session.store, call, usage)
            call = None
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
                if not response.local_line and (not response.host_reply or not response.host_reply.preview):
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
                    if getattr(response.host_reply, 'incomplete', False):
                        metrics['host_incomplete_speech'] = True
            metrics['character_state_updates'] = session.character.metrics()['state_updates']
        if call and session.luna:
            session.luna.accept(session.store, call, usage)
        elif call:
            session.store.call_state(call, 'accepted')
    except BaseException as exc:
        if generation_started and not response.adopted:
            voice_trace.mark('model_error')
        if isinstance(exc, CharacterError):
            session.character.format_error()
            metrics['character_output_format_errors'] = 1
            exc = EdgeError(str(exc))
        if call and session.luna:
            if isinstance(exc, VoiceLinkError) and generation_started:
                session.luna.failed(session.store, call, exc)
            else:
                session.luna.failed(session.store, call)
        elif call:
            response.failed(call, exc)
        if confirmed_owner and draft and error_code(exc) == 'LUNA_VOICE_ALREADY_SENT':
            exc = draft.failed_duplicate(exc) or exc
        if confirmed_owner and isinstance(exc, VoiceLinkError):
            response.link_failure = exc
            metrics['luna_failure'] = exc.details
        if (
            error_code(exc) == 'LUNA_VOICE_ALREADY_SENT'
            and confirmed_owner
            and session.session_memory
            and language == 'ja-JP'
            and message_for_reply == text
            and draft
            and draft.rejected_duplicate(exc)
            and not response.adopted
            and not reply
            and not response.local_line
            and not response.head
            and session.current(token)
            and session.source_current(turn)
        ):
            # 不採用の生成文は使わず、自動再送もしない。照会結果を漏らさない
            # 固定の案内と、検査済みの通常回答を評価記録で区別する。
            output = _rejected_voice_reply(text)
            if response.host_reply and response.host_reply.kanon:
                # 不採用の演技指定は引き継がない。空欄のままでは端末内の合成が失敗する。
                response.host_reply.acting = 'normal'
                metrics['voice_acting'] = 'normal'
            metrics.update(
                invalid_draft_local_reply=True,
                characters=len(output.speech),
                first_text_ms=response.elapsed(),
                public_output_ready_ms=response.elapsed(),
            )
            reply.append(output.speech)
            await response.emit({'kind': 'character_action', **output.action()})
            await response.emit({'kind': 'text', 'text': output.speech})
            await response.put(output)
            return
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
