"""Render one sentence and publish its validated audio to the program queue."""

from concurrent import futures
from concurrent.futures import Future
from copy import copy
from pathlib import Path
from queue import Empty, SimpleQueue
from tempfile import TemporaryDirectory
import threading
import time
import wave

from ravora.adapters.errors import ProviderError
from ravora.public_privacy import contact_details
from ravora.ray_character import PublicOutput
from ravora.speech import utterance_word_starts
from ravora.spoken_language import RecordedReply


class SpeculativeLead:
    """共演者向けの一文目。採用前のワーカーには番組の送出先を渡さない。"""

    def __init__(self, sentence, voice, output, *, stream):
        self.sentence, self.voice, self.output = sentence, voice, output
        self.result = Future()
        # Irodori の上限は一発話60秒。送出しなかった候補も独立して取り切る。
        self.packets = SimpleQueue() if stream and getattr(voice, 'studio_02', False) else None

    def render(self):
        options = {'on_pcm': self.packets.put} if self.packets is not None else {}
        try:
            with TemporaryDirectory(dir=self.output) as directory:
                target = Path(directory) / 'spec.wav'
                timing = self.voice.create(self.sentence, target, **options)
                audio = target.read_bytes()
            self.result.set_result((timing, audio))
        except Exception as exc:
            self.result.set_exception(exc)
        finally:
            if self.packets is not None:
                self.packets.put(None)

    def adopt(self, turn, sentence, voice, path, on_pcm):
        if (sentence != self.sentence or type(voice) is not type(self.voice)
                or any(getattr(self.voice, k, None) != getattr(voice, k, None)
                       for k in ('voice','acting','close_up','pace_factor','sample_rate'))):
            return
        sent = False
        try:
            # 本文・演技の照合を通った後だけ、検査済みの通常経路と同じ送出先に渡す。
            # 既に完成していれば通常のWAVを一度だけ流す。
            if on_pcm and self.packets is not None and not self.result.done():
                while turn.current():
                    remaining = turn.deadline - turn.controller.clock()
                    if remaining <= 0:
                        raise TimeoutError
                    try:
                        packet = self.packets.get(timeout=min(.04, remaining))
                    except Empty:
                        continue
                    if packet is None:
                        break
                    sent = True
                    on_pcm(packet)
            if not turn.current():
                return
            timing, audio = self.result.result(timeout=max(.001, turn.deadline-turn.controller.clock()))
            path.write_bytes(audio)
            return timing
        except Exception as exc:
            if sent:
                # 既に番組へ渡した後の再合成・別話者への切替は二重発話になる。
                raise ProviderError('PARTIAL_TTS_FAILED') from exc
            return None


def render_optional(output, voice, line, extension, current):
    # A late renderer writes into its own directory, never the turn.
    pending = Future()

    def render():
        try:
            with TemporaryDirectory(dir=output) as directory:
                target = Path(directory) / 'tail.wav'
                result = voice.create(line, target), target.read_bytes()
            pending.set_result(result)
        except Exception as exc:
            pending.set_exception(exc)

    threading.Thread(target=render, daemon=True).start()
    return extension.await_optional(pending, current)


def directed_voice(text, speech, index, metrics, clock, start):
    direction = getattr(text, 'cohost_direction', None)
    if (
        direction
        and direction.acting
        and getattr(speech, 'ray_v2', False)
        and (direction.blocked or not metrics.get('cohost_guard'))
    ):
        from ravora.ray_acting import choose

        used_voice = copy(speech)
        used_voice.acting = choose(direction)
        used_voice.close_up = direction.variant == 'F' and used_voice.acting == 'aside'
        if not index:
            from ravora.ray_acting import reply_deadline

            host_end = getattr(text, 'cohost_speech_end', None)
            used_voice.pause_deadline = reply_deadline(time.monotonic() - (clock() - start), host_end)
            if host_end:
                used_voice.quick_onset = True
            if direction.variant == 'F' and direction.bit and used_voice.acting == 'proud':
                used_voice.close_up = True
        return used_voice
    return speech


