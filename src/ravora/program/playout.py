"""Prepare one frame while the caller holds the program lock."""

import time
from dataclasses import dataclass, replace

import numpy as np

from ravora.live_media import FPS, RATE, SAMPLES, SILENCE, Clip, Stage
from ravora.live_overlay import ChatLine
from ravora.public_privacy import contact_details
from ravora.what_if_board import dynamic_header


@dataclass(frozen=True)
class MonitorClip:
    sequence: int
    start_frame: int
    end_frame: int
    viewer_turn: str | None
    wav: bytes


class ReplyPlayback:
    """Only frames accepted by the program writer can complete a viewer reply."""

    def __init__(self):
        self.claimed = set()
        self.voiced = set()
        self.written = 0
        self.incomplete = False

    def start(self, clip):
        # Streaming prefixes belong to sentence zero. An optional extension that
        # missed its deadline is never claimed and needs no acknowledgement.
        if hasattr(clip, 'chunk_index'):
            self.claimed.add(clip.chunk_index)
        self.written = clip.position

    def encoded(self, clip, signal):
        if self.written != clip.frame_start:
            self.incomplete = True
        self.written = clip.position
        index = getattr(clip, 'chunk_index', 0)
        if signal and index not in self.voiced:
            # Exclude the reverb tail, frame padding and any host/BGM audio.
            dry = np.frombuffer(clip.pcm[clip.frame_start : clip.position], dtype='<i2')
            if np.any(np.abs(dry.astype(np.int32)) >= 33):
                self.voiced.add(index)

    def finish(self, clip):
        if self.written < len(clip.pcm):
            self.incomplete = True

    def error(self):
        if self.incomplete or not self.claimed:
            return 'REPLY_AUDIO_INCOMPLETE'
        if self.claimed - self.voiced:
            return 'REPLY_AUDIO_SILENT'


