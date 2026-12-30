"""Schedule public host and viewer turns on the headless program timeline."""
from collections import Counter, deque
from dataclasses import asdict, replace
import re
import threading
import time
import unicodedata


from ravora.comments import Comment, VIEWER_CHAT_SOURCES, clean
from ravora.developer_http import RequestError
from ravora.edge_grpc import pcm_wave
from ravora.live_media import Clip, FPS, RATE, SILENCE, SpeechPrefix, Stage
from ravora.live_mic import LiveMicrophone
from ravora.live_reverb import DEFAULT_RAY_REVERB_MIX, RayReverb
from ravora.live_stt import CloudHostSTT
from ravora.live_handsfree import LiveHandsfree
from ravora.live_overlay import caption_layout
from ravora.local_stt import LocalSTT
from ravora.providers import ProviderError
from ravora.public_privacy import contact_details
from ravora.ray_character import EXPRESSIONS, MOTIONS
from ravora.stt import AudioPacket
from ravora.twitch_voice import profile_live_turn, refresh_english_voice

from ravora.program import delivery, playout
from ravora.program.playout import (
    MonitorClip as MonitorClip,
    ReplyPlayback as ReplyPlayback,
)


_CHAT_DECORATIONS = re.compile(r'https?://\S+|www\.\S+|(?<!\w)@[\w.-]+|:[\w+-]+:', re.IGNORECASE)
_QUOTATION = re.compile(r'「[^」]*」|『[^』]*』|“[^”]*”|"[^"]*"')
_JAPANESE = re.compile(r'[ぁ-ゖァ-ヺ々〆〇\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U0002fa1f]')
_LATIN_WORD = re.compile(r"[A-Za-z]+(?:['’][A-Za-z]+)*")
_LATIN_PHRASE = re.compile(r'[A-Za-z]\s+[A-Za-z]')


def youtube_reply_language(comment, fallback):
    """Choose between the two live voices using the commenter's own words."""
    text = _CHAT_DECORATIONS.sub(' ', unicodedata.normalize('NFKC', comment))
    surrounding = _QUOTATION.sub(' ', text)
    if surrounding != text and (_JAPANESE.search(surrounding) or len(_LATIN_WORD.findall(surrounding)) >= 2):
        text = surrounding
    japanese = len(_JAPANESE.findall(text))
    words = _LATIN_WORD.findall(text)
    if not japanese:
        from ravora.twitch_banter import romanized_praise
        if romanized_praise(text):
            return fallback
        return 'en' if words else fallback
    # Count Latin words rather than letters so a product name does not outweigh Japanese prose.
    if len(words) >= japanese and _LATIN_PHRASE.search(text):
        return 'en'
    return 'ja'