def synthesize(turn, sentence):
    """Render and publish a sentence. False ends the turn's audio queue."""
    controller = turn.controller
    if turn.metrics['chunks'] >= controller.s.max_chunks:
        raise ProviderError('SPEECH_CHUNK_LIMIT')
    if controller.character:
        if not isinstance(sentence, PublicOutput):
            raise ProviderError('PUBLIC_OUTPUT_TYPE_REQUIRED')
        sentence = sentence.speech
    if contact_details(sentence):
        raise ProviderError('PUBLIC_SPEECH_REJECTED')
    index = turn.metrics['chunks']
    name = f'{turn.turn_id}-{index}.wav'
    path = controller.output / name
    stop_after_notice = False
    if not turn.twitch_viewer:
        turn.publish('sentence', index=index, text=sentence)
    supplemental = bool(turn.extension and turn.extension.base_count and index >= turn.extension.base_count)
    if supplemental and turn.extension.skip_reason():
        turn.metrics['extension']['outcome'] = turn.extension.skip_reason()
        return False
    if supplemental and isinstance(turn.speech, RecordedReply):
        turn.speech = turn.voices[turn.metrics['tts_route']['language']]
    emotions = getattr(controller, 'ray_emotions', None)
    if emotions:
        topic = getattr(turn.series, 'current_topic', None)
        section = (topic.section or topic.phase) if topic else 'monologue' if turn.initiative else 'reply'
        emotions.submit(
            turn.turn_id,
            index,
            sentence,
            turn.reply[-1] if turn.reply else '',
            section,
            turn.cancel,
            news=bool(topic),
            playable=controller.reply_playable,
        )
    used_voice = turn.speech
    recap_clip = getattr(controller, 'aired_reply_clip', None) if turn.public_recap == sentence and index == 0 else None
    rendered = turn.series.clips[index] if turn.series else recap_clip
    if isinstance(rendered, futures.Future):
        # The private reading worker renders the tail while the first chunk plays.
        # Only the turn worker waits. A viewer can retire this turn immediately.
        while not rendered.done() and turn.current():
            futures.wait((rendered,), timeout=0.04)
        if not turn.current():
            return False
        rendered = rendered.result()
        if rendered and turn.series and turn.series.article_url and getattr(turn.speech, 'local', False):
            # The reading worker renders the next clip during playout. Give each
            # completed local clip a bounded wait for its successor. Silence,
            # cancellation and remote requests never renew this deadline.
            limit = turn.start + min(len(turn.series.clips), controller.s.max_chunks) * controller.s.turn_timeout
            turn.deadline = min(limit, controller.clock() + controller.s.turn_timeout)
            turn.metrics['reading_ready_chunks'] = index + 1
    cached_failure = None
    if index == 0 and turn.lead_render and sentence == turn.lead_render[0] and turn.speech is turn.lead_render[1]:
        try:
            rendered = turn.lead_render[2].result(timeout=max(0.001, turn.deadline - controller.clock()))
        except ProviderError as exc:
            # The candidate's provider failure is already in the ledger.
            if not turn.twitch_viewer and (
                str(exc) != 'LOCAL_TTS_HTTP_503' or not getattr(turn.speech, 'fallback_voice', None)
            ):
                raise
            cached_failure = exc
        if not turn.current():
            return False
    key = (
        rendered[0]
        if rendered
        else (
            None
            if cached_failure
            else turn.calls.prepared(
                'tts', 'synthesize', {'characters': len(sentence), 'chunk': index}, voice=turn.speech
            )
        )
    )
    reservation = None
    try:
        if controller.s.mode == 'cloud' and not getattr(turn.speech, 'local', False):
            reservation = controller.store.reserve(len(sentence), controller.s.monthly_tts_chars)
        if not rendered and not cached_failure and not turn.calls.dispatch(key, 'tts', voice=turn.speech):
            return False
        tts_start = controller.clock()
        options = {}
        sink = controller.program_pcm
        if (
            not turn.brief
            and controller.character
            and sink
            and getattr(turn.speech, 'streams_program_pcm', False)
            and (not getattr(turn.speech, 'host_pcm_only', False) or turn.live_host)
            and index == 0
        ):

            def on_pcm(packet):
                if not turn.current():
                    raise ProviderError('TURN_CANCELLED')
                if turn.metrics.get('first_pcm_ms') is None:
                    turn.metrics['first_pcm_ms'] = round((controller.clock() - turn.start) * 1000, 2)
                    delivery = turn.metrics.get('voice_delivery')
                    if delivery and delivery['supported']:
                        delivery.update(applied=True, voice=used_voice.voice)
                caption = getattr(used_voice, 'preview_caption', None) or sentence
                if getattr(used_voice, 'studio_02', False):
                    sink(turn.turn_id, caption, packet, sample_rate=used_voice.sample_rate,
                         acting=used_voice.acting, close_up=used_voice.close_up)
                else:
                    sink(turn.turn_id, caption, packet)

            options['on_pcm'] = on_pcm
        try:
            if cached_failure:
                raise cached_failure
            if rendered:
                _, timing, wav, pcm = rendered
                path.write_bytes(wav)
                if pcm is not None and 'on_pcm' in options:
                    options['on_pcm'](pcm)
                if recap_clip:
                    turn.metrics['replayed_aired_audio'] = True
                elif not turn.series:
                    turn.metrics['parallel_lead_used'] = True
            elif supplemental and getattr(turn.speech, 'local', False):
                result = render_optional(controller.output, turn.speech, sentence, turn.extension, turn.current)
                if result is None:
                    reason = turn.extension.skip_reason() or 'cancelled'
                    controller.store.call_state(key, 'discarded_after_cancel', code=reason)
                    turn.metrics['extension']['outcome'] = reason
                    return False
                timing, wav = result
                path.write_bytes(wav)
            else:
                if turn.live_host and not turn.reversal_tail:
                    used_voice = directed_voice(
                        controller.text, turn.speech, index, turn.metrics, controller.clock, turn.start
                    )
                timing = None
                if not index and turn.spec_render is not None:
                    timing = turn.spec_render.adopt(turn, sentence, used_voice, path, options.get('on_pcm'))
                    if not turn.current():
                        raise ProviderError('TURN_CANCELLED')
                    if timing is not None:
                        turn.metrics['speculative_lead_used'] = True
                if timing is None:
                    # Only the synthesizer drops the leading ellipsis. Keep the approved caption.
                    line = turn.reversal_tail if index == 1 and turn.reversal_tail else sentence
                    timing = used_voice.create(line, path, **options)
        except ProviderError as exc:
            backup = getattr(turn.speech, 'fallback_voice', None)
            if (
                str(exc) not in ('LOCAL_TTS_HTTP_503', 'LOCAL_TTS_CONNECTION_FAILED')
                or backup is None
                or turn.metrics.get('first_pcm_ms') is not None
                and index == 0
                or not turn.current()
                or controller.reply_playable is not None
                and not controller.reply_playable()
            ):
                raise
            if not cached_failure:
                turn.calls.failed(key, 'tts', exc, voice=turn.speech)
            used_voice = backup
            local_backup = getattr(backup, 'local', False)
            purpose = 'local_cpu_fallback' if local_backup else 'cloud_tts_fallback'
            key = turn.calls.prepared(
                'tts', 'synthesize', {'characters': len(sentence), 'chunk': index, 'purpose': purpose}, voice=backup
            )
            turn.metrics['tts_failover'] = {'reason': str(exc), 'outcome': 'attempted', 'voice': backup.voice}
            try:
                if not local_backup:
                    if controller.s.mode != 'cloud' or not controller.s.api_enabled:
                        raise ProviderError('API_DISABLED')
                    reservation = controller.store.reserve(len(sentence), controller.s.monthly_tts_chars)
                if not turn.calls.dispatch(key, 'tts', voice=backup):
                    return False
                backup_options = options if getattr(backup, 'streams_program_pcm', False) else {}
                timing = backup.create(sentence, path, **backup_options)
            except Exception:
                turn.metrics['tts_failover']['outcome'] = 'failed'
                raise
            turn.metrics['tts_failover']['outcome'] = 'synthesized'
        if not rendered:
            turn.calls.received(key, 'tts')
        duration = timing.get('duration', 0)
        if (
            not isinstance(duration, (int, float))
            or not 0 < duration <= 60
            or not path.is_file()
            or path.stat().st_size > 12 * 1024 * 1024
        ):
            raise ProviderError('INVALID_TTS_RESULT')
        delivery = turn.metrics.get('voice_delivery')
        if delivery and delivery['supported']:
            delivery.update(applied=True, voice=used_voice.voice)
        if reservation:
            controller.store.usage_complete(reservation)
        if not rendered:
            turn.calls.accepted(key, 'tts')
    except Exception as exc:
        if rendered:
            raise
        if key is None and exc is not cached_failure:
            raise
        failure = str(exc) if key is None else turn.calls.failed(key, 'tts', exc, voice=used_voice)
        if supplemental:
            turn.metrics['extension'].update(outcome='tts_failed', code=failure)
            return False
        sentence, timing, stop_after_notice = turn.calls.recover_reply(
            failure, turn.speech, used_voice, sentence, index, path, twitch_viewer=turn.twitch_viewer
        )
        if stop_after_notice and turn.extension:
            turn.extension.expired.set()
    return _publish_audio(
        turn,
        sentence,
        index,
        path,
        timing,
        tts_start,
        emotions=emotions,
        replay=bool(recap_clip),
        stop_after_notice=stop_after_notice,
    )