def next_frame(program):
    if program.desk_show:
        inbox = program.pipeline.inbox
        if inbox.removal_revision != program.desk_show.removal_revision:
            program.desk_show.remove_deleted(inbox)
            for bridge in (
                program.bridge,
                program.pipeline.prepared.bridge if program.pipeline.prepared else None,
            ):
                turn = getattr(getattr(bridge, 'controller', None), 'desk_turn', None)
                if turn and turn.cue.origin and inbox.removed_turn(turn.cue.origin):
                    if bridge is program.bridge and program.token:
                        program.pipeline.cancel('source_deleted')
                        program._end()
                    elif bridge is not program.bridge:
                        program.pipeline.discard_prepared('source_deleted')
    if program.topic_ending:
        program.topic_ending.observe(program)
        if program.topic_ending.ended:
            return Stage(), SILENCE
    if program.first_program_frame:
        program.first_program_frame = False
        character = getattr(program.bridge.controller, 'character', None)
        if character:
            character.start_opening_window()
    # Keep a new human receipt queued until the unsolicited turn yields.
    # Cancelling an active turn also discards any reply already prefetched behind it.
    if (
        program.speech_policy
        and program.token
        and (not program.slot_draining or program.drain_host)
        and program.speech_policy.host_interrupt(program)
    ):
        program.pipeline.cancel('host_interrupt')
        program._end()
        program.next_check = 0
    if program.prefetch and not program._interruptible_initiative():
        program._prefetch_viewer()
    stage, pcm = program._turn_frame()
    if stage.speaker == 'Ray' and contact_details(stage.caption):
        if program.token:
            program.pipeline.cancel('private_speech')
            program._end()
        stage, pcm = Stage(), SILENCE
    # Measure Ray before mixing the host. Count the frame only after writer.write succeeds.
    program.frame_signal = None
    voice = 0.0
    if stage.speaker == 'Ray':
        samples = np.frombuffer(pcm, '<i2').astype(np.float32)
        indices = np.flatnonzero(np.abs(samples) >= 33)
        if indices.size:
            voice = min(1.0, float(np.sqrt(np.mean(samples * samples))) / 5000)
            program.frame_signal = (
                program.frame * SAMPLES + int(indices[0]),
                program.frame * SAMPLES + int(indices[-1]) + 1,
            )
    opening = getattr(program.pipeline, 'active_followup', None)
    topic = getattr(opening, 'current_topic', None)
    if (
        program.news_show
        and topic
        and not program.frame_signal
        and not program.last_signal
        and stage.speaker == 'Ray'
    ):
        stage = replace(stage, speaker='', caption='', mouth='closed')
    inbox = program.pipeline.inbox
    key = (program.selected, inbox.display_revision)
    if key != program.chat_key:
        rows = inbox.display_comments(program.selected)
        if (
            program.news_show
            and program.initiative_language == 'ja'
            and program.chat_key is not None
            and rows
            and rows[-1][0] not in program.chat_ids
            and not program.host_turn
        ):
            program.chat_glance_until = program.frame + FPS // 2
        program.chat_ids = tuple(row[0] for row in rows)
        program.chat = tuple(ChatLine(row[1], row[2]) for row in rows)
        program.chat_key = key
        if program.history_receipt and program.history_receipt not in program.chat_ids:
            program.previous = ''
    selected = program.chat_ids.index(program.selected) if program.selected in program.chat_ids else -1
    if stage.speaker == 'Ray' and stage.caption != program.last_spoken:
        if not program.first_spoken:
            program.first_spoken = stage.caption
        if program.last_spoken:
            program.previous = program.last_spoken
            program.previous_font = program.last_spoken_font
            program.history_until = program.frame + 6 * FPS
            program.history_receipt = program.viewer_receipt
        program.last_spoken = stage.caption
        program.last_spoken_font = stage.caption_font
    if program.frame >= program.history_until:
        program.previous = ''
    if program.host_caption and program.frame >= program.host_caption_until:
        program.host_caption = program.host_caption_queue.popleft() if program.host_caption_queue else ''
        program.host_caption_until = program.frame + 6 * FPS
    mixed = program.mic.mix(pcm, ray_speaking=stage.speaker == 'Ray', host_playback=stage.speaker == 'Host')
    previous = program.previous
    caption_font = stage.caption_font
    if not stage.speaker and program.last_spoken:
        previous = program.last_spoken
        caption_font = program.last_spoken_font
    elif not stage.speaker and not program.token and previous:
        caption_font = program.previous_font
    extra = {'language': program.conversation_language or program.pipeline.s.language[:2]}
    if program.prompt_title and not program.desk_show and not program.what_if_board:
        extra.update(language=program.initiative_language, prompt_title=program.prompt_title)
    desk_closing = (
        program.desk_show
        and program.desk_show.closing
        and (not program.token or program.desk_turn and program.desk_turn.closing)
    )
    if program.desk_show and not desk_closing:
        card = program.desk_show.snapshot(program.desk_turn)
        extra.update(
            language='ja',
            desk_card=card,
            header_subtitle='勝手にTier表' if card.kind == 'tier' else 'AIジャッジ',
        )
    if getattr(program, 'what_if_board', None) is not None:
        display_lang = (
            program.initiative_language or program.conversation_language or program.pipeline.s.language[:2]
        )
        board = program.what_if_board.snapshot(display_lang)
        extra = {
            'language': display_lang,
            'header_subtitle': dynamic_header(display_lang),
            'prompt_title': board['title'],
            'prompt_body': board['prompt'],
            'prompt_starters': board['starters'],
            'what_if_entries': board['entries'],
        }
    if topic and program.frame_signal:
        extra['current_topic'] = topic
    elif program.audible_article_topic and not program.slot_draining and stage.speaker != 'Host':
        if program.viewer_receipt and selected >= 0:
            bookmark = (
                program.pipeline.series.resume_topic(program.audible_reading)
                if program.pipeline.series
                else None
            )
            if bookmark:
                extra['resume_topic'] = bookmark
            elif not program.frame_signal:
                extra['current_topic'] = program.audible_article_topic
        elif not program.frame_signal:
            # A silent frame has no new subject, even after the last sentence.
            extra['current_topic'] = program.audible_article_topic
    new_nonarticle = program.frame_signal and opening and not topic
    if (
        program.presented_headline
        and not new_nonarticle
        and not ('current_topic' in extra or 'resume_topic' in extra)
    ):
        # Keep the same headline through a viewer reply, even before any article was read.
        extra['current_topic'] = program.audible_article_topic or program.presented_headline
    if stage.speaker == 'Host' or (program.token and not getattr(opening, 'preparation', '')):
        program.listener_card = ()
        program.card_preparation = None
    if getattr(opening, 'preparation', '') or (
        program.listener_card and time.monotonic() - program.series_signal_at < 30
    ):
        extra.update(
            language=program.initiative_language or program.pipeline.s.language[:2],
            prompt_title='',
            prompt_body='',
            prompt_starters=(),
            what_if_entries=(),
        )
        if not opening or program.card_preparation in (
            getattr(opening, 'preparation', None),
            getattr(opening, 'parent', None),
        ):
            extra['listener_card'] = program.listener_card
    if extra.get('current_topic') or extra.get('resume_topic'):
        language = extra.get('language', stage.language)
        extra['header_subtitle'] = (
            'Rayのニュースと雑談' if language.startswith('ja') else 'News and chat with Ray'
        )
    bookend = 'closing' if desk_closing else getattr(opening, 'bookend', '')
    if bookend:
        closing = bookend == 'closing'
        extra.update(
            current_topic=None,
            resume_topic=None,
            language='ja',
            bookend=bookend,
            header_subtitle='今夜の振り返り' if closing else '今夜のニュースと雑談',
            prompt_title='また次の配信で' if closing else 'こんばんは、Rayです',
            prompt_body='最後まで聞いてくれてありがとう。'
            if closing
            else '気になる話題があったら、チャットで教えてね。',
        )
    scores = program.jev_scores if program.token else None
    mood = tuple(scores.get(k, 0.2) for k in ('joy', 'surprise', 'concern')) if scores else ()
    emotion = None
    host_speaking_now = program.handsfree.speaking()
    if host_speaking_now:
        # VADの開始だけで視線を合わせる。直前の聞き顔を次の発話に使い回さない。
        cue = program.handsfree.listening_cue() or 'listening_attentive'
        from ravora.ray_emotion import Expression

        program.provisional_listening = Expression(
            'surprise'
            if cue == 'listening_surprise'
            else 'soft_smile'
            if cue == 'listening_warm'
            else 'troubled'
            if cue == 'listening_confused'
            else 'neutral',
            0.60,
            cue,
            (),
        )
    elif (
        not program.token
        and not program.host_recognition
        and not program.handsfree.processing
        and not program.handsfree.pending
    ):
        program.provisional_listening = None
    if program.token and program.emotion_turn and stage.speaker != 'Host':
        from ravora.ray_emotion import expression

        if stage.speaker == 'Ray' and program.emotion_turn.trace:
            # The spoken decision takes precedence over the listening label.
            # Carry provisional listening smoothly during initial attack if still pending.
            emotion = program.emotion_turn.advance(program.frame, FPS, scores, program.action[0])
            if (
                program.provisional_listening
                and program.emotion_turn.trace[-1]['result'] == 'pending'
                and emotion.feeling in ('neutral', 'attentive')
            ):
                emotion = program.provisional_listening
            elif program.emotion_turn.trace[-1]['result'] != 'pending':
                program.provisional_listening = None
        else:
            emotion = program.emotion_turn.value or (
                program.provisional_listening
                if program.host_turn and not scores and program.provisional_listening
                else expression(scores, stage.expression)
            )
        mood = emotion.values
    elif host_speaking_now and program.provisional_listening:
        emotion = program.provisional_listening
    elif not program.token and program.cohost and program.cohost.mood:
        # Smoothly hold lingering cross-turn mood inertia instead of snapping deadpan neutral.
        emotion = program.cohost.mood.idle_expression()
    speaking_reply = program.host_turn and stage.speaker == 'Ray' and program.clip is not None
    # Keep the same face across a silent beat. Lip sync and spatial audio require an active clip.
    between_phrases = (
        program.host_turn
        and program.token
        and program.last_signal
        and not stage.speaker
        and not host_speaking_now
        and program.bridge.fence.current(program.token)
    )
    if speaking_reply or between_phrases:
        adapter = program.bridge.controller.text
        direction = getattr(adapter, 'cohost_direction', None)
        integrated = getattr(direction, 'feeling', '') and (
            direction.blocked or not getattr(adapter, 'cohost_guarded', False)
        )
        if integrated:
            from ravora.ray_emotion import integrated_expression

            program.provisional_listening = None
            emotion = integrated_expression(direction, emotion)
            mood = emotion.values
    if speaking_reply:
        style = getattr(program.clip, 'acting', 'normal')
        # Respect the spoken cue once available. Until then keep the listening veto.
        if style not in ('normal', 'serious') and (
            getattr(emotion, 'feeling', '') in ('troubled', 'empathy', 'serious')
            or (
                program.reaction == 'concerned'
                and not (program.emotion_turn and program.emotion_turn.trace)
            )
        ):
            style = 'normal'
        program.last_host_acting = style
        if style in ('proud', 'aside') and getattr(program.clip, 'close_up', False):
            from ravora.ray_acting import stereo

            pan = -0.14 if style == 'proud' else 0.12
            mixed = stereo(mixed, pcm, pan)
            stage = replace(stage, acting=style, pan=pan)
        elif style != 'normal':
            stage = replace(stage, acting=style)
    recalled = (
        selected >= 0
        and stage.speaker == 'Ray'
        and bool(program.frame_signal or program.last_signal)
        and getattr(program.clip, 'viewer_recalled', False)
    )
    return replace(
        stage,
        chat=program.chat,
        selected=selected,
        previous=previous,
        caption_font=caption_font,
        chat_glance=bool(
            program.chat and program.frame < program.chat_glance_until and not program.host_turn
        ),
        host_turn=program.host_turn,
        host_speaking=host_speaking_now,
        recalled=recalled,
        mood=mood,
        emotion=emotion,
        voice=voice,
        host_caption=program.host_caption,
        replying=bool(program.last_spoken),
        thinking=stage.thinking or bool(program.token and not stage.speaker and not program.last_spoken),
        **extra,
    ), mixed


