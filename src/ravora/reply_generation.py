"""Generation, language checks and validation before a sentence reaches synthesis."""

from copy import copy
from dataclasses import replace
import json
from pathlib import Path
import re
import threading
import time

from ravora import twitch_viewer_role
from ravora.providers import GeminiStreamConnection, GeminiText, ProviderError
from ravora.public_privacy import contact_details
from ravora.ray_character import CharacterError, CharacterOpening, PublicDecoder, PublicOutput
from ravora.spoken_language import (
    RecordedReply,
    explicit_unsupported_request,
    fixed_reply,
    japanese_reply_parts,
    readable,
)

from ravora import reply_output
from ravora.reply_output import (
    SentenceBuffer as SentenceBuffer,
    host_greeting_reply as host_greeting_reply,
)


class ReplyGeneration:
    """One text producer. Decoder state is private to this worker."""

    def __init__(self, turn):
        self.turn = turn

    def generate(self):
        turn = self.turn
        controller = turn.controller
        if turn.live_host:
            turn.metrics['host_timing']['generate_enter'] = time.time()
        self.speaker = {}
        self.characters = 0
        self.key = None
        try:
            if self.queue_prepared_reply():
                return
            if turn.wait_for_selection:
                self.await_selection()
            luna_only = getattr(controller.store, 'luna_only', False) is True
            if luna_only:
                if not turn.current():
                    return
                # 台帳には実際に選んだ生成元だけを記録。発話前に削除と根拠を再確認する。
                turn.prepare_context(None)
            else:
                self.key = turn.calls.prepared(
                    'gemini', 'generate', {'comment_characters': len(turn.comment), 'history_turns': len(turn.history) // 2}
                )
                if not turn.dispatch_reply(self.key):
                    return
            buffer = SentenceBuffer(controller.s.sentence_chars)
            plan = self.configure_request(buffer)
            if 'public_line' in turn.generation_decision:
                self.queue_authored_line(plan)
                return
            luna = getattr(controller, 'luna_live', None)
            if (luna_only and turn.live_host and getattr(luna,'allow_live_host_text',False)
                    and self.decoder and self.decoder.structured):
                from ravora.llm.openai.chat import live_host
                output = live_host(luna,turn)
                turn.extension = None
                self.decoder.language_result = (turn.fallback, 1.0)
                self.pinned_language = turn.fallback
                self.enqueue(output)
                return
            if (luna_only and turn.initiative and getattr(luna,'public_interactions',False)
                    and self.decoder and self.decoder.structured):
                from ravora.llm.openai.initiative import Initiative
                self.initiative_writer = Initiative(luna,turn,self.speaker.get('world_offer'))
                output = self.initiative_writer.opening()
                turn.extension = None
                self.decoder.language_result = (turn.fallback, 1.0)
                self.pinned_language = turn.fallback
                self.enqueue(output)
                return
            if (luna and turn.twitch_viewer and turn.voices and self.decoder and self.decoder.structured
                    and (not self.speaker.get('on_air_cue') or luna.asks_board(turn)
                         or getattr(luna, 'public_interactions', False))
                    and self.pinned_language in (None, turn.fallback)
                    and self.queue_luna_viewer(luna)):
                return
            if luna_only:
                raise ProviderError('LUNA_REPLY_UNAVAILABLE')
            self.prepare_lead()
            self.stream_primary(buffer)
            if self.pending and turn.current():
                self.resolve_language()
        except Exception as exc:
            if isinstance(exc, CharacterError):
                controller.character.format_error()
                turn.metrics['character_output_format_errors'] = 1
                exc = ProviderError(str(exc))
            try:
                code = (
                    turn.calls.failed(self.key, 'gemini', exc)
                    if self.key
                    else (str(exc) if isinstance(exc, ProviderError) else 'CONVERSATION_STORAGE_FAILED')
                )
            except Exception:
                code = 'CONVERSATION_STORAGE_FAILED'
            turn.producer_error.append(code)
        finally:
            # Release any budget callback that closes over this producer.
            self.speaker.pop('before_send', None)
            try:
                if turn.extension and turn.current() and turn.original_pieces and not turn.producer_error:

                    def review_optional():
                        try:
                            turn.finish_with_extension()
                        except Exception as exc:
                            turn.metrics.setdefault('extension', {}).update(outcome='error', code=type(exc).__name__)

                    reviewer = threading.Thread(target=review_optional, daemon=True)
                    reviewer.start()
                    while turn.current() and reviewer.is_alive() and not turn.extension.skip_reason():
                        reviewer.join(0.015)
                    if reviewer.is_alive() and turn.extension.skip_reason():
                        turn.metrics.setdefault('extension', {})['outcome'] = turn.extension.skip_reason()
            except Exception as exc:
                turn.metrics.setdefault('extension', {}).update(outcome='error', code=type(exc).__name__)
            finally:
                turn.put(None)

    def queue_luna_viewer(self, luna):
        turn = self.turn
        try:
            output = luna.viewer(turn)
        except ProviderError:
            self.hold_gemini('LUNA_VIEWER_HELD')
            raise
        if output is None:
            return False
        self.hold_gemini('LUNA_VIEWER_REPLY')
        if turn.current():
            self.decoder.language_result = (turn.fallback, 1.0)
            self.pinned_language = turn.fallback
            turn.metrics['first_text_ms'] = round((turn.controller.clock() - turn.start) * 1000, 2)
            if not getattr(luna, 'public_interactions', False) or 'luna_reply' not in turn.metrics:
                turn.extension = None
            self.enqueue(output)
        return True

    def hold_gemini(self, reason):
        if self.key is None:
            return
        # dispatch_reply は予算付きの生成ではまだ送信を行っていない。
        key, self.key = self.key, None
        self.turn.controller.store.call_state(key, 'held', code=reason)
        self.turn.publish('call_held', call_id=key, provider='gemini', code=reason)

    def queue_prepared_reply(self):
        """Return True if a studio segment or a fixed response owns this turn."""
        turn = self.turn
        controller = turn.controller
        if turn.desk:

            def ask(prompt, data, schema):
                review = data.get('action') == 'tier_review'
                tokens = 1200 if turn.desk.cue.kind == 'tier' else 512
                return turn.calls.inquiry(
                    None,
                    'desk_' + data['action'],
                    lambda book: controller.text.inquiry_request(
                        prompt, data, schema, tokens, 0.25 if review else 0.65, book, compact=True
                    ),
                    valid=lambda: controller.reply_playable is None or controller.reply_playable(),
                )

            cloud = controller.s.mode == 'cloud' and controller.s.api_enabled and controller.s.monthly_reply_llm_usd
            turn.metrics['desk'] = {}
            luna = getattr(controller, 'luna_live', None)
            stream = luna.tier(turn) if luna and cloud else None
            if stream is None:
                external = cloud and getattr(controller.store, 'luna_only', False) is not True
                stream = turn.desk.outputs(ask if external else None, turn.metrics['desk'], max_chunks=controller.s.max_chunks)
            for output in stream:
                if turn.initiative:
                    turn.metrics['initiative_lines_selected'] = turn.desk.chunks
                if not turn.current():
                    return True
                if turn.metrics['first_sentence_ms'] is None:
                    turn.metrics['first_text_ms'] = turn.metrics['first_sentence_ms'] = round(
                        (controller.clock() - turn.start) * 1000, 2
                    )
                turn.publish('character_action', **output.action())
                turn.put(output)
            return True
        if turn.series:
            turn.metrics['conversation_series'] = dict(
                preparation=turn.series.preparation,
                parent=turn.series.parent,
                depth=turn.series.depth,
                question=turn.series.question,
                next_question=turn.series.next_question,
                listener_card=turn.series.listener_card,
                observations=turn.series.observations,
                stance=turn.series.stance,
                source=turn.series.offer.fact.citation if turn.series.offer else None,
            )
            if getattr(turn.series, 'article_url', ''):
                turn.metrics['conversation_series']['article'] = turn.series.article_citation
            turn.metrics['initiative_lines_selected'] = len(turn.series.lines)
            for line in turn.series.lines:
                if not turn.current():
                    return True
                output = PublicOutput(line)
                turn.publish('character_action', **output.action())
                turn.put(output)
            return True
        if turn.public_recap:
            # Repeat only a completed public utterance from this program's playout ledger.
            turn.metrics['conversation_grounding'] = 'previous_topic'
            turn.metrics['first_sentence_ms'] = turn.metrics['public_output_ready_ms'] = round(
                (controller.clock() - turn.start) * 1000, 2
            )
            sentence = PublicOutput(turn.public_recap)
            turn.publish('character_action', **sentence.action())
            turn.put(sentence)
            return True
        if getattr(turn,'private_reply',False) is True:
            from ravora.llm import recall
            turn.extension = None
            if not turn.current():
                return True
            sentence = PublicOutput(recall.answer(turn))
            turn.speech = turn.voices[turn.fallback]
            turn.metrics['tts_route'] = dict(language=turn.fallback, decision='local_only', voice=turn.speech.voice)
            turn.metrics['first_sentence_ms'] = turn.metrics['public_output_ready_ms'] = round(
                (controller.clock() - turn.start) * 1000, 2)
            if turn.current():
                turn.publish('character_action', **sentence.action())
                turn.put(sentence)
            return True
        if turn.voices and explicit_unsupported_request(turn.comment):
            if not turn.current():
                return True
            turn.speech = turn.voices[turn.fallback]
            turn.metrics['tts_route'] = {
                'input_language': 'und',
                'confidence': None,
                'threshold': turn.threshold,
                'fallback_language': turn.fallback,
                'language': turn.fallback,
                'voice': turn.speech.voice,
                'decision': 'explicit_unsupported_request',
            }
            turn.metrics['speech_language_guard'] = {'language': turn.fallback, 'action': 'available'}
            sentence = self.select_fixed('available', turn.fallback)
            turn.metrics['first_sentence_ms'] = turn.metrics['public_output_ready_ms'] = round(
                (controller.clock() - turn.start) * 1000, 2
            )
            turn.publish('character_action', **sentence.action())
            turn.put(sentence)
            return True
        return False

    def await_selection(self):
        turn = self.turn
        controller = turn.controller
        wait_started = time.monotonic()
        deadline_at = wait_started + controller.s.semantic_wait_ms / 1000
        turn.semantic_done.wait(controller.s.semantic_wait_ms / 1000)
        if turn.semantic_result.get('ready_at', float('inf')) <= deadline_at:
            turn.generation_decision.update(
                value=turn.semantic_result['value'], reaction=turn.semantic_result['reaction']
            )
        turn.metrics['semantic_wait_ms'] = round((time.monotonic() - wait_started) * 1000, 3)
        if turn.use_viewer_recall:
            turn.recall['wait_ms'] = turn.metrics['semantic_wait_ms']
            value = turn.generation_decision.get('value') or {}
            if value.get('reference') == 'unavailable' or (
                not value and turn.semantic_done.is_set() and not turn.semantic_result
            ):
                turn.recall['outcome'] = 'unavailable'
            else:
                turn.recall['outcome'] = 'abstained' if value else 'deadline'

    def configure_request(self, buffer):
        turn = self.turn
        controller = turn.controller
        if isinstance(controller.text, GeminiText):
            self.speaker['developer_speaker'] = turn.developer_speaker
        if turn.ground and isinstance(controller.text, GeminiText):
            self.speaker['grounding'] = turn.ground
        if turn.twitch_viewer and isinstance(controller.text, GeminiText):
            self.speaker['unverified_twitch_viewer'] = True
        self.cue = getattr(controller, 'on_air_cue', None)
        if (
            self.cue
            and isinstance(controller.text, GeminiText)
            and (turn.twitch_viewer or turn.live_host)
            and not turn.take
            and not (turn.use_viewer_recall and turn.eligible)
            and time.monotonic() < self.cue.until
            and not (turn.ground and (turn.ground.offer or turn.ground.mode == 'previous_topic'))
        ):
            self.speaker['on_air_cue'] = self.cue
            turn.metrics['on_air_context'] = {
                'lines': len(self.cue.lines),
                'moves': len(self.cue.moves),
                'action': self.cue.action,
            }
        if isinstance(controller.text, GeminiText) and 'japanese_turn' in turn.generation_decision:
            self.speaker['japanese_turn'] = turn.generation_decision['japanese_turn']
        if (
            isinstance(turn.followup, CharacterOpening)
            and turn.followup.board_question
            and isinstance(controller.text, GeminiText)
        ):
            self.speaker['what_if_topic'] = turn.followup.board_question
        if turn.brief and isinstance(controller.text, GeminiText):
            self.speaker['brief_opening'] = True
            if isinstance(turn.followup, CharacterOpening):
                if offer := getattr(turn.followup, 'offer', None):
                    self.speaker['world_offer'] = offer
                if turn.followup.monologue_style:
                    self.speaker['monologue_style'] = turn.followup.monologue_style
                if turn.followup.recent_openings:
                    self.speaker['recent_openings'] = turn.followup.recent_openings
            if getattr(turn.followup, 'greeting', False):
                self.speaker['greet_room'] = True
        if isinstance(controller.text, GeminiText) and turn.live_host:
            self.speaker['live_host'] = True
            if turn.cooldown:
                self.speaker['omit_host_address'] = True
        if turn.typed_host:
            self.speaker['short_host'] = True
            controller.text.prompt += (
                '\nFor a Japanese reply to the co-host, sentence one is your answer in 6–12 characters '
                'including its final punctuation. For a longer English reply, open with a short, '
                'standalone sentence or clause ending in punctuation. For a yes/no question, immediately state your position. '
                'The host submitted text; you received no audio for this message. '
                'Do not echo the question. ' + turn.generation_decision.get('host_direction', '')
            )
        if controller.s.mode == 'cloud' and controller.s.monthly_reply_llm_usd:
            if not isinstance(controller.text, GeminiText):
                raise ProviderError('REPLY_LLM_BUDGET_MODEL_NOT_PRICED')

            def before_send(size, output, attempts):
                if not turn.current():
                    raise ProviderError('TURN_CANCELLED')
                if turn.typed_host:
                    turn.metrics['host_timing']['budget_start'] = time.time()
                controller.store.dispatch_budgeted_reply(
                    self.key, size, output, attempts, controller.s.monthly_reply_llm_usd
                )
                if turn.typed_host:
                    turn.metrics['host_timing']['budget_end'] = time.time()
                turn.calls.count_request()
                turn.publish('call_dispatched', call_id=self.key, provider='gemini')

            self.speaker['before_send'] = before_send
        if turn.voices:
            self.speaker['language_route'] = (turn.fallback, turn.threshold)
            self.pinned_language = turn.reply_language()
            if self.pinned_language:
                self.speaker['reply_language'] = self.pinned_language
            if 'Kokoro' in turn.voices['en'].voice and re.search(
                r'\b(?:tts|voice|engine|qwen[\d.]*|kokoro)\b|音声(?:合成|モデル)', turn.comment, re.I
            ):
                self.speaker['english_voice_fact'] = True
        plan = turn.generation_decision.get('character_plan')
        self.decoder = (
            PublicDecoder(
                structured=bool(getattr(controller.text.stream, 'ray_public_output', False)),
                buffer=buffer,
                plan=plan,
                limit=controller.s.max_reply_chars,
                language_routing=bool(turn.voices),
                expand_wire=getattr(controller.text, 'expand_studio_output', None),
            )
            if controller.character
            else None
        )
        self.pending = None
        self.call_timing = None
        return plan

    def queue_authored_line(self, plan):
        turn = self.turn
        controller = turn.controller
        if not turn.current():
            return
        # Any validation failure below belongs to this local turn; Gemini stayed held.
        self.key = None
        language = turn.generation_decision.get('public_language', controller.s.language[:2])
        turn.speech = turn.voices[language]
        line = turn.generation_decision['public_line']
        output = PublicOutput.validate(
            dict(speech=line, expression=plan.expression, motion=plan.motion), limit=controller.s.max_reply_chars
        )
        checked = self.checked_memory_output(output, language)
        if turn.typed_host and checked is not None and checked.speech == line:
            from ravora import host_text

            turn.speech = host_text.recorded(turn.speech, line)
            turn.metrics['host_recorded'] = isinstance(turn.speech, RecordedReply)
        if checked is not None and turn.current():
            turn.metrics['tts_route'] = dict(
                input_language=language,
                confidence=None,
                threshold=turn.threshold,
                fallback_language=turn.fallback,
                language=language,
                voice=turn.speech.voice,
                decision='authored_public_reply',
            )
            turn.metrics['first_sentence_ms'] = turn.metrics['public_output_ready_ms'] = round(
                (controller.clock() - turn.start) * 1000, 2
            )
            if turn.generation_decision.get('confirmed_subject'):
                turn.metrics['subject_confirmation'] = {'acknowledgment': checked.speech}
            self.emit_speech(checked)

    def prepare_lead(self):
        turn = self.turn
        controller = turn.controller
        lead = turn.generation_decision.get('known_lead')
        if lead and (
            contact_details(lead)
            or turn.twitch_viewer
            and twitch_viewer_role.unsafe_speech(lead, claimed=turn.claimed_role)
        ):
            lead = None
        if lead and turn.current():
            from concurrent.futures import Future
            from tempfile import TemporaryDirectory

            lead_voice = turn.voices['ja']
            result = Future()
            turn.lead_render = (lead, lead_voice, result)
            book_send = self.speaker.get('before_send')

            def synthesize_lead():
                job = None
                try:
                    job = turn.calls.prepared(
                        'tts',
                        'synthesize',
                        {'characters': len(lead), 'chunk': 0, 'purpose': 'candidate_lead'},
                        voice=lead_voice,
                    )
                    if not turn.calls.dispatch(job, 'tts', voice=lead_voice):
                        raise ProviderError('TURN_CANCELLED')
                    with TemporaryDirectory(dir=controller.output) as directory:
                        path = Path(directory) / 'lead.wav'
                        pcm = []
                        timing = lead_voice.create(lead, path, on_pcm=pcm.append)
                        # 候補音声は確定まで非公開。複数パケットでも一文として取り出す。
                        if not pcm or not all(pcm) or not 0 < timing['duration'] <= 12:
                            raise ProviderError('INVALID_TTS_RESULT')
                        wav = path.read_bytes()
                    turn.calls.received(job, 'tts')
                    turn.calls.accepted(job, 'tts')
                    result.set_result((job, timing, wav, b''.join(pcm)))
                except Exception as exc:
                    try:
                        if job and turn.current():
                            turn.calls.failed(job, 'tts', exc, voice=lead_voice)
                    finally:
                        result.set_exception(exc)

            def prepare_voice(size, output, attempts):
                if book_send:
                    book_send(size, output, attempts)
                if not turn.current():
                    raise ProviderError('TURN_CANCELLED')
                thread = threading.Thread(target=synthesize_lead, daemon=True)
                turn.aux.append(thread)
                thread.start()

            self.speaker['before_send'] = prepare_voice

    def stream_primary(self, buffer):
        turn = self.turn
        controller = turn.controller
        got_response = False
        self.raw_stream = []
        self.spec_started = False
        self.spec_re_meta = re.compile(
            r'"intent"\s*:\s*"([a-z_]+)".*?"tone"\s*:\s*"([a-z_]+)".*?"s"\s*:\s*"((?:[^"\\]|\\.)*)', re.S
        )

        for delta in self.stream_reply('primary'):
            if not got_response:
                turn.calls.received(self.key, 'gemini')
                got_response = True
            if not turn.current():
                break
            if not isinstance(delta, str):
                raise ProviderError('INVALID_GENERATED_TEXT')
            if turn.metrics['first_text_ms'] is None:
                turn.metrics['first_text_ms'] = round((controller.clock() - turn.start) * 1000, 2)
            if not self.spec_started and turn.live_host and turn.voice_turn:
                self.raw_stream.append(delta)
                self.maybe_speculate_lead()
            if not self.decoder:
                self.characters += len(delta)
                if self.characters > controller.s.max_reply_chars:
                    raise ProviderError('REPLY_CHARACTER_LIMIT')
            for sentence in self.decoder.feed(delta) if self.decoder else buffer.feed(delta):
                self.enqueue(sentence)
        if turn.current():
            for sentence in self.decoder.feed('', final=True) if self.decoder else buffer.feed('', final=True):
                self.enqueue(sentence)
        controller.store.call_usage(self.key, getattr(controller.text, 'usage', {}))
        turn.calls.accepted(self.key, 'gemini')

    def resolve_language(self):
        turn = self.turn
        controller = turn.controller
        action, target = self.pending
        turn.metrics['speech_language_guard'] = {'language': target, 'action': action}
        guard = turn.metrics['speech_language_guard']
        if action == 'repair':
            self.key = turn.calls.prepared(
                'gemini', 'generate', {'purpose': 'speech_language_repair', 'language': target}
            )
            try:
                controller.text.usage = {}
                if not turn.dispatch_reply(self.key, repair=True):
                    return
                # Dispatch refreshed the retrieval context. Keep the original comment
                # and target voice fixed, even if the second classification differs.
                repair = PublicDecoder(
                    structured=True,
                    plan=turn.generation_decision.get('character_plan'),
                    limit=controller.s.max_reply_chars,
                    language_routing=bool(turn.voices),
                    expand_wire=getattr(controller.text, 'expand_studio_output', None),
                )
                started = False
                for delta in self.stream_reply('language_repair', speech_repair_language=target):
                    if not started:
                        turn.calls.received(self.key, 'gemini')
                        started = True
                    if not turn.current():
                        break
                    repair.feed(delta)
                if not turn.current():
                    controller.store.call_usage(self.key, getattr(controller.text, 'usage', {}))
                    turn.calls.accepted(self.key, 'gemini')
                    return
                (result,) = repair.feed('', final=True)
                if self.call_timing is not None:
                    self.call_timing['validated_speech_ms'] = round((controller.clock() - turn.start) * 1000, 3)
                result = self.normalize_name(result, target)
                controller.store.call_usage(self.key, getattr(controller.text, 'usage', {}))
                if repair.unsupported_language_requested:
                    action = 'available'
                elif not readable(result.speech, target):
                    raise ProviderError('REPAIRED_SPEECH_LANGUAGE_MISMATCH')
                else:
                    turn.calls.accepted(self.key, 'gemini')
                    guard['outcome'] = 'repaired'
                    result = self.checked_memory_output(result, target)
                    if result is not None:
                        self.emit_speech(
                            self.apply_pace(
                                result,
                                turn.content_pace or self.decoder.requested_pace or repair.requested_pace,
                                target,
                            )
                        )
                    return
                turn.calls.accepted(self.key, 'gemini')
            except (ProviderError, CharacterError) as exc:
                guard['repair_error'] = turn.calls.failed(self.key, 'gemini', exc)
                action = 'clarify'
        if turn.current():
            result = self.select_fixed(action, target, verify_memory=True)
            if result is not None:
                self.emit_speech(result)

    def select_fixed(self, action, target, *, verify_memory=False):
        turn = self.turn

        text, recorded_voice = fixed_reply(action, target, turn.speech)
        output = PublicOutput(text)
        if verify_memory:
            checked = self.checked_memory_output(output, target)
            if checked is not output:
                return checked
        turn.speech = recorded_voice
        turn.metrics['speech_language_guard'].update(outcome=action, recorded=isinstance(turn.speech, RecordedReply))
        return output

    def stream_reply(self, purpose, **extra):
        turn = self.turn
        controller = turn.controller

        if isinstance(getattr(controller.text, 'http', None), GeminiStreamConnection):
            self.call_timing = {'call_id': self.key, 'purpose': purpose}
            turn.metrics.setdefault('gemini_timing', []).append(self.call_timing)

            def mark(field):
                self.call_timing[field] = round((controller.clock() - turn.start) * 1000, 3)

            extra['on_timing'] = mark
        return controller.text.stream(turn.comment, turn.generation_history, **self.speaker, **extra)

    def maybe_speculate_lead(self):
        turn = self.turn
        controller = turn.controller

        if (
            self.spec_started
            or not controller.allow_speculative_lead
            or not (turn.live_host and turn.voice_turn and turn.voices and 'ja' in turn.voices)
        ):
            return
        ja_voice = turn.voices['ja']
        direction = getattr(controller.text, 'cohost_direction', None)
        if not (direction and direction.variant in 'DEF' and getattr(ja_voice, 'ray_v2', False)):
            return
        joined = ''.join(self.raw_stream)
        m = self.spec_re_meta.search(joined)
        if not m:
            return
        s_intent, s_tone, s_raw = m.group(1), m.group(2), m.group(3)
        # Unescape partial JSON string up to the latest safe character.
        try:
            s_text = json.loads('"' + s_raw.rstrip('\\') + '"')
        except ValueError:
            return
        # Look for a complete first sentence (or clean spoken_host clause).
        first_part = None
        sent_m = re.search(r'[。！？]+[」』”]*', s_text)
        if sent_m and 3 <= sent_m.end() <= 28:
            first_part = s_text[: sent_m.end()].strip()
        elif len(s_text) >= 16:
            parts = japanese_reply_parts(s_text, spoken_host=True)
            if len(parts) >= 2 and 4 <= len(parts[0]) <= 24:
                first_part = parts[0].strip()
        if not first_part:
            return
        self.spec_started = True
        from ravora.cohost import ABUSE, ACKNOWLEDGE, PERSONAL, PRIVATE_FIELDS

        if (
            s_intent not in PRIVATE_FIELDS['intent']
            or s_tone not in PRIVATE_FIELDS['tone']
            or contact_details(first_part)
            or ABUSE.search(first_part)
            or PERSONAL.search(first_part)
        ):
            return
        from ravora.ray_acting import choose as choose_acting, reply_deadline

        pred_dir = replace(direction, tone=s_tone)
        if s_intent == 'stop' or direction.reaction == 'stop':
            if not ACKNOWLEDGE.fullmatch(first_part):
                return
            pred_dir = replace(pred_dir, move='straight', reaction='stop', blocked=True)
        elif s_intent == 'care':
            pred_dir = replace(pred_dir, move='straight', reaction='serious')
        pred_acting = choose_acting(pred_dir)
        pred_close = direction.variant == 'F' and (pred_acting == 'aside' or (pred_dir.bit and pred_acting == 'proud'))
        spec_voice = copy(ja_voice)
        spec_voice.acting = pred_acting
        spec_voice.close_up = pred_close
        spec_voice.quick_onset = True
        spec_voice.pause_deadline = reply_deadline(
            time.monotonic() - (controller.clock() - turn.start), getattr(controller.text, 'cohost_speech_end', None)
        )
        from ravora.turn_audio import SpeculativeLead
        turn.spec_render = SpeculativeLead(first_part, spec_voice, controller.output,
                                           stream=bool(controller.program_pcm))
        t = threading.Thread(target=turn.spec_render.render, daemon=True)
        turn.aux.append(t)
        t.start()

    def enqueue(self, sentence):
        return reply_output.enqueue(self, sentence)

    def apply_pace(self, sentence, request, language):
        return reply_output.apply_pace(self, sentence, request, language)

    def normalize_name(self, sentence, target):
        return reply_output.normalize_name(self, sentence, target)

    def checked_memory_output(self, sentence, language):
        return reply_output.checked_memory_output(self, sentence, language)

    def emit_speech(self, sentence):
        return reply_output.emit_speech(self, sentence)