def _publish_audio(turn, sentence, index, path, timing, tts_start, *, emotions, replay, stop_after_notice):
    controller = turn.controller
    duration = timing['duration']
    if turn.twitch_viewer:
        turn.publish('sentence', index=index, text=sentence)
    if turn.brief:
        if (offer := getattr(turn.followup, 'offer', None)) and not controller.grounding_current(offer):
            turn.metrics['initiative_hold'] = 'WORLD_TOPIC_UNAVAILABLE'
            path.unlink(missing_ok=True)
            return False
        if not turn.current():
            path.unlink(missing_ok=True)
            return False
        # Validate each mini-talk segment WAV before publishing.
        with wave.open(str(path), 'rb') as wav:
            seconds = wav.getnframes() / wav.getframerate()
        if seconds > (25 if turn.series or turn.desk else controller.initiative_audio_limit):
            if index == 0 or turn.metrics.get('world_topic_inquiry'):
                turn.metrics['initiative_hold'] = 'INITIATIVE_AUDIO_TOO_LONG'
            path.unlink(missing_ok=True)
            return False
        duration = seconds
    turn.metrics['chunks'] += 1
    turn.metrics['characters'] += len(sentence)
    turn.reply.append(sentence)
    if not turn.current():
        return False
    controller.store.record_utterance(turn.turn_id, index, sentence, path, duration)
    if turn.metrics['first_audio_ready_ms'] is None:
        turn.metrics['first_audio_ready_ms'] = round((controller.clock() - turn.start) * 1000, 2)
    opening = {}
    if (
        turn.brief
        and (turn.series or turn.desk or getattr(controller.text.stream, 'ray_public_output', False))
        and 'initiative_lines_selected' in turn.metrics
    ):
        opening['initiative_has_tail'] = index + 1 < turn.metrics['initiative_lines_selected']
    caption = (
        timing.get('trend_caption', sentence)
        if (
            getattr(turn.series, 'stance', '') == 'signal'
            or (replay and turn.public_ground.aired_revision.startswith('x-signal-'))
        )
        else sentence
    )
    audio_event = dict(
        **opening,
        index=index,
        text=caption,
        word_starts=utterance_word_starts(timing),
        audio='/conversation/audio/' + path.name,
        duration=duration,
        visemes=timing.get('visemes', []),
        mouth_plan=timing.get('mouth_plan', []),
        lip_sync=timing.get('lip_sync', timing['source']),
        tts_ms=round((controller.clock() - tts_start) * 1000, 2),
    )
    if (
        index == 1 and turn.reversal_tail and not stop_after_notice
        and not turn.metrics.get('reply_voice_recovery')
        and timing['source'] in ('local-aivis-cuda', 'local-irodori-cuda')
    ):
        audio_event['reversal_pause'] = True
    if turn.live_host and not stop_after_notice and timing.get('acting', 'normal') != 'normal':
        style = timing['acting']
        acting = turn.metrics.setdefault('acting', [])
        if (
            index == 1
            and acting
            and acting[0]['style'] == style
            and not acting[0]['pause_ms']
            and not timing.get('pause_ms')
        ):
            # 第一声の期限で省いた間のみ。送出側が既存の無音を差し引く。
            from ravora.ray_acting import BEATS

            if style in BEATS:
                audio_event['beat_ms'] = min(380, round(1000 * BEATS[style]))
        acting.append(dict(chunk=index, style=style, pause_ms=timing.get('pause_ms', 0)))
        if 'native_whisper' in timing:
            acting[-1]['native_whisper'] = timing['native_whisper']
        if getattr(getattr(controller.text, 'cohost_direction', None), 'variant', None) == 'F':
            audio_event.update(acting=style, close_up=timing.get('close_up', False))
    # Only a boolean travels with this approved audio. Never forward a stored note.
    recall_result = turn.metrics.get('twitch_recall', {})
    if (
        recall_result.get('outcome') == 'selected'
        and turn.metrics.get('memory_context_prepared')
        and not recall_result.get('clarified')
        and not stop_after_notice
    ):
        audio_event['viewer_recalled'] = True
    if emotions and stop_after_notice:
        # Recovery replaced the sentence. Its original pose must never reach the notice.
        emotions.take(turn.turn_id, index)
    if turn.brief and getattr(turn.followup, 'offer', None):
        # Only metadata waits here. WAVs are already in the turn directory.
        # No partial research talk reaches the encoder, and the synthesizer
        # is free for a viewer throughout playout.
        turn.prepared_audio.append(audio_event)
    else:
        turn.publish('audio', **audio_event)
    if stop_after_notice:
        turn.worker_stop.set()  # Drop the original tail, including any optional continuation.
        return False
    return True