def turn_frame(program):
    # This clock tracks local program playout, including during RTMPS recovery.
    if program.token is None:
        program._begin()
    if program.token is None:
        return Stage(), SILENCE
    if program.prefetched_comment and program.last_signal is None:
        comment = program.prefetched_comment
        reason = (
            'queue_expired'
            if program.pipeline.inbox.clock() >= comment['expires']
            else 'host_interrupt'
            if program._host_interrupt()
            else None
        )
        if reason:
            program.pipeline.cancel(reason)
            program._end()
            return Stage(), SILENCE
    if not program.bridge.fence.current(program.token):
        program._end()
        return Stage(), SILENCE
    program._events()
    if program.token is None:
        return Stage(), SILENCE
    if program.reading_beat and time.monotonic() - program.reading_progress >= 60:
        if program.pipeline.inbox.human_waiting() or program._host_interrupt():
            program.pipeline.cancel('human_input_priority')
            program._end()
            program.next_check = 0
            return Stage(), SILENCE
        program.failed += 1
        program.last_error = 'READING_PROGRESS_TIMEOUT'
        program._fail_reading(program.last_error, 'program_progress')
        return Stage(), SILENCE
    if program.clip and program.clip.done:
        if program.host_turn and getattr(program.clip, 'chunk_index', None) == 0 and program.last_signal:
            program.host_lead_end = program.frame * SAMPLES
        if program.reply_playback:
            program.reply_playback.finish(program.clip)
        if program.emotion_turn:
            program.emotion_turn.finish_clip()
        extension = getattr(program.bridge.controller, 'extension_turn', None)
        if extension is not None and extension.current_chunk is not None:
            if program.reply_playback and program.reply_playback.error():
                # No optional review should wait for the onset of a silent base sentence.
                extension.expired.set()
            else:
                extension.completed.add(extension.current_chunk)
            extension.current_chunk = None
        program.clip = program.monitor = None
    extension = getattr(program.bridge.controller, 'extension_turn', None)
    if extension is not None:
        extension.update_clock(
            program.frame * SAMPLES, program.last_signal[0] if program.last_signal else None, RATE
        )
    if program.reply_failed and program.clip is None:
        program._end()
        return Stage(), SILENCE
    waiting_for_ack = program.generated and not (program.clip or program.audio or program.prefix)
    if program.initiative_waiting or (
        program._interruptible_initiative()
        and (
            not waiting_for_ack
            or program.speech_policy
            and program.speech_policy.fading_turn == program.token['turn_id']
        )
    ):
        inbox = program.pipeline.inbox
        revision = (inbox.display_revision, program.host_recognition)
        changed = program.initiative_revision != revision
        program.initiative_revision = revision
        human = not program._quiet_for_followup(during_playback=not program.initiative_waiting) or (
            changed and inbox.human_waiting()
        )
        if program.speech_policy:
            if human and program.clip and program.last_signal is not None and not program.generated:
                program.pipeline.stop_initiative_tail()
            human = program.speech_policy.yield_initiative(program, human)
        if human or (
            (program.last_signal is None or program.news_show)
            and not program.pipeline.program_greeting(program.pipeline.active_followup)
            and not program.pipeline.audience_allows_initiative()
        ):
            keep = bool(human and program.speech_policy and program.speech_policy.prepared_viewer(program))
            news = program.reading_beat and program.initiative_language == 'ja'
            progress = (
                dict(completed_chunks=program.reading_chunks) if news and program.reading_chunks else {}
            )
            program.pipeline.cancel(
                'human_input_priority' if human else 'audience_unavailable', keep_prepared=keep, **progress
            )
            program._end(keep_prepared=keep)
            program.next_check = 0
            return Stage(thinking=bool(human and news)), SILENCE
    if (
        program.initiative_waiting
        and program.speech_policy
        and program.audio
        and 'initiative_has_tail' not in program.audio[0]
        and (not program.generated or program.bridge.worker.is_alive())
    ):
        return Stage(), SILENCE
    # Initial playout checks playable() below. Recheck deleted group/individual
    # sources before claiming each subsequent sentence that already has a WAV.
    if (
        program.viewer_receipt
        and program.last_signal is not None
        and program.clip is None
        and program.audio
        and program.pipeline.inbox.removed_turn(program.token['turn_id'])
    ):
        program.pipeline.cancel('unavailable_before_playout')
        program._end()
        return Stage(), SILENCE
    while program.audio and (
        program.audio[0].get('token') != program.token
        or program.audio[0].get('playout_generation') != program.playout_generation
    ):
        program.audio.popleft()
    if program.clip is None and program.audio:
        if program.handsfree.speaking():
            return Stage(expression=program.reaction, motion='none'), SILENCE
        # Wait on the program clock, not on the synthesizer. Recheck the fence, mic and
        # queue every frame. Already elapsed waiting consumes the same 350 ms budget.
        pad = 0
        if (
            program.host_turn
            and program.audio[0].get('reversal_pause')
            and program.audio[0]['index'] == 1
            and program.host_lead_end is not None
        ):
            pad = max(0, program.host_lead_end + RATE * 350 // 1000 - program.frame * SAMPLES)
            if pad >= SAMPLES:
                program.latency['reversal_wait_frames'] = program.latency.get('reversal_wait_frames', 0) + 1
                return Stage(expression=program.stage.expression, motion='none'), SILENCE
            program.latency['reversal_pad_samples'] = pad
        if (
            program.host_turn
            and program.last_signal
            and program.audio[0].get('beat_ms')
            and not program.audio[0].get('reversal_pause')
        ):
            # Count time already spent in the reverb tail and waiting for the second clip.
            pause = program.frame * SAMPLES - program.last_signal[0]
            if pause < program.audio[0]['beat_ms'] * RATE / 1000:
                program.latency['beat_frames'] = program.latency.get('beat_frames', 0) + 1
                return Stage(expression=program.reaction, motion='none'), SILENCE
        event = program.audio.popleft()
        index, text = event['index'], event['text']
        extension = getattr(program.bridge.controller, 'extension_turn', None)
        name = f'{program.token["turn_id"]}-{index}.wav'
        data = (program.audio_directory / name).read_bytes()
        prefix = program.prefix if index == 0 else None
        clip = Clip(
            'Ray',
            text,
            data,
            mouth_plan=event.get('mouth_plan', ()),
            word_starts=event.get('word_starts', ()),
            layout=prefix.layout if prefix and prefix.text == text else None,
        )
        if prefix and not prefix.matches(text, clip.pcm):
            program.failed += 1
            program.last_error = 'PROGRAM_PCM_MISMATCH'
            program.pipeline.cancel(program.last_error)
            program._end()
            return Stage(), SILENCE
        if extension and extension.base_count and index >= extension.base_count:
            # A WAV may be ready but still start with a long silent pad. Keep
            # a 30 ms pickup and test the first audible sample on the program clock.
            samples = np.frombuffer(clip.pcm, dtype='<i2').astype(np.int32)
            voiced = np.flatnonzero(np.abs(samples) >= 33)
            if not voiced.size:
                extension.skipped[index] = 'silent'
                if index == extension.base_count:
                    extension.first_b_allowed = False
                return Stage(), SILENCE
            if index == extension.base_count:
                clip.position = 2 * max(0, int(voiced[0]) - RATE * 30 // 1000)
            if not extension.admit(
                index,
                program.frame * SAMPLES,
                int(voiced[0]) - clip.position // 2,
                program.last_signal[0] if program.last_signal else None,
                RATE,
            ):
                return Stage(), SILENCE
        # A receipt can arrive while opening the WAV. Re-arbitrate before claiming it.
        if (
            program.reading_beat
            and program.initiative_language == 'ja'
            and program._interruptible_initiative()
            and program.initiative_revision[0] != program.pipeline.inbox.display_revision
        ):
            program.audio.appendleft(event)
            return Stage(), SILENCE
        if program.bridge.claim(program.token, index):
            if pad:
                # 350 ms is 10.5 frames at 30 fps. Carry the fraction in the dry
                # PCM so playout, reverb, operator monitor and lip sync agree.
                offset = pad / RATE
                clip.pcm = bytes(2 * pad) + clip.pcm
                clip.starts = [t + offset for t in clip.starts]
                clip.plan = [dict(p, start=p['start'] + offset, end=p['end'] + offset) for p in clip.plan]
                clip.plan_times = [p['start'] for p in clip.plan]
            clip.playout_generation = event['playout_generation']
            clip.chunk_index = index
            clip.viewer_recalled = event.get('viewer_recalled', False)
            clip.acting = event.get('acting', 'normal') if program.host_turn else 'normal'
            clip.close_up = clip.acting in ('proud', 'aside') and event.get('close_up', False)
            if program.emotion_turn:
                topic = getattr(program.pipeline.active_followup, 'current_topic', None)
                section = (topic.section or topic.phase) if topic else ''
                program.emotion_turn.begin(
                    program.bridge.controller.ray_emotions,
                    program.token['turn_id'],
                    index,
                    program.frame,
                    section,
                )
            if extension:
                extension.current_chunk = index
            program.clip = clip
            if prefix:
                program.clip.position = prefix.consumed
                program.prefix = None
            program._prepare_ray_audio(name, final=True)
            if index < len(program.actions):
                program.action = program.actions[index]
    elif program.clip is None and program.prefix and not program.handsfree.speaking():
        program.clip = program.prefix.take()
        if program.clip:
            program.clip.playout_generation = program.playout_generation
            name = f'{program.token["turn_id"]}-0-p{program.prefix.consumed // len(SILENCE)}.wav'
            program._prepare_ray_audio(name, final=False)
            if program.actions:
                program.action = program.actions[0]
        elif program.prefix.consumed:
            program.latency['prefix_wait_frames'] += 1
    face, motion = program.action
    expression = face if face != 'neutral' else program.reaction
    if program.clip and not program.clip.done:
        if (
            program.clip.playout_generation != program.playout_generation
            or not program.bridge.fence.current(program.token)
        ):
            program.clip = program.monitor = None
            return Stage(), SILENCE
        if (
            program.viewer_receipt
            and program.last_signal is None
            and not program.pipeline.inbox.playable(program.viewer_receipt)
        ):
            program.pipeline.cancel('unavailable_before_playout')
            program._end()
            return Stage(), SILENCE
        if program.initiative_waiting and not program.pipeline.followup_available():
            program.pipeline.cancel()
            program._end()
            return Stage(), SILENCE
        program.initiative_waiting = False
        program.clip.jev_scores = program.jev_scores
        program.clip.viewer = bool(program.viewer_receipt)
        program.clip.phrase = program.completed + 1
        caption, pcm = program.clip.take()
        return Stage(
            program.clip.speaker,
            caption,
            expression,
            motion,
            highlight=program.clip.highlight,
            mouth=program.clip.mouth,
            caption_font=program.clip.caption_font,
        ), pcm
    if program.reply_playback and program.clip:
        # A streaming prefix may already have filled the entire claimed WAV.
        # Close the clip through the same completion path on the next frame.
        return Stage(), SILENCE
    if program.generated and not program.bridge.worker.is_alive():
        opening = program.pipeline.active_followup
        if program.reply_playback and (error := program.reply_playback.error()):
            program.failed += 1
            program.last_error = error
            program.pipeline.cancel(error)
            program._end()
            return Stage(), SILENCE
        played = program.pipeline.played(program.token, program_latency=program.latency)
        if played:
            desk = program.desk_show or program.pipeline.upcoming_desk
            # キュー件数や同接は参加実績にしない。削除・無音・中断を除き、個別返信の送出後だけ。
            if (
                desk
                and program.last_signal
                and program.viewer_receipt
                and program.individual_reply
                and not program.pipeline.inbox.removed_turn(program.token['turn_id'])
            ):
                desk.last_reply = desk.now
            if program.last_signal:
                program.unit_complete = (
                    bool(program.desk_turn and program.desk_turn.announced)
                    or program.finished_article_turn == program.token['turn_id']
                    or bool(
                        getattr(opening, 'offer', None)
                        and not getattr(opening, 'article_url', '')
                        and not getattr(opening, 'upcoming', ())
                        and not getattr(opening, 'sections', ())
                    )
                )
                world = program.pipeline.world_topics
                if not program.desk_show and hasattr(world, 'acknowledge_topic'):
                    last_unit = program.unit_complete
                    program.unit_complete = world.acknowledge_topic(
                        opening, last_unit, samples=program.unit_samples
                    )
                    citation = getattr(opening, 'article_citation', None) or {}
                    if (
                        last_unit
                        and program.observations
                        and citation.get('brief_end')
                        and citation.get('topic_key') in world.finished_briefs
                    ):
                        program.observations.brief_played(program.token['turn_id'])
            thread = getattr(program, 'on_air_thread', None)
            adapter = getattr(program.bridge.controller, 'text', None) if program.host_turn else None
            direction = getattr(adapter, 'cohost_direction', None)
            if direction and program.last_signal and program.cohost:
                if program.cohost.analyzer:
                    program.handsfree.played_ray(program.token['turn_id'])
                    if (
                        program.host_review
                        and program.host_review[0] is program.cohost.analyzer.review
                        and not getattr(adapter, 'cohost_guarded', False)
                        and not direction.blocked
                        and direction.move not in ('straight', 'perform')
                        and direction.reaction not in ('stop', 'resume', 'repair', 'serious')
                    ):
                        review, job, caption, audio = program.host_review
                        review.played(job, caption, audio)
                program.cohost.played(
                    direction,
                    guarded=getattr(adapter, 'cohost_guarded', False),
                    spoken=program.last_spoken,
                    first_line=program.first_spoken,
                    acting=program.last_host_acting,
                    jev_scores=program.jev_scores,
                )
            if (
                thread
                and program.last_signal
                and not (direction and (direction.quarantine or adapter.cohost_guarded))
            ):
                if getattr(opening, 'article_url', '') and program.reading_chunks == len(opening.lines):
                    thread.article(opening, time.monotonic())
                    check = (opening.article_citation or {}).get('check', '')
                    if program.news_show and check.startswith('ja-news/question/'):
                        pause = desk.question_played() if desk else 15
                        thread.news_pause.until = program.frame / FPS + pause
                elif program.viewer_receipt or program.host_turn:
                    thread.replied(
                        program.last_spoken, time.monotonic(), program.pipeline.inbox.removal_revision
                    )
                    if program.viewer_receipt and program.news_reply:
                        thread.news_pause.after_reply(
                            *program.news_reply,
                            program.last_spoken.rstrip().endswith(('?', '？')),
                            program.frame / FPS,
                        )
            program.completed += 1
            if program.topic_ending and opening:
                turn = program.token['turn_id']
                program.topic_ending.consider(program, opening, turn, program.finished_article_turn == turn)
            if (
                getattr(program, 'what_if_board', None) is not None
                and program.selected
                and program.selected in program.chat_ids
            ):
                idx = program.chat_ids.index(program.selected)
                line = program.chat[idx]
                program.what_if_board.record_viewer_idea(line.name, line.text)
        else:
            program.failed += 1
            program.last_error = 'PLAYOUT_ACK_REJECTED'
            if program.reading_beat:
                program._fail_reading(program.last_error, 'playout_ack')
                return Stage(), SILENCE
            program.pipeline.cancel()
        program._end(played=played)
        if played and getattr(opening, 'article_url', ''):
            program.next_check = 0
        return Stage(), SILENCE
    return Stage(expression=expression, motion=motion), SILENCE