class LiveProgram:
    def __init__(self, pipeline, audio_directory, *, host_language=None, reply_profiles=None,
                 onset_dbfs=None, silence_ms=800, host_trim_db=0.0, host_mic_cleanup=True,
                 ray_reverb_mix=DEFAULT_RAY_REVERB_MIX, bgm=None, prefetch=False, initiative_language=None,
                 interrupt_initiatives=False, what_if_board=None, reply_extension=False, prompt_title='', desk_show=None,
                 upcoming_desk=None):
        self.pipeline = pipeline
        self.desk_show = desk_show
        self.desk_turn = None
        pipeline.upcoming_desk = upcoming_desk
        if desk_show is not None:
            pipeline.desk_show = desk_show
        self.pipeline.program_readings = True
        self.reading_beat = None
        self.bridge = pipeline.bridge
        self.audio_directory = audio_directory
        self.reverb = RayReverb(ray_reverb_mix)
        self.bgm = bgm
        language = host_language or pipeline.s.stt_language
        gpu_audio = bool(reply_profiles and 'ja' in reply_profiles and
                         getattr(reply_profiles['ja'][2], 'gpu_required', None) == 'ja')
        self.stt = LocalSTT(pipeline.s, gpu=gpu_audio)
        self.cloud_stt = (CloudHostSTT(pipeline.s, pipeline.inbox.store, pipeline.inbox.session)
                          if not gpu_audio and pipeline.s.mode == 'cloud' and pipeline.s.api_enabled and pipeline.s.stt_api_enabled else None)
        self.reply_profiles = reply_profiles or {}
        self.initiative_language = initiative_language or 'en'
        self.prompt_title = prompt_title
        self.on_air_thread = None
        self.news_reply = None
        if interrupt_initiatives and self.initiative_language == 'ja' and pipeline.s.comment_source == 'twitch':
            from ravora.on_air_thread import OnAirThread
            self.on_air_thread = pipeline.inbox.on_air_thread = OnAirThread()
        self.what_if_board = what_if_board
        if what_if_board is not None:
            pipeline.opening_prompt = lambda: what_if_board.snapshot(self.initiative_language)
        self.slot_draining = False
        self.topic_ending = None
        self.news_greeting = None
        self.bookend_chunks = 0
        self.finished_article_turn = None
        self.drain_host = False
        self.interrupt_initiatives = interrupt_initiatives
        self.speech_policy = None
        self.policy_generation = 0
        if interrupt_initiatives:
            from ravora.speech_priority import SpeechPriority
            self.speech_policy = SpeechPriority(board=what_if_board is not None or bool(desk_show or upcoming_desk))
            tail = self.reverb.tail_samples / RATE if self.reverb.mix else 0
            self.bridge.controller.initiative_audio_limit = self.speech_policy.max_seconds - tail
            self.bridge.controller.initiative_max_sentences = self.speech_policy.max_initiative_sentences
        self.host_stt_counts = Counter()
        self.ingress = threading.Lock()
        self.stopped = threading.Event()
        self.transport = None
        self.pending_host = None
        self.handsfree = LiveHandsfree(self.submit_audio, pipeline.s.stt_max_seconds,
                                       pipeline.s.handsfree_onset_dbfs if onset_dbfs is None else onset_dbfs,
                                       silence_ms, language=language)
        if gpu_audio:
            self.handsfree.preview = self._preview_host
        self.mic = LiveMicrophone(handsfree=self.handsfree, host_trim_db=host_trim_db,
                                  host_mic_cleanup=host_mic_cleanup)
        self.host_caption = ''
        self.host_turn = False
        self.host_caption_queue = deque()
        self.host_caption_until = 0
        self.finished_audio_turn = None
        self.lock = threading.RLock()
        self.bridge.controller.program_pcm = self._receive_pcm
        if reply_extension:
            self.bridge.controller.extension_revision = lambda: self.pipeline.inbox.display_revision
        self.prefix = None
        self.monitor_origin = 0
        self.cohost = self.host_analysis = self.host_features = self.host_review = None
        self.host_recognition = None
        self.stt_final = self.host_speech_end = None
        self.latency = {}
        self.last_latency = None
        self.observations = None
        self.prefetch = prefetch
        self.prefetch_revision = None
        self.prefetched_comment = None
        self.viewer_receipt = None
        self.individual_reply = False
        self.reply_playback = None
        self.frame_signal = self.last_signal = self.last_audible_turn = None
        self.on_air_opening = None
        self.series_caption = None
        self.aired_round = deque(maxlen=10)
        self.aired_round_audio = deque(maxlen=10)
        self.round_on_air = None
        self.listener_card = ()
        self.card_preparation = None
        self.audible_reading = None
        self.audible_article_topic = None
        self.presented_headline = None
        self.news_show = False
        self.series_signal_at = 0
        self.stage = Stage()
        self.chat_status = {'status': {'youtube': 'waiting_for_live', 'twitch': 'connecting',
                                       'developer': 'host_only'}.get(pipeline.s.comment_source, 'fixture')}
        self.chat_key = None
        self.chat_glance_until = 0
        self.playout_generation = 0
        self.chat = ()
        self.chat_ids = ()
        self.selected = self.history_receipt = None
        self.previous = self.last_spoken = self.first_spoken = ''
        self.previous_font = self.last_spoken_font = Stage().caption_font
        self.history_until = 0
        self.monitor = None
        self.monitor_reset = 0
        self.monitor_sequence = 0
        self.monitor_history = deque(maxlen=24)
        self.monitor_removal_revision = pipeline.inbox.removal_revision
        self.frame = 0
        self.first_program_frame = True
        self.completed = 0
        self.failed = 0
        self.last_error = None
        self.twitch_intake = None
        self.next_check = 0
        self._last_inbox_revision = -1
        self.initiative_waiting = False
        self.initiative_revision = 0
        self.token = self.clip = None
        self.audio = deque()
        self.actions = []
        self.cursor = 0
        self.reply_failed = False
        self.generated = False
        self.reaction = 'neutral'
        self.jev_scores = None
        self.emotion_turn = None
        self.action = ('neutral', 'none')
        self.provisional_listening = None
        self.last_host_acting = 'normal'

    def observe(self, platform, stream_id=None, binding_source=None):
        from ravora.studio_observations import StudioObservations
        self.observations = StudioObservations(self.pipeline.inbox, platform, self.prefetch,
                                               self.pipeline.s.comment_source, stream_id, binding_source,
                                               sample_rate=RATE, fps=FPS)
        if self.speech_policy:
            self.observations.speech_policy(self.frame,self.speech_policy.version)
        return self.observations

    _profile = profile_live_turn

    def _prefetch_viewer(self, *, sentence_end=False):
        if self.slot_draining or (self.desk_turn and not self.desk_turn.announced):
            return
        pipeline = self.pipeline
        pending = pipeline.prepared
        if pending:
            if not pending.discarded:
                if pipeline.inbox.clock() >= pending.comment['expires']:
                    pipeline.discard_prepared('queue_expired')
                elif self._host_interrupt():
                    pipeline.discard_prepared('host_interrupt')
                elif not pending.bridge.worker.is_alive() and not any(e['kind']=='complete' for e in pending.bridge.poll(0)['events']):
                    pipeline.discard_prepared('preparation_failed')
            pipeline.reap_prepared()
        elif (self.token and self.last_signal and not self.stopped.is_set() and not self._host_interrupt()
              and ((self.generated and not self.bridge.worker.is_alive())
                   or (sentence_end and self._interruptible_initiative() and self.bridge.cancel_event.is_set()))):
            # No SQLite polling at the encoder cadence. Recheck when the viewer queue changes.
            revision = pipeline.inbox.display_revision
            if self.prefetch_revision != revision:
                self.prefetch_revision = revision
                remaining = sum(event['duration'] for event in self.audio) if not sentence_end else 0
                if self.prefix and self.audio and self.audio[0]['index']==0:
                    remaining -= self.prefix.consumed / (2*RATE)
                if self.clip:
                    remaining += (len(self.clip.playout_pcm)-self.clip.position) / (2*RATE)
                pipeline.prepare_viewer(lambda bridge, comment: self._profile(bridge, comment, self.conversation_language),
                                        max(0,remaining))

    @property
    def host_stt_provider(self):
        if self.cloud_stt and self.handsfree.language != 'auto':
            return self.cloud_stt.provider
        return self.stt.provider

    @property
    def conversation_language(self):
        if not self.reply_profiles:
            return None
        language = self.handsfree.language
        return self.pipeline.s.language[:2] if language == 'auto' else language

    def select_language(self, language):
        if language not in ('ja', 'en'):
            raise RequestError('INVALID_CONVERSATION_LANGUAGE')
        if not self.reply_profiles:
            raise RequestError('OFFLINE_FIXTURE_LANGUAGE', 409)
        with self.lock, self.handsfree.condition:
            self.handsfree.language = language
            return {'conversation_language': language, 'host_language': language}

    def _preview_host(self, preview, data, cancel):
        """No cloud, inbox, permission change or persistent context before end-of-speech."""
        decoder, cohost = self.stt, self.cohost
        if (not cohost or cohost.variant not in 'DEF' or self.cloud_stt or not decoder.gpu
                or not decoder.identity or self.ingress.locked() or self.stopped.is_set()):
            return
        packet = AudioPacket.parse(data, maximum_seconds=self.pipeline.s.stt_max_seconds,
                                   minimum_rms=self.pipeline.s.stt_min_rms)
        if cohost.analyzer:
            preview.job = cohost.analyzer.start(packet.data)
        start = time.monotonic()
        result = decoder.transcribe(packet, language='ja', cohost=True, cancel=cancel)
        preview.elapsed_ms = round((time.monotonic()-start)*1000, 2)
        if result['speech'] and not cancel.is_set():
            preview.decoder = decoder
            preview.result = result

    def submit_audio(self, identifier, data, *, already_aired=False, cancel=None, language=None,
                     speech_end=None, preview=None, reply_gap_ms=None):
        if not re.fullmatch(r'[a-f0-9]{32}', identifier or ''):
            raise RequestError('INVALID_INPUT_ID')
        if not self.ingress.acquire(blocking=False):
            raise RequestError('HOST_MIC_BUSY', 409)
        try:
            with self.lock:
                if language is None:
                    language = self.handsfree.language
                if language not in ('ja', 'en', 'auto'):
                    raise RequestError('INVALID_CONVERSATION_LANGUAGE')
            inbox = self.pipeline.inbox
            comment = Comment('live-host', inbox.session, identifier, 'host', 'Host', '', time.time())
            with inbox.store.connect() as db:
                prior = db.execute('SELECT status FROM comment_inbox WHERE receipt=?', (comment.receipt,)).fetchone()
            if prior:
                return {'status': prior[0]}
            try:
                packet = AudioPacket.parse(data, maximum_seconds=self.pipeline.s.stt_max_seconds,
                                           minimum_rms=self.pipeline.s.stt_min_rms)
                cancel = cancel or self.stopped
                started = time.monotonic()
                analyzer = self.cohost.analyzer if self.cohost else None
                studio = language == 'ja' and self.cohost and self.cohost.variant in 'DEF'
                if not (studio and already_aired and speech_end and preview and preview.decoder is self.stt
                        and not self.cloud_stt):
                    preview = None
                job = preview.job if preview else None
                if analyzer and not preview:
                    job = analyzer.start(packet.data) if language == 'ja' else analyzer.start(packet.data, japanese=False)
                if self.cloud_stt and language != 'auto':
                    with self.cloud_stt.recognize(identifier, packet, language, cancel, comment.receipt) as text:
                        return self._queue_host(identifier, text, data, already_aired, cancel, language, started,
                                                analyzer, job, speech_end, reply_gap_ms=reply_gap_ms)
                options = {'cohost': True} if studio else {}
                result = preview.result if preview else self.stt.transcribe(packet, cancel=cancel, language=language, **options)
            except ProviderError as exc:
                with self.lock:
                    self.host_stt_counts[str(exc)] += 1
                raise RequestError(str(exc), 422) from None
            if not result['speech']:
                diag = self.stt.usage.get('local_diagnostics', {})
                if diag.get('reason') == 'RMS_VAD_NO_SPEECH' or diag.get('duration_after_vad') == 0:
                    reason = 'HOST_NO_VOICE'
                elif diag.get('language_probability', 1) < self.stt.s.stt_language_probability:
                    reason = 'HOST_LANGUAGE_UNCERTAIN'
                else:
                    reason = 'HOST_SPEECH_UNCLEAR'
                with self.lock:
                    self.host_stt_counts[reason] += 1
                raise RequestError(reason, 422)
            return self._queue_host(identifier, result['text'], data, already_aired, cancel, language, started, analyzer, job, speech_end,
                                    preview.elapsed_ms if preview else None, reply_gap_ms)
        finally:
            self.ingress.release()

    def _queue_host(self, identifier, text, data, already_aired, cancel, language, started, analyzer, job,
                    speech_end, preview_ms=None, reply_gap_ms=None):
        stt_final = time.monotonic()
        analysis = analyzer.collect(job) if analyzer else None
        if (already_aired and analysis and analysis[0] and type(reply_gap_ms) is int
                and 0 <= reply_gap_ms <= 4000 and cancel is self.handsfree.cancel):
            analysis = replace(analysis[0], reply_gap_ms=reply_gap_ms), analysis[1]
        inbox = self.pipeline.inbox
        comment = Comment('live-host', inbox.session, identifier, 'host', 'Host',
                          clean(text, 1000), time.time())
        clip = None if already_aired else Clip('Host', comment.text, data)
        host_pages = caption_layout(comment.text, host_transcript=True)[1] if already_aired else ()
        with self.lock:
            if self.stopped.is_set() or (cancel and cancel.is_set()):
                raise RequestError('PROGRAM_STOPPED', 409)
            if self.pipeline.paused_reason:
                raise RequestError('CONVERSATION_PAUSED', 409)
            status = inbox.put(comment)
            if status != 'queued':
                raise RequestError('HOST_INPUT_' + status.upper(), 409)
            self.host_stt_counts['accepted'] += 1
            review = getattr(analyzer, 'review', None)
            pending = (review, job, comment.text, data) if review and job and language == 'ja' else None
            self.host_analysis = (comment.receipt, pending, *analysis) if analysis else None
            # The inbox admits only one queued turn per host.
            reply_language = self.pipeline.s.language[:2] if language == 'auto' else language
            self.host_recognition = (comment.receipt, reply_language, stt_final, round(1000*(stt_final-started), 2), speech_end, preview_ms)
            self.next_check = 0
            if already_aired:
                self.host_caption = host_pages[0]
                self.host_caption_queue = deque(host_pages[1:])
                self.host_caption_until = self.frame + 6 * FPS
            else:
                self.pending_host = (comment.receipt, clip, time.monotonic() + self.pipeline.s.comment_ttl)
        return {'status': status}

    def finish_slot_turn(self):
        """At the slot boundary, finish the current human turn and a host input already underway."""
        with self.lock:
            if not self.slot_draining:
                self.slot_draining = True
                self.drain_host = bool(self.host_recognition or self.pending_host or self.speech_policy.host_speaking(self))
                self.pipeline.discard_prepared('slot_ended')
            host_in_progress = self.drain_host and (self.host_recognition or self.pending_host or self.speech_policy.host_speaking(self))
            return bool((self.token and not self._interruptible_initiative()) or host_in_progress)

    def start_tier(self, reason):
        """記事とTier表の切替は発話の間だけ。同一のチャット、音声、送出を使い続ける。"""
        pipe = self.pipeline
        desk = pipe.upcoming_desk
        with pipe.lock:
            if pipe.series:
                pipe.series.stop_preparing()
                pipe.retired_series, pipe.series = pipe.series, None
            if pipe.world_topics:
                pipe.world_topics.stop.set()
            pipe.upcoming_desk = None
            self.desk_show = pipe.desk_show = desk
            self.news_show = False
            self.news_greeting = self.audible_article_topic = self.audible_reading = None
            self.presented_headline = self.on_air_opening = self.round_on_air = None
            self.listener_card = ()
            self.series_signal_at = 0
            if self.on_air_thread:
                from ravora.on_air_thread import OnAirThread
                self.on_air_thread = pipe.inbox.on_air_thread = OnAirThread()
        print(f'JA_TIER_START elapsed_s={desk.now:.1f} reason={reason}', flush=True)

    def _begin(self):
        if self.twitch_intake:
            self.twitch_intake.wake_idle(self)
        if self.slot_draining:
            self.pipeline.reap_prepared()
            if not self.drain_host or not self.host_recognition:
                return
        if self.pending_host and time.monotonic() >= self.pending_host[2]:
            self.pending_host = None
        inbox_rev = self.pipeline.inbox.display_revision
        if inbox_rev != getattr(self, "_last_inbox_revision", -1):
            # P1 latency: wake immediately when a new comment arrives instead of waiting out the 120ms tick.
            self._last_inbox_revision = inbox_rev
            self.next_check = 0
        if time.monotonic() < self.next_check:
            return
        self.next_check = time.monotonic() + .12
        if self.bridge is not self.pipeline.bridge:
            # A cancelled opening may still be inside an already charged provider call.
            self.bridge = self.pipeline.bridge
            self.finished_audio_turn = None
        self.pipeline.reap_initiative()
        if self.finished_audio_turn and self.bridge.worker and not self.bridge.worker.is_alive():
            for path in self.audio_directory.glob(self.finished_audio_turn + '-*'):
                path.unlink(missing_ok=True)
            self.finished_audio_turn = None
        self.initiative_revision = (self.pipeline.inbox.display_revision,self.host_recognition)
        if self.speech_policy:
            if self.host_recognition and time.monotonic() - self.host_recognition[2] >= self.pipeline.s.comment_ttl:
                self.host_recognition = self.host_analysis = None
            if not self.host_recognition and self.speech_policy.host_speaking(self):
                if self.bridge.controller.character:
                    self.bridge.controller.character.note_mic_activity(speaking=True)
                return
        quiet = self._quiet_for_followup()
        if not quiet and self.bridge.controller.character:
            self.bridge.controller.character.note_mic_activity()
        pending = self.pipeline.promote() if self.pipeline.prepared else None
        if pending:
            self.bridge = pending.bridge
            comment = pending.comment
        else:
            if self.pipeline.prepared:
                return
            if desk := self.pipeline.upcoming_desk:
                voice = getattr(self.pipeline.world_topics, 'voice_thread', None)
                preparing = bool(voice and voice.is_alive())
                if reason := desk.news_end_reason(self.pipeline.series, preparing=preparing):
                    self.start_tier(reason)
            drain_args = {'only_receipt':self.host_recognition[0]} if self.slot_draining else {}
            select_started = time.time()
            allow_initiative = quiet and not self.slot_draining and not (self.topic_ending and self.topic_ending.pending)
            if self.desk_show or self.pipeline.upcoming_desk:
                if self.desk_show:
                    self.desk_show.sync()
                if self.transport and self.transport.status()['state'] != 'writing':
                    allow_initiative = False
            if self.news_show and self.on_air_thread and self.frame / FPS < self.on_air_thread.news_pause.until:
                # Inbox selection, host speech and prepared viewer replies remain live.
                allow_initiative = False
            signoff = self.topic_ending.closing_beat() if self.topic_ending and self.topic_ending.pending else None
            timed = getattr(self.topic_ending, 'timed', None)
            if timed and timed.due():
                allow_initiative = False
                signoff = timed.offer()
            bookend = signoff or (self.news_greeting if allow_initiative else None)
            if bookend and self.transport and self.transport.status()['state'] != 'writing':
                # Until the publisher has muxed its first keyframe, audio is discarded.
                # Keep sending frames and serving humans, but retain the greeting.
                allow_initiative = False
            elif bookend and quiet and not self.slot_draining:
                allow_initiative = True
                drain_args['bookend'] = bookend
            value = self.pipeline.next(allow_host_input=True, allow_initiative=allow_initiative,
                                       prefer_host=self.interrupt_initiatives, **drain_args)
            if not value['available']:
                return
            comment = value['comment']
            if comment['source'] == 'live-host':
                selected_at = time.time()
        receipt = comment['receipt']
        viewer_comment = comment['source'] in VIEWER_CHAT_SOURCES
        language = self.conversation_language
        self.latency = {'turn_to_program_signal_ms': None, 'prefix_frames': 0, 'prefix_wait_frames': 0}
        self.stt_final = self.host_speech_end = None
        self.host_features = self.host_review = None
        if self.host_recognition and self.host_recognition[0] == receipt:
            if self.host_analysis and self.host_analysis[0] == receipt:
                _, self.host_review, self.host_features, self.latency['acoustics'] = self.host_analysis
            self.host_analysis = None
            _, language, self.stt_final, self.latency['stt_ms'], self.host_speech_end, preview_ms = self.host_recognition
            if preview_ms is not None:
                self.latency['host_preview_stt_ms'] = preview_ms
            if self.host_speech_end is not None:
                self.latency['host_endpoint_ms'] = round(1000*(self.stt_final-self.host_speech_end) - self.latency['stt_ms'], 2)
            self.latency['stt_final_to_program_signal_ms'] = None
            self.host_recognition = None
            self.drain_host = False
        self.prefetched_comment = comment if pending else None
        self.viewer_receipt = receipt if viewer_comment else None
        self.reply_playback = ReplyPlayback() if viewer_comment else None
        self.individual_reply = (comment['source'] == 'twitch' and bool(comment.get('viewer'))
                                 and comment.get('reply_kind') != 'group')
        self.news_reply = None
        if self.news_show and self.on_air_thread and comment['source'] == 'twitch':
            viewer = comment.get('viewer') if comment.get('reply_kind') != 'group' else None
            self.news_reply = (viewer, self.on_air_thread.news_pause.classify(comment))
        self.prefetch_revision = None
        if pending:
            self.turn_started = pending.started
            self.token = pending.token
            self.prefix = pending.prefix
        else:
            self._profile(self.bridge, comment, language)
            self.turn_started = time.monotonic()
            if comment['source'] == 'live-host':
                self.latency.update(select_start=select_started, selected_at=selected_at, profile_ready=time.time())
                admission = getattr(self, 'last_host_admission', None)
                if admission and admission[0] == receipt:
                    self.latency.update(admission_lock=admission[1], admission_end=admission[2])
                    self.last_host_admission = None
            try:
                self.token = self.pipeline.begin(receipt)
            except ValueError as exc:
                if str(exc) != 'COMMENT_NO_LONGER_AVAILABLE':
                    raise
                self.pipeline.inbox.finish(receipt, 'expired')
                return
        # Allocate only on promotion. A prefetched reply must not retire the current clip.
        self.playout_generation += 1
        self.host_turn = comment['source'] == 'live-host'
        self.host_lead_end = None
        self.initiative_waiting = comment['source'] == 'ray-initiative'
        opening = self.pipeline.active_followup
        if self.desk_show:
            self.desk_turn = getattr(opening, 'desk_turn', None) or self.bridge.controller.desk_turn
            self.desk_show.begin(self.desk_turn)
        self.reading_beat = opening if getattr(opening, 'article_url', '') else None
        self.reading_chunks = self.unit_samples = self.bookend_chunks = 0
        if getattr(opening, 'bookend', '') == 'closing':
            self.topic_ending.signoff_started = True
            if self.topic_ending.timed and opening is self.topic_ending.timed.beat:
                self.topic_ending.timed.started = True
        if getattr(opening, 'bookend', '') == 'opening':
            self.news_greeting = None
        self.reading_progress = time.monotonic()
        self.program_unit = None
        if self.initiative_waiting and self.observations:
            self.program_unit = self.token['turn_id']
            self.unit_samples = 0
            self.unit_complete = False
            self.observations.open_program_unit(self.program_unit, self.pipeline.active_followup, time.time())
        self.last_error = None
        self.selected = receipt if viewer_comment and comment.get('reply_kind')!='group' else None
        self.last_spoken = self.first_spoken = ''
        if self.pending_host and self.pending_host[0] == receipt:
            self.clip = self.pending_host[1]
            self.clip.playout_generation = self.playout_generation
            self.pending_host = None
        self.cursor = 0
        self.reply_failed = False
        self.generated = False
        self.actions.clear()
        self.audio.clear()
        self.reaction = 'neutral'
        self.jev_scores = None
        self.action = ('neutral', 'none')
        if self.host_turn and self.host_features and self.host_features.pause_ms >= 350:
            self.reaction = 'thinking'  # provisional only, superseded by the real JEV event
        self.last_host_acting = 'normal'
        self.host_features = None
        self.emotion_turn = None
        if getattr(self.bridge.controller, 'ray_emotions', None):
            from ravora.ray_emotion import TurnExpression
            self.emotion_turn = TurnExpression()
            self.latency['chunk_expressions'] = self.emotion_turn.trace

    def _host_interrupt(self):
        return (self.ingress.locked() or self.pending_host or self.host_recognition
                or not self.mic.allows_initiative(during_playback=True))

    def _quiet_for_followup(self, *, during_playback=False):
        return not (self.ingress.locked() or self.pending_host) and self.mic.allows_initiative(
            during_playback=during_playback, require_echo_cancellation=self.interrupt_initiatives)

    def restart_speech_policy(self):
        """Swap the studio's turn arbiter between frames, retaining the live writer and its active turn."""
        import importlib
        from ravora import speech_priority
        with self.lock:
            board = (getattr(self, "what_if_board", None) is not None or getattr(self, "desk_show", None) is not None
                     or getattr(self.pipeline, "upcoming_desk", None) is not None)
            replacement = importlib.reload(speech_priority).SpeechPriority(board=board)
            refresh_english_voice(self)
            if self.observations and replacement.version != self.speech_policy.version:
                self.observations.speech_policy(self.frame,replacement.version)
            self.speech_policy = replacement
            self.policy_generation += 1

    def _interruptible_initiative(self):
        return self.interrupt_initiatives and self.pipeline.active_followup is not None

    def _receive_pcm(self, turn_id, text, packet, *, sample_rate=24000, acting='normal', close_up=False):
        if contact_details(text):
            raise ProviderError('PUBLIC_SPEECH_REJECTED')
        with self.lock:
            if self.stopped.is_set():
                return
            pending = self.pipeline.prepared
            if pending and pending.token['turn_id'] == turn_id:
                if pending.discarded or not pending.bridge.fence.current(pending.token):
                    return
                if pending.prefix is None:
                    pending.prefix = SpeechPrefix(text, sample_rate=sample_rate, acting=acting, close_up=close_up)
                prefix = pending.prefix
            elif self.token and self.token['turn_id'] == turn_id and self.bridge.fence.current(self.token):
                if self.prefix is None:
                    self.prefix = SpeechPrefix(text, sample_rate=sample_rate, acting=acting, close_up=close_up)
                prefix = self.prefix
            else:
                return
            if (prefix.text, prefix.sample_rate, prefix.acting, prefix.close_up) != (text, sample_rate, acting, close_up):
                raise ProviderError('PROGRAM_PCM_CHANGED')
            was_ready = prefix.consumed or len(prefix.pending) >= prefix.window
            prefix.feed(packet)
            if self.observations and not was_ready and len(prefix.pending) >= prefix.window:
                self.observations.ready(turn_id, time.time())

    def _fail_reading(self, reason, phase):
        beat = self.reading_beat
        with self.pipeline.lock:
            if self.pipeline.active_followup is beat:
                series = self.pipeline.series
                decision = series.reading_failed(beat, reason, turn=self.token['turn_id'],
                    samples=self.unit_samples, chunks=self.reading_chunks, phase=phase)
                if decision is None and series.active is beat:
                    # The final PCM frame already advanced the cursor before an ACK failed.
                    # Release the active beat so the next independent unit can be selected.
                    series.interrupt()
                receipt = self.pipeline.active_receipt
                if receipt:
                    self.pipeline.inbox.finish(receipt,'failed',reason)
                self.pipeline.active_receipt = self.pipeline.active_followup = None
                if phase == 'program_progress':
                    self.bridge.cancel()
        self._end()
        self.next_check = 0

    def _flush_signal(self):
        self.reading_beat = None
        if getattr(self, 'program_unit', None):
            self.observations.close_program_unit(self.program_unit, self.unit_samples, self.unit_complete)
            self.program_unit = None
        if self.observations and self.last_signal:
            self.observations.end_signal(self.token['turn_id'], *self.last_signal)
        self.last_signal = None

    def _end(self, played=False, *, keep_prepared=False):
        self._flush_signal()
        if self.desk_show:
            self.desk_show.finish(self.desk_turn, played)
            self.desk_turn = None
        self.prefetched_comment = None
        if self.pipeline.prepared:
            if not played and not keep_prepared:
                self.pipeline.discard_prepared('preceding_turn_interrupted')
            self.next_check = 0
        if not played:
            self.monitor_reset += 1
            self.monitor_history.clear()
        self.previous = self.last_spoken if played else ''
        self.previous_font = self.last_spoken_font
        self.history_until = self.frame + 6 * FPS if played else 0
        self.history_receipt = self.viewer_receipt if played else None
        self.news_reply = None
        self.viewer_receipt = None
        self.individual_reply = False
        self.reply_playback = None
        if self.host_turn:
            adapter = getattr(self.bridge.controller, 'text', None)
            if hasattr(adapter, 'cohost_features'):
                adapter.cohost_features = None
            if hasattr(adapter, 'cohost_direction'):
                adapter.cohost_direction = None
                adapter.cohost_owner = adapter.cohost_verdict = None
                adapter.cohost_guarded = False
        self.host_turn = False
        self.host_review = None
        self.selected = None
        self.last_spoken = ''
        self.initiative_waiting = False
        self.finished_audio_turn = self.token['turn_id']
        self.last_latency = {**self.latency, 'played': played}
        self.clip = self.token = self.monitor = self.prefix = None
        self.reverb.reset()
        self.monitor_origin = 0
        self.audio.clear()

    def _events(self):
        for event in self.bridge.poll(self.cursor)['events']:
            self.cursor += 1
            if event.get('token') != self.token:
                continue
            kind = event['kind']
            if kind == 'reaction' and event.get('reaction') in EXPRESSIONS:
                self.reaction = event['reaction']
                self.jev_scores = event.get('scores')
            elif kind == 'character_action':
                face, motion = event.get('expression'), event.get('motion')
                if face in EXPRESSIONS and motion in MOTIONS:
                    self.actions.append((face, motion))
            elif kind == 'audio':
                self.audio.append(dict(event, playout_generation=self.playout_generation))
                if self.viewer_receipt and event['index']==0 and 'elapsed_ms' in event:
                    self.pipeline.preparation_seconds.append((time.monotonic(),event['elapsed_ms']/1000))
            elif kind == 'complete':
                self.generated = True
            elif kind in ('error', 'held', 'cancelled'):
                self.failed += 1
                self.last_error = event.get('code')
                if kind in ('error','held') and self.reading_beat and self.pipeline.active_followup is self.reading_beat:
                    metrics = event.get('metrics', {})
                    waiting = metrics.get('chunks',0) < len(self.reading_beat.lines)
                    self._fail_reading(self.last_error or 'READING_FAILED',
                                       'awaiting_audio' if waiting else 'turn_completion')
                    break
                if kind != 'cancelled' and self.clip and (self.clip.speaker == 'Host'
                        or self._interruptible_initiative() and self.last_signal is not None):
                    self.reply_failed = True
                    self.audio.clear()
                else:
                    self._end()
                break

    def next_frame(self):
        with self.lock:
            return playout.next_frame(self)

    def _prepare_ray_audio(self, name, *, final):
        if self.reply_playback:
            self.reply_playback.start(self.clip)
        start = self.clip.position
        if getattr(self.clip, 'close_up', False):
            self.reverb.reset()
            pcm = self.clip.pcm[start:]
        else:
            pcm = self.reverb.render(self.clip.pcm[start:], final=final)
        self.clip.playout_pcm = self.clip.pcm[:start] + pcm
        if not pcm:
            self.monitor = None
            return
        self.monitor = (name, pcm_wave(pcm, RATE))
        self.monitor_origin = start
        self.monitor_sequence += 1
        frames = (len(pcm) + len(SILENCE) - 1) // len(SILENCE)
        self.monitor_history.append(MonitorClip(self.monitor_sequence, self.frame, self.frame + frames,
                                                self.token['turn_id'] if self.viewer_receipt or self.selected else None, self.monitor[1]))

    def monitor_packet(self, after):
        """A new listener joins live. An existing listener drains unexpired clips in order."""
        with self.lock:
            inbox = self.pipeline.inbox
            revision = inbox.removal_revision
            if revision != self.monitor_removal_revision:
                viewer_turns = {c.viewer_turn for c in self.monitor_history if c.viewer_turn}
                removed = {turn for turn in viewer_turns if inbox.removed_turn(turn)}
                if removed:
                    self.monitor_history = deque((c for c in self.monitor_history if c.viewer_turn not in removed),
                                                 maxlen=self.monitor_history.maxlen)
                    self.monitor_reset += 1
                self.monitor_removal_revision = revision
            latest = self.monitor_sequence
            generation = self.monitor_reset
            if self.stopped.is_set() or (self.token and not self.bridge.fence.current(self.token)):
                return latest, generation + 1, self.frame, 0, True, b''
            if after == latest:
                return latest, generation, self.frame, 0, False, b''
            if after is not None:
                for clip in self.monitor_history:
                    if clip.sequence == after + 1:
                        return clip.sequence, generation, clip.start_frame, 0, False, clip.wav
            if self.monitor and self.monitor_history and self.monitor_history[-1].sequence == latest:
                clip = self.monitor_history[-1]
                offset = (self.clip.position - self.monitor_origin) // 2
                return latest, generation, clip.start_frame, offset, True, clip.wav
            return latest, generation, self.frame, 0, True, b''

    def _turn_frame(self):
        return playout.turn_frame(self)

    def status(self):
        with self.lock:
            reader = self.pipeline.reader
            return {'transport': self.transport.status() if self.transport else None,
                    'stage': asdict(self.stage), 'frame': self.frame, 'turns_played': self.completed,
                    'turns_failed': self.failed, 'last_error': self.last_error,
                    'conversation_paused': self.pipeline.paused_reason,
                    'world_topics': self.pipeline.world_topics.status() if getattr(self.pipeline, 'world_topics', None) else None,
                    'chat': reader.snapshot() if reader else self.chat_status,
                    'reply_mode': self.pipeline.s.mode, 'interrupt_initiatives': self.interrupt_initiatives,
                    'speech_policy_generation': self.policy_generation,
                    'monitor_reset': self.monitor_reset,
                    'monitor_protocol': 'sequence_v1',
                    'monitor_audio': self.monitor[0] if self.monitor else None,
                    'monitor_offset_seconds': (self.clip.position-self.monitor_origin) / (2 * RATE) if self.monitor else 0,
                    'last_program_latency': self.last_latency,
                    'handsfree': self.handsfree.status(), 'host_language': self.handsfree.language,
                    'conversation_language': self.conversation_language,
                    'host_stt_provider': self.host_stt_provider, 'host_trim_db': self.mic.host_trim_db,
                    'bgm': self.bgm.status() if self.bgm is not None else None,
                    'host_stt_counts': dict(self.host_stt_counts), 'max_mic_seconds': self.pipeline.s.stt_max_seconds}

    def encoded(self, stage):
        with self.lock:
            delivery.encoded(self, stage)

    def close(self):
        self.stopped.set()
        self.handsfree.close()
        with self.lock:
            self._flush_signal()
            self.cohost = self.host_analysis = self.host_features = self.host_review = None
        self.pipeline.close()
        worker = self.bridge.worker
        if worker:
            worker.join(timeout=self.pipeline.s.turn_timeout + self.pipeline.s.timeout + 1)
        self.bridge.controller.program_pcm = None
        self.stt.close()
        if self.observations:
            reader = self.pipeline.reader
            self.observations.close(self.frame, reader.status if reader else self.chat_status['status'])
