"""Commit audio and reply progress only after an encoder acknowledgement."""

import time
from dataclasses import replace

from ravora.live_media import FPS, RATE, SAMPLES
from ravora.ray_character import CharacterOpening


def encoded(program, stage):
    if (
        getattr(program, 'reply_playback', None)
        and program.clip
        and stage.speaker == 'Ray'
        and program.bridge.fence.current(program.token)
    ):
        program.reply_playback.encoded(program.clip, program.frame_signal)
    turn = getattr(program, 'desk_turn', None)
    if (
        turn
        and (turn.closing or turn.decision)
        and not turn.announced
        and stage.speaker == 'Ray'
        and program.clip
        and getattr(program.clip, 'chunk_index', None) == turn.stamp_index
        and program.bridge.fence.current(program.token)
    ):
        if program.frame_signal and program.clip.frame_start < len(program.clip.pcm):
            turn.voiced = True
        if turn.voiced and program.clip.done and program.clip.position >= len(program.clip.pcm):
            text = ''.join(program.clip.pages)
            if turn.closing:
                # 長い挨拶は字幕の折り返しだけを除いて照合する。
                turn.announced = text.replace('\n', '') == turn.cue.lead
            elif text == turn.cue.announcement(turn.decision.value):
                program.desk_show.announce(turn, program.token['turn_id'])
    if stage.speaker == 'Host':
        program.round_on_air = None
        program.on_air_opening = None
        program.series_signal_at = 0
    if (
        (getattr(program, 'program_unit', None) or getattr(program, 'reading_beat', None))
        and program.clip
        and stage.speaker == 'Ray'
    ):
        # Only original clip PCM submitted to the program, excluding reverb tails and frame padding.
        samples = max(0, min(program.clip.position, len(program.clip.pcm)) - program.clip.frame_start) // 2
        program.unit_samples += samples
        if getattr(program, 'reading_beat', None) and samples:
            program.reading_progress = time.monotonic()
            if (
                program.clip.position >= len(program.clip.pcm)
                and getattr(program.clip, 'chunk_index', None) is not None
            ):
                program.reading_chunks = max(program.reading_chunks, program.clip.chunk_index + 1)
    if (
        getattr(program.pipeline.active_followup, 'bookend', '')
        and stage.speaker == 'Ray'
        and program.clip
        and program.clip.done
        and program.clip.position >= len(program.clip.pcm)
        and program.clip.chunk_index == program.bookend_chunks
        and (program.frame_signal or program.last_signal)
    ):
        program.bookend_chunks += 1
    if program.prefix and program.clip and stage.speaker == 'Ray':
        program.latency['prefix_frames'] += 1
    # Record only a whole line that actually completed on the program audio timeline.
    # This ledger contains public autonomous speech only and survives viewer interruptions.
    beat = getattr(program.pipeline, 'active_followup', None)
    if (
        program.frame_signal
        and getattr(beat, 'article_url', '')
        and program.pipeline.series.active is beat
        and program.pipeline.series.reading is not None
    ):
        if thread := getattr(program, 'on_air_thread', None):
            thread.start(beat.article_url)
        program.audible_reading = program.pipeline.series.reading
        program.audible_article_topic = beat.current_topic
        if program.news_show:
            program.presented_headline = beat.current_topic
    elif stage.speaker == 'Host' or (
        program.frame_signal and (not program.viewer_receipt or not stage.resume_topic)
    ):
        program.audible_reading = program.audible_article_topic = None
        if program.frame_signal and beat and not program.viewer_receipt:
            program.presented_headline = None
    if (
        getattr(beat, 'article_url', '')
        and stage.speaker == 'Ray'
        and program.clip
        and program.clip.done
        and program.clip.position >= len(program.clip.pcm)
        and (program.last_signal or program.frame_signal)
        and getattr(program.clip, 'chunk_index', None) == len(beat.lines) - 1
        and ''.join(''.join(program.clip.pages).split()) == ''.join(beat.lines[-1].split())
    ):
        if (
            program.pipeline.series.article_written(beat, seconds=program.unit_samples / RATE)
            and program.token
        ):
            program.finished_article_turn = program.token['turn_id']
            if not program.news_show:
                program.audible_article_topic = replace(
                    beat.current_topic, phase='finished', sentence=0, focus=''
                )
            program.audible_reading = None
    if (
        getattr(beat, 'stance', '')
        and stage.speaker == 'Ray'
        and program.clip
        and program.clip.done
        and program.clip.position >= len(program.clip.pcm)
        and (program.last_signal or program.frame_signal)
    ):
        compact = ''.join(''.join(program.clip.pages).split())
        previous = program.aired_round[-1] if program.aired_round else None
        if compact == ''.join((getattr(beat, 'local_caption', '') or beat.lines[0]).split()):
            program.round_on_air = beat.offer
            if not previous or previous[0] != beat.offer.revision:
                program.aired_round.append((beat.offer.revision, beat.offer.fact.title, beat.lines[0], 1))
                if beat.clips:
                    program.aired_round_audio.append(
                        (beat.offer.revision, beat.lines[0], program.initiative_language, beat.clips[0])
                    )
        elif (
            previous
            and previous[0] == beat.offer.revision
            and previous[3] == 1
            and compact == ''.join(beat.lines[1].split())
        ):
            program.aired_round[-1] = (*previous[:3], 2)
    if program.frame_signal and program.token:
        first, end = program.frame_signal
        if getattr(program, 'cohost', None) and program.cohost.analyzer:
            # 最終有音サンプルの位置。合成完了時刻や後置無音の長さには依存しない。
            tail = ((program.frame + 1) * SAMPLES - end) / RATE
            program.handsfree.encoded_ray(program.token['turn_id'], time.monotonic() - tail)
        stamp = time.time()
        opening = program.pipeline.active_followup
        if not getattr(opening, 'stance', ''):
            program.round_on_air = None
        elif program.card_preparation == opening.preparation:
            program.round_on_air = opening.offer
        if getattr(opening, 'stance', '') == 'signal':
            program.series_caption = None
            program.series_signal_at = 0
            program.listener_card = ()
            program.on_air_opening = (time.monotonic(), '', opening.offer, None)
        elif isinstance(opening, CharacterOpening) and not opening.greeting and stage.caption:
            # The highlight may still be sounding. Never use the rest of a generated page as history.
            end_of_words = max(0, stage.highlight[0])
            words = stage.caption[:end_of_words][:180]
            if getattr(opening, 'preparation', ''):
                # Carry a heard prefix across subtitle pages, including an arrival just as
                # the next line starts. Never hand a viewer the unseen end of this page.
                previous = program.series_caption
                carry = ''
                if previous and previous[0] == opening.preparation:
                    carry = previous[2] if previous[1] == stage.caption else previous[3]
                elif previous and previous[0] == opening.parent:
                    carry = previous[3]
                program.series_signal_at = time.monotonic()
                spoken = ' '.join(part for part in (carry, words) if part)[-400:]
                if getattr(opening, 'listener_card', ()) and (
                    program.card_preparation != opening.preparation
                    or program.listener_card != opening.listener_card
                ):
                    # Reveal each exact excerpt only after it has sounded.
                    subject, focus = opening.listener_card
                    compact = ''.join(spoken.split()).casefold()
                    if ''.join(subject.split()).casefold() in compact:
                        detail = focus if ''.join(focus.split()).casefold() in compact else ''
                        program.listener_card = subject, detail
                        program.card_preparation = opening.preparation
                    elif program.card_preparation not in (opening.parent, opening.preparation):
                        program.listener_card = ()
                program.series_caption = opening.preparation, stage.caption, carry, spoken
                words = spoken
            else:
                program.series_signal_at = 0
            # A new page can be visible before one word has sounded. Retain the
            # previous audible cue, with its original age and evidence, until then.
            if not program.series_signal_at or len(words.strip()) >= 7 or program.on_air_opening is None:
                program.on_air_opening = (time.monotonic(), words, getattr(opening, 'offer', None), None)
        elif (anchor := getattr(program.bridge.controller, 'public_grounding', None)) and anchor.offer:
            program.series_signal_at = 0
            # The independent card can support this speaker's next turn. Their words stay owner-scoped.
            program.on_air_opening = (time.monotonic(), '', anchor.offer, program.bridge.viewer)
        else:
            program.series_signal_at = 0
            program.on_air_opening = None
        if program.last_signal is None:
            extension = getattr(program.bridge.controller, 'extension_turn', None)
            if extension is not None:
                extension.first_signal()
            now = time.monotonic()
            program.latency['turn_to_program_signal_ms'] = round(1000 * (now - program.turn_started), 2)
            if program.stt_final is not None:
                program.latency['stt_final_to_program_signal_ms'] = round(
                    1000 * (now - program.stt_final), 2
                )
                if program.host_speech_end is not None:
                    program.latency['host_end_to_program_signal_ms'] = round(
                        1000 * (now - program.host_speech_end), 2
                    )
            if program.observations:
                program.observations.first_signal(
                    program.token['turn_id'], program.last_audible_turn, first, stamp
                )
            program.last_audible_turn = program.token['turn_id']
        program.last_signal = end, stamp
    program.frame_signal = None
    program.stage = stage
    program.frame += 1
    if program.observations:
        reader = program.pipeline.reader
        program.observations.chat_sample(reader is not None and reader.status == 'reading', time.time())
    while program.monitor_history and program.monitor_history[0].end_frame + 4 * FPS <= program.frame:
        program.monitor_history.popleft()
