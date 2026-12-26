#!/usr/bin/env python3
"""Run the headless Ray program locally or publish it to YouTube or Twitch."""
import argparse
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import replace
import errno
import json
import logging
import os
from pathlib import Path
import secrets
import signal
import sys
import tempfile
import threading
import time
import tomllib

ROOT = Path.cwd()

from ravora.conversation import ConversationBridge, MemoryStore
from ravora.developer_http import DeveloperHTTP
from ravora.desk_show import DeskShow, NEWS_MINUTES, NEWS_WAIT, program_mode
from ravora.input_pipeline import InputPipeline
from ravora.live_http import LiveHandler
from ravora.safety import TurnFence
from ravora.settings import boolean, load_settings, read_env, SettingsError
from ravora.twitch_identity import TwitchError
from ravora.youtube_auth import authorize, ChannelAPI, publisher_lock, YouTubeError


def default_env_file():
    return Path(os.environ.get('RAVORA_ENV_FILE', ROOT / '.env'))


def scheduled_limits(settings):
    from ravora.budget_status import scheduled_limits as limits_for
    limits = limits_for(settings)
    return replace(settings, monthly_reply_llm_usd=limits['reply_llm_usd'],
                   monthly_tts_chars=limits['tts_characters'],
                   stt_monthly_audio_seconds=limits['cloud_stt_seconds']).validate()


def make_pipeline(settings, store, audio, *, profiles=None):
    providers = None
    if profiles:
        from ravora.providers import JevReaction
        settings, text, speech = profiles[settings.language[:2]]
        providers = text, JevReaction(settings), speech
    bridge = ConversationBridge(settings, store, audio, TurnFence(), threading.RLock(), providers=providers)
    return InputPipeline(settings, store, bridge, [])


def program_profiles(settings, config, *, twitch):
    from ravora.avatar_rigs import RIGS
    from ravora.live_voice import live_reply_profiles
    profiles = live_reply_profiles(settings,twitch=twitch)
    if config.get('program_avatar',{}).get('renderer') in RIGS:
        from ravora.aivis_voice import KanonSpeech
        from ravora.irodori_speech import IrodoriSpeech
        voice = profiles['ja'][2]
        if isinstance(voice, (KanonSpeech, IrodoriSpeech)):
            voice.enable_ray_v2()
    return profiles


def slot_profiles(settings, config, *, twitch, policy=None):
    profiles = program_profiles(settings,config,twitch=twitch)
    if policy is not None:
        from ravora.luna_program import isolated_profiles
        return isolated_profiles(profiles,settings)
    return profiles


def slot_pipeline(stack, path, slot, settings, audio, profiles, policy, *, budgeted, launch_stop=None):
    if policy is None:
        store = MemoryStore(path)
        store.scheduled_budget = budgeted
        return store, make_pipeline(settings,store,audio,profiles=profiles)
    from ravora.luna_program import EnglishProgram, JapaneseProgram
    program_type = {'en-11': EnglishProgram, 'ja-19': JapaneseProgram}.get(getattr(slot,'arm',None))
    if not budgeted or not program_type or policy.arm != slot.arm:
        raise SettingsError('INVALID_LUNA_PROGRAM')
    program = program_type.open(path.parent,slot,policy,account=path)
    pipeline = make_pipeline(settings,program.store,audio,profiles=profiles)
    try:
        program.attach_live(stack,pipeline,launch_stop=launch_stop)
    except BaseException:
        pipeline.close()
        raise
    return program.store, pipeline


JA_NEWS_GREETING = 'こんばんは、レイです。気になる話があったら、チャットで教えてね。'


def prepare_news_greeting(series):
    if getattr(series, 'lang', None) != 'ja':
        return None
    try:
        # 原稿がない待機開始では opening_headline が音声準備を起動していない。
        series.demand()
        return series.bookend('opening', (JA_NEWS_GREETING,))
    except Exception as exc:
        print('JA_GREETING_UNAVAILABLE', type(exc).__name__, flush=True)
        return None


def news_greeting_for_launch(args, scheduled, prep, series):
    if (getattr(scheduled, 'arm', None) != 'ja-19' or args.restart_twitch_session or args.fresh_source):
        return None
    # 公開前のリトライでは同じ音声を使う。合成に失敗した場合も再送しない。
    if not hasattr(args, 'news_greeting'):
        args.news_greeting = prep.greeting if prep and prep.ready else prepare_news_greeting(series)
    return args.news_greeting


class SlotPreparation:
    """One private newsroom. Transfer its in-memory clips and cursor to one scheduled launch."""
    def __init__(self, stack, slot, config, env, settings, path, audio, stopping, *, policy=None):
        from ravora.world_topics import start_scheduled
        self.slot, self.config, self.env = slot, config, env
        self.base_settings = settings
        self.audio = audio
        self.luna_policy = policy
        self.generators = stack.enter_context(ExitStack())
        self.profiles = slot_profiles(settings,config,twitch=True,policy=policy)
        if (getattr(slot, 'arm', None) == 'ja-19'
                and config.get('program_avatar', {}).get('renderer') in ('ray-v2','ray-v3','ray-v4')):
            from ravora.slot_gpu import configure
            configure(self.profiles, config)
        self.store, self.pipeline = slot_pipeline(self.generators,path/'conversation.sqlite3',slot,
            self.profiles[slot.language][0],audio,self.profiles,policy,budgeted=True,launch_stop=stopping)
        from ravora.ray_emotion import attach
        attach(stack, self.pipeline, slot, config)
        self.started = time.monotonic()
        self.timings = {}
        self.greeting = None
        self.attached = self.requested = self.ready = False
        self.article_first = (config.get('twitch_live', {}).get('conversation_series') is True
                              and config.get('world_topics', {}).get('article_reading') is True)
        self.resources = stack.enter_context(ExitStack())
        self.resources.callback(self.close_unattached)
        self.world = start_scheduled(self.pipeline, slot, self.profiles, config, env,
                                     path / 'world_topics.sqlite3', stopping, preroll=True)
        if self.world:
            self.resources.callback(self.world.close)

    def mark(self, phase):
        self.timings[phase] = round(time.monotonic()-self.started, 3)
        print(f'TWITCH_SLOT_PREROLL phase={phase} elapsed_s={self.timings[phase]:.3f}', flush=True)

    def prime(self):
        series = self.pipeline.series
        if self.article_first:
            self.ready = bool(self.world and series and series.opening_headline())
            if self.ready and 'first_clip_ready' not in self.timings:
                self.mark('first_clip_ready')
                if self.slot.arm == 'ja-19':
                    self.greeting = prepare_news_greeting(series)
            return
        if not self.world or not series or self.ready or self.pipeline.s.character_max_initiatives != -1:
            return
        if not self.requested and (self.world.articles or
                self.world.state == 'ready' and (self.world.snapshot or self.world.signal_readings)):
            self.requested = True
            series.demand()
        with series.lock:
            lead = series.ready[0].clips[0] if series.ready and series.ready[0].clips else None
            self.ready = bool(lead and (not isinstance(lead, Future) or
                              lead.done() and not lead.cancelled() and lead.exception() is None))
        if self.ready:
            self.mark('first_clip_ready')

    def close_unattached(self):
        if not self.attached:
            try:
                self.pipeline.close()
            finally:
                self.generators.close()


def in_launch_window(slot, *, launching, preparation=None):
    from ravora.twitch_schedule import PREPARE_SECONDS, next_slot, slot_at
    now = time.time()
    if (preparation and preparation.slot == slot and preparation.article_first and preparation.ready
            and slot.start - PREPARE_SECONDS <= now < slot.start):
        return next_slot(now) == slot and slot_at(now) is None
    return slot_at(now, launching=launching) == slot


NEWS_OPENING_WAIT_SECONDS = 600
NEWS_STANDBY = object()

def opening_workers_failed(pipeline):
    world = pipeline.world_topics
    if world is None or (not world.thread.is_alive() and not world.articles):
        return 'SCHEDULED_NEWS_SOURCE_UNAVAILABLE'
    if pipeline.series is None:
        voice_thread = getattr(world, 'voice_thread', None)
        if voice_thread is None or not voice_thread.is_alive():
            return 'SCHEDULED_NEWS_VOICE_UNAVAILABLE'


def wait_for_news_opening(pipeline, window, scheduled, preparation, store, stop, *, deadline=None, confirm=None,
                          allow_standby=False, tier_fallback=False):
    """Wait for a playable lead, or return the permitted in-slot music standby."""
    from ravora.twitch_schedule import slot_held
    if deadline is None:
        deadline = max(window.start, time.time()) + NEWS_OPENING_WAIT_SECONDS
    recheck_delay = 1
    while not stop.is_set():
        if scheduled:
            with store.connect() as db:
                if slot_held(db, scheduled):
                    raise SettingsError('TWITCH_SLOT_RESTART_CANCELLED')
            if not in_launch_window(scheduled, launching=False, preparation=preparation):
                raise SettingsError('TWITCH_SLOT_EXPIRED')
        elif time.time() >= window.end:
            raise SettingsError('TWITCH_SLOT_EXPIRED')
        series = pipeline.series
        now = time.time()
        world = pipeline.world_topics
        if tier_fallback and window.start <= now < window.end and (
                now >= deadline or opening_workers_failed(pipeline) or
                (series and not series.thread.is_alive()) or
                (world and world.state == 'no_eligible_topic' and not world.articles)):
            if confirm:
                confirm()
            return None if stop.is_set() else NEWS_STANDBY
        if allow_standby and series and world and window.start <= now < window.end:
            no_material = world.state in ('ready', 'no_eligible_topic') and not any(
                a.expires > now and a.edition.url not in world.unavailable_readings for a in world.articles)
            if (no_material or now >= deadline) and world.thread.is_alive() and series.thread.is_alive():
                if confirm:
                    confirm()
                if stop.is_set():
                    return None
                if time.time() >= window.end:
                    raise SettingsError('TWITCH_SLOT_EXPIRED')
                return NEWS_STANDBY
        if now >= deadline:
            raise SettingsError('SCHEDULED_NEWS_OPENING_TIMEOUT')
        if series and (headline := series.opening_headline()) and time.time() >= window.start:
            if confirm is None:
                return headline
            confirm()
            if (not stop.is_set() and time.time() < min(window.end, deadline)
                    and pipeline.series.opening_headline() == headline):
                return headline
            remaining = min(window.end, deadline) - time.time()
            if remaining > 0:
                stop.wait(min(recheck_delay, remaining))
                recheck_delay = min(30, recheck_delay * 2)
            continue
        elif not tier_fallback and (failure := opening_workers_failed(pipeline)):
            raise SettingsError(failure)
        stop.wait(.25)


def prepare_slot(stack, slot, stopping):
    from ravora.world_topics import options
    from ravora.twitch_schedule import PREPARE_SECONDS
    env = default_env_file()
    config_path = ROOT / 'config.toml'
    config = tomllib.loads(config_path.read_text()) if config_path.exists() else {}
    if not slot.start - PREPARE_SECONDS <= time.time() < slot.start:
        return None
    if mode := program_mode(config, slot.language):
        if config.get('desk_sources', {}).get('x') is True:
            from ravora.desk_sources import prepare
            report = prepare(ROOT/'state', slot, mode, config, env=env, preroll=True,
                             active=lambda: not stopping.is_set() and time.time() < slot.start-30)
            print('JA_DESK_PREP ' + json.dumps(report), flush=True)
        if mode != 'news_tier':
            return None
    if not options(config.get('world_topics', {}),slot,env):
        return None
    settings = scheduled_limits(load_settings(env, mode='cloud', live_studio=True))
    if not (settings.api_enabled and settings.character_enabled and settings.character_initiative_enabled):
        return None
    idle = None if mode else config.get('twitch_live', {}).get('scheduled_audience_idle_seconds')
    settings = replace(settings, comment_source='twitch', youtube_read_enabled=False,
                       character_idle_seconds=idle if idle is not None else settings.character_idle_seconds).validate()
    from ravora.luna_program import live_settings, selected
    policy = selected(config,slot,ROOT)
    settings = live_settings(settings,policy,google_tts='google' in (settings.twitch_ja_tts,settings.twitch_en_tts))
    audio = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='ray-slot-audio-')))
    return SlotPreparation(stack, slot, config, env, settings, ROOT / 'state', audio, stopping,policy=policy)


def run(args, *, scheduled=None, operator_stop=None):
    directory = ROOT / 'state/youtube'
    prestart_retry = getattr(args, 'prestart_retry', False)
    budgeted_start = getattr(args, 'twitch_scheduled_budget', False)
    fresh = getattr(args, 'fresh_source', None)
    restarting = getattr(args, 'restart_twitch_session', None)
    if restarting:
        from ravora.twitch_schedule import slot_at
        active_slot = slot_at(time.time())
        if scheduled is not None and scheduled != active_slot:
            raise SettingsError('TWITCH_SLOT_EXPIRED')
        scheduled = active_slot
        if not scheduled or (args.host_language and args.host_language != scheduled.language):
            raise SettingsError('TWITCH_SLOT_RESTART_SOURCE_MISMATCH')
        args.host_language = scheduled.language
    if args.authorize_youtube:
        authorize(directory)
        return
    from ravora.live_media import (
        DEFAULT_INGEST, TWITCH_INGEST, FPS, ProgramWriter, Scene, SILENCE, Stage, av,
        publish_target, twitch_publish_target, validate_video_encoder,
    )
    from ravora.youtube_broadcast import Broadcast, DEFAULT_LATENCY_PREFERENCE, validate_latency_preference, video_metadata
    from ravora.live_program import LiveProgram
    from ravora.live_bgm import DEFAULT_BGM_DB, LoopingMusic, bgm_tracks, validate_bgm_db
    from ravora.live_mic import validate_host_trim_db
    from ravora.live_reverb import DEFAULT_RAY_REVERB_MIX, validate_ray_reverb_mix
    from ravora.live_metrics import StudioMetrics
    s = load_settings(args.env, mode=args.mode, live_studio=True)
    twitch = args.publish_twitch
    google_speech = not twitch or s.twitch_en_tts == 'google' or s.twitch_ja_tts == 'google'
    publishing = args.publish or args.auto_broadcast or twitch
    destination = ('twitch' if twitch else 'youtube') if publishing else None
    host_input_only = args.host_only or twitch
    if args.host_only and publishing:
        raise SettingsError('HOST_ONLY_CANNOT_PUBLISH')
    override = getattr(args, 'program_config', None) or getattr(args, 'config', None)
    config_path = override or ROOT / 'config.toml'
    config = tomllib.loads(config_path.read_text()) if override or config_path.exists() else {}
    voice = config.get('developer_voice', {})
    use_dell_mic = args.dell_mic or (twitch and scheduled is not None and voice.get('input_source') == 'dell')
    live_config = config.get('youtube_live', {})
    if not isinstance(live_config, dict):
        raise SettingsError('INVALID_PROGRAM_VIDEO_ENCODER')
    editorial_window = scheduled
    scheduled_idle = None
    desk_mode = None
    news_first = False
    if twitch:
        twitch_config = config.get('twitch_live', {})
        if not isinstance(twitch_config, dict):
            raise SettingsError('INVALID_PROGRAM_VIDEO_ENCODER')
        if scheduled or budgeted_start:
            s = scheduled_limits(s)
        if getattr(args, 'twitch_current_editorial_slot', False):
            from ravora.twitch_schedule import slot_at
            editorial_window = slot_at(time.time())
            if editorial_window is None or editorial_window.language != args.host_language:
                raise SettingsError('TWITCH_SLOT_RESTART_SOURCE_MISMATCH')
        elif budgeted_start and (twitch_config.get('ray_can_end_slot') is True or program_mode(config, args.host_language)):
            from ravora.topic_ending import FiniteBroadcast
            opened = int(time.time())
            editorial_window = FiniteBroadcast(opened, opened + args.seconds, args.host_language)
        if editorial_window:
            desk_mode = program_mode(config, editorial_window.language)
            news_first = (desk_mode == 'news_tier' and getattr(editorial_window, 'arm', None) == 'ja-19'
                          and time.time() < editorial_window.start + NEWS_MINUTES * 60)
            if desk_mode and (not s.character_initiative_enabled or s.character_max_initiatives != -1 or s.max_chunks < 6):
                raise SettingsError('JA_DESK_REQUIRES_RECURRING_SPEECH_AND_SIX_CHUNKS')
        scheduled_idle = twitch_config.get('scheduled_audience_idle_seconds') if editorial_window and not desk_mode else None
        if scheduled_idle is not None:
            s = replace(s, character_idle_seconds=scheduled_idle).validate()
        video_encoder = validate_video_encoder(twitch_config.get('video_encoder', 'libx264'), twitch=True)
    else:
        made_for_kids = live_config.get('made_for_kids')
        if made_for_kids is not None and type(made_for_kids) is not bool:
            raise SettingsError('INVALID_YOUTUBE_MADE_FOR_KIDS')
        latency_preference = validate_latency_preference(live_config.get('latency_preference', DEFAULT_LATENCY_PREFERENCE))
        video_encoder = validate_video_encoder(live_config.get('video_encoder', 'libx265'))
    host_trim_db = validate_host_trim_db(live_config.get('host_trim_db', 0.0))
    playlist = bgm_tracks(live_config, config_path.resolve().parent)
    bgm_db = validate_bgm_db(live_config.get('bgm_volume_db', DEFAULT_BGM_DB))
    ray_reverb_mix = validate_ray_reverb_mix(live_config.get('ray_reverb_mix', DEFAULT_RAY_REVERB_MIX))
    host_mic_cleanup = live_config.get('host_mic_cleanup', True)
    if type(host_mic_cleanup) is not bool:
        raise SettingsError('INVALID_HOST_MIC_CLEANUP')
    configured_target = bool(s.youtube_chat_id or s.youtube_video_id)
    managed = args.auto_broadcast or (args.publish and not configured_target)
    if (args.privacy or args.title) and not managed:
        raise SettingsError('YOUTUBE_TITLE_AND_PRIVACY_REQUIRE_AUTO_BROADCAST')
    metadata = video_metadata(live_config.get('metadata', {}), args.title) if managed or (args.check and not twitch) else None
    twitch_chat = False
    if args.check or publishing:
        # Other services serialize ProviderSettings for their workers. Keep the
        # RTMPS publish credential exclusively in this process.
        values = read_env(args.env)
        key_var, url_var, default_ingest = (
            ('TWITCH_STREAM_KEY', 'TWITCH_RTMPS_URL', TWITCH_INGEST) if twitch
            else ('YOUTUBE_STREAM_KEY', 'YOUTUBE_RTMPS_URL', DEFAULT_INGEST)
        )
        stream_key = os.environ.get(key_var, values.get(key_var, ''))
        base = os.environ.get(url_var, values.get(url_var, default_ingest))
        if twitch:
            try:
                twitch_chat = boolean(os.environ.get('TWITCH_CHAT_ENABLED', values.get('TWITCH_CHAT_ENABLED', 'true')))
            except ValueError as exc:
                raise SettingsError('INVALID_TWITCH_CHAT_ENABLED') from exc
        del values
    if (scheduled or budgeted_start) and not twitch_chat:
        raise SettingsError('TWITCH_SCHEDULE_CHAT_REQUIRED')
    from ravora.luna_program import live_settings, readiness, selected
    luna_policy = selected(config,scheduled,ROOT) if twitch else None
    if args.check:
        if twitch and stream_key:
            twitch_publish_target(base, stream_key)
        report = {'conversation_api_enabled': s.api_enabled, 'missing_conversation_keys': readiness(s,luna_policy,google_tts=google_speech),
                  'stream_key_set': bool(stream_key), 'video_encoder': video_encoder, 'host_trim_db': host_trim_db,
                  'host_mic_cleanup': host_mic_cleanup, 'ray_reverb_mix': ray_reverb_mix,
                  'character_initiative_enabled': s.character_enabled and s.character_initiative_enabled and s.character_max_initiatives != 0,
                  'character_idle_seconds': s.character_idle_seconds, 'character_max_initiatives': s.character_max_initiatives,
                  'bgm_volume_db': bgm_db, 'bgm_tracks': [track.stem for track in playlist],
                  'bgm_missing_tracks': [track.stem for track in playlist if not track.is_file()]}
        if twitch:
            report['ja_program'] = program_mode(config) or 'news'
            if luna_policy is not None:
                from ravora.luna_program import check_launch
                report[scheduled.language+'_generation'] = 'luna_only'
                report['luna'] = check_launch(ROOT/'state',scheduled,luna_policy)
            if 'ja_opening' in twitch_config:
                from ravora.opening_movie import Opening
                with ExitStack() as check:
                    report['ja_movies'] = Opening(check, ROOT, twitch_config).status
            report.update(twitch_ja_tts=s.twitch_ja_tts, twitch_en_tts=s.twitch_en_tts, tts_language_confidence=s.tts_language_confidence)
            from ravora.twitch_chat import cli_config_path
            report.update(publish_destination=destination, chat_input='twitch' if twitch_chat else 'host_only',
                          scheduled_audience_required=scheduled_idle is not None, interrupt_initiatives=bool(scheduled),
                          twitch_chat_cli_config_exists=cli_config_path().is_file())
        else:
            report.update(youtube_read_enabled=s.youtube_read_enabled, youtube_api_key_set=bool(s.youtube_key),
                          chat_requests_per_hour=s.youtube_chat_requests_per_hour,
                          chat_daily_unit_limit=s.youtube_chat_daily_units, chat_target_set=configured_target,
                          broadcast_metadata=metadata, self_declared_made_for_kids=made_for_kids,
                          latency_preference=latency_preference, oauth_client_file=(directory/'client.json').is_file(),
                          oauth_token_file=(directory/'token.json').is_file())
        print(json.dumps(report, ensure_ascii=False))
        return
    if publishing and args.mode != 'cloud':
        raise SettingsError('PUBLISH_REQUIRES_CLOUD_MODE')
    if args.mode == 'cloud':
        if not s.api_enabled:
            raise SettingsError('RAVORA_API_ENABLED_REQUIRED')
        if luna_policy is None:
            s.require_ready(google_tts=google_speech)
        if not host_input_only and not s.youtube_read_enabled:
            raise SettingsError('YOUTUBE_READ_ENABLED_REQUIRED')
        if not host_input_only and not managed and not (s.youtube_key and configured_target):
            raise SettingsError('CONFIGURE_YOUTUBE_READ_ENABLED_API_KEY_AND_VIDEO_OR_CHAT_ID')
        comment_source = 'twitch' if twitch_chat else ('developer' if host_input_only else 'youtube')
        s = replace(s, comment_source=comment_source,
                    youtube_read_enabled=False if host_input_only else s.youtube_read_enabled)
        if luna_policy is not None:
            s = live_settings(s,luna_policy,google_tts=google_speech)
    else:
        s = replace(s, api_enabled=False, memory_api_enabled=False, stt_api_enabled=False,
                    youtube_read_enabled=False, comment_source='developer' if args.host_only else 'youtube-fixture')
    if not s.character_enabled:
        raise SettingsError('RAVORA_CHARACTER_ENABLED_REQUIRED')
    url = None
    if publishing and not managed:
        target_for = twitch_publish_target if twitch else publish_target
        url = target_for(base, stream_key)
    # Native libav errors can embed its destination. Report stable codes only.
    av.logging.set_level(av.logging.PANIC)
    stop = threading.Event()
    def request_stop(*_):
        stop.set()
        if operator_stop is not None:
            operator_stop.set()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, request_stop)
    signal.signal(signal.SIGHUP, signal.SIG_IGN if args.seconds is None else request_stop)
    reload_policy = threading.Event()
    if scheduled:
        signal.signal(signal.SIGUSR1, lambda *_: reload_policy.set())
    runtime = ROOT / '.runtime'
    runtime.mkdir(mode=0o700, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix='twitch-live-' if twitch else 'youtube-live-', dir=runtime))
    print('Run:', run_dir, flush=True)
    label = 'gpt-6-luna fast' if luna_policy is not None else s.gemini_model
    print('Replies:', 'offline English fixture' if args.mode == 'offline' else label, flush=True)
    if operator_stop is not None and operator_stop.is_set():
        return
    with ExitStack() as stack:
        bgm = LoopingMusic(playlist, bgm_db) if playlist else None
        if bgm is not None:
            stack.callback(bgm.close)
        if desk_mode and (not bgm or not bgm.prime()):
            raise SettingsError('DESK_MUSIC_UNAVAILABLE')
        broadcast = None
        previous_id = None
        prior_streams = set()
        prep = None
        if scheduled:
            from ravora.database import Database
            from ravora.twitch_schedule import DRAIN_SECONDS, START_GRACE, predecessor, scheduled_lock
            if fresh:
                stack.enter_context(publisher_lock(directory,busy_code='RAY_PUBLISHER_ALREADY_RUNNING'))
            elif restarting:
                from ravora.luna_program import schedule_store
                from ravora.twitch_schedule import reserve_slot_restart
                stack.enter_context(publisher_lock(directory, busy_code='RAY_PUBLISHER_ALREADY_RUNNING'))
                previous_id = reserve_slot_restart(schedule_store(ROOT,scheduled,ROOT/'state/conversation.sqlite3'),
                                                   scheduled, restarting)
            else:
                previous = predecessor(Database.existing(ROOT/'state/conversation.sqlite3'), scheduled)
                previous_id = previous[0] if previous else None
                stack.enter_context(scheduled_lock(directory, scheduled, previous))
        elif twitch:
            stack.enter_context(publisher_lock(directory, busy_code='RAY_PUBLISHER_ALREADY_RUNNING'))
        elif publishing:
            stack.enter_context(publisher_lock(directory))
        if scheduled:
            from ravora.twitch_schedule_api import fresh_channel, prepare_channel
            prep = getattr(args, 'slot_preparation', None)
            if prep and ((desk_mode and not news_first) or prep.attached or scheduled != prep.slot or prep.config != config or prep.env != args.env
                         or prep.base_settings != s or fresh or restarting or not twitch
                         or getattr(prep, 'luna_policy', None) != luna_policy
                         or (prep.article_first and opening_workers_failed(prep.pipeline))):
                prep.resources.close()
                prep = None
            if not twitch or not in_launch_window(scheduled, launching=not (restarting or fresh or prestart_retry), preparation=prep):
                raise SettingsError('TWITCH_SLOT_EXPIRED')
            until = min(scheduled.end,time.time()+START_GRACE) if restarting else scheduled.start+START_GRACE
            if prestart_retry:
                until = min(scheduled.end, time.time()+15)
            if fresh:
                from ravora.twitch_boot import BOOT_REASON, boot_ready
                if fresh[1] == BOOT_REASON:
                    with Database.existing(ROOT/'state/conversation.sqlite3').connect() as db:
                        boot_ready(db, scheduled, fresh[0], stop)
                    channel = prepare_channel(ROOT/'state/twitch', scheduled.language, update=True,
                                              independent_chat=True, stop=stop)
                else:
                    channel = fresh_channel(ROOT/'state/twitch',scheduled.language,stop)
            elif restarting:
                from ravora.twitch_schedule_api import recovery_channel
                channel = recovery_channel(ROOT/'state/twitch',scheduled.language,previous_id,until,stop)
            else:
                channel = prepare_channel(ROOT/'state/twitch',scheduled.language,update=True,
                                          independent_chat=True,previous=previous_id,until=until,stop=stop)
            if not channel['matches_slot']:
                raise SettingsError('TWITCH_CHANNEL_UPDATE_UNCONFIRMED')
        if budgeted_start:
            from ravora.twitch_schedule_api import prepare_channel
            channel = prepare_channel(ROOT/'state/twitch',args.host_language,update=False,independent_chat=True)
            if not channel['matches_slot']:
                raise SettingsError('TWITCH_CHANNEL_UPDATE_UNCONFIRMED')
        if managed:
            api, channel = ChannelAPI.connect(directory)
            stack.callback(api.http.close)
            broadcast = Broadcast(api, directory, channel, args.title, args.privacy or 'unlisted', stop,
                                  metadata=metadata, made_for_kids=made_for_kids, latency_preference=latency_preference)
        language = args.host_language or s.stt_language
        default_locale = s.voice_input_language if s.voice_profile == 'fast_streaming' else s.language
        if args.host_language is None and language == 'auto' and (use_dell_mic or s.mode == 'cloud'):
            language = default_locale[:2]
        code = default_locale[:2] if language == 'auto' else language
        profiles = None
        if s.mode == 'cloud':
            if s.voice_profile == 'fast_streaming' and not s.tts_key and google_speech:
                raise SettingsError('GOOGLE_TTS_API_KEY_REQUIRED_FOR_CHIRP')
            profiles = prep.profiles if prep else slot_profiles(s,config,twitch=twitch,policy=luna_policy)
            if twitch:
                from ravora.twitch_voice import warm_twitch_voices
                gpu_slot = (getattr(editorial_window, 'arm', None) == 'ja-19'
                            and config.get('program_avatar', {}).get('renderer') in ('ray-v2','ray-v3','ray-v4'))
                if gpu_slot:
                    from ravora.slot_gpu import validate_launch
                    validate_launch(profiles, config, args.scene_dir)
                warm_twitch_voices(profiles, allow_unavailable=not gpu_slot)
                print(f"Twitch reply voices ja={profiles['ja'][2].voice} en={profiles['en'][2].voice} "
                      f"language_confidence={s.tts_language_confidence:g}", flush=True)
            s = profiles[code][0]
        if prep:
            audio, store, pipeline = prep.audio, prep.store, prep.pipeline
        else:
            audio = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=run_dir)))
            ledger = ROOT / 'state/conversation.sqlite3' if args.mode == 'cloud' else run_dir / 'offline.sqlite3'
            store, pipeline = slot_pipeline(stack,ledger,scheduled,s,audio,profiles,luna_policy,
                                            budgeted=bool(scheduled or budgeted_start),launch_stop=stop)
            if twitch and editorial_window:
                from ravora.ray_emotion import attach
                attach(stack, pipeline, editorial_window, config)
        bridge = pipeline.bridge
        if twitch and s.twitch_recall_mode == 'session' and store.window is not None:
            print(f'TWITCH_SESSION_MEMORY active turns={min(s.memory_turns,4)} idle_seconds={store.window.idle} '
                  f'viewer_capacity={store.window.capacity}', flush=True)
        if not use_dell_mic:
            voice = {}
        from ravora.settings import validate_handsfree_onset_dbfs
        onset = validate_handsfree_onset_dbfs(voice.get('handsfree_onset_dbfs', s.handsfree_onset_dbfs))
        silence = voice.get('end_silence_ms', 800)
        if type(silence) is not int or not 300 <= silence <= 2500:
            raise SettingsError('INVALID_END_SILENCE_MS')
        from ravora.what_if_board import WhatIfBoard, select_prompt
        desk = DeskShow.for_slot(stack, store.path.parent, desk_mode, editorial_window) if desk_mode else None
        if news_first and desk.tier_started:
            # 原稿切れで先にTierへ進んだ枠も復旧時に冒頭へ戻さない。
            news_first = False
        board = WhatIfBoard(select_prompt(now=editorial_window.start)) if twitch and editorial_window and not desk else None
        program = LiveProgram(pipeline, audio, host_language=language, reply_profiles=profiles,
                              onset_dbfs=onset, silence_ms=silence, host_trim_db=host_trim_db,
                              host_mic_cleanup=host_mic_cleanup, ray_reverb_mix=ray_reverb_mix, bgm=bgm, prefetch=args.prefetch,
                              initiative_language=editorial_window.language if editorial_window else None,
                              interrupt_initiatives=bool(editorial_window), what_if_board=board,
                              reply_extension=bool(twitch and editorial_window), desk_show=None if news_first else desk,
                              upcoming_desk=desk if news_first else None)
        program.voice_env_file = args.env
        if luna_policy is None and twitch and getattr(scheduled, 'arm', None) == 'ja-19':
            from ravora.luna_live import attach as attach_luna
            attach_luna(stack, pipeline, scheduled, ROOT / 'luna.json')
        stack.callback(program.close)
        if prep:
            prep.attached = True
            stack.callback(prep.resources.close)
            prep.mark('attached')
        ending = None
        if (not desk and editorial_window and twitch and profiles and s.character_enabled and s.character_initiative_enabled
                and config.get('twitch_live', {}).get('ray_can_end_slot') is True):
            from ravora.topic_ending import TopicEnding
            ending = TopicEnding.for_program(editorial_window, program, profiles[editorial_window.language][0])
            program.topic_ending = ending
            stack.callback(ending.close)
        topics = prep.world if prep else None
        if (news_first or not desk) and not prep and editorial_window and twitch and s.character_enabled and s.character_initiative_enabled:
            from ravora.world_topics import start_scheduled
            topics = start_scheduled(pipeline, editorial_window, profiles, config, args.env, ROOT/'state/world_topics.sqlite3', stop)
            if topics:
                stack.callback(topics.close)
        from ravora.studio_operator import configure
        configure(program, config.get('developer_voice', {}))
        program.uses_dell_mic = use_dell_mic
        if use_dell_mic:
            from ravora.studio_dell_stt import configure as configure_dell_stt
            configure_dell_stt(program, voice)
        if program.stt.gpu:
            program.stt.warm_cuda()
            print('JA_SLOT_STT', program.stt.identity['device'], program.stt.identity['compute_type'], flush=True)
        print('Host STT:', program.host_stt_provider, flush=True)
        if program.cloud_stt and language != 'auto':
            from ravora.providers import ProviderError
            try:
                program.cloud_stt.access_token()
            except ProviderError as exc:
                print('Host STT authentication:', str(exc), flush=True)
        secret = secrets.token_urlsafe(32)
        try:
            server = DeveloperHTTP(program, secret, args.port, handler=LiveHandler)
        except OSError as exc:
            code = ('HOST_CONSOLE_PORT_IN_USE' if exc.errno == errno.EADDRINUSE
                    else 'HOST_CONSOLE_BIND_FAILED')
            raise SettingsError(f'{code} 127.0.0.1:{args.port} ({errno.errorcode.get(exc.errno, "UNKNOWN")})') from None
        stack.callback(server.server_close)
        server.metrics = StudioMetrics(program)
        server.dell_mic = None
        if use_dell_mic:
            from ravora.live_dell_mic import DellCapture
            device = voice['dell_device']
            server.dell_mic = DellCapture(device, program.mic, s.stt_max_seconds)
            # A scheduled slot can go live even if its normally muted USB mic is unplugged.
            # Probe the device on the operator's first open. Interactive launches may prompt.
            if args.dell_mic and scheduled is None:
                server.dell_mic.prepare()
            stack.callback(server.dell_mic.close)
        scene = Scene(args.scene_dir, live=publishing, animated=args.scene_dir is None, slot=scheduled)
        server.scene = scene
        if args.scene_dir is None:
            server.avatar_assets, server.avatar_manifest = {}, None
            if 'pngtuber' in config or 'program_avatar' in config:
                from ravora.live_avatar import bind_program_avatar
                bind_program_avatar(server, config_path.resolve().parent, config)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        stack.callback(thread.join)
        stack.callback(server.shutdown)
        if args.scene_dir is None:
            from ravora.live_avatar import ProgramAvatar
            scene.avatar = ProgramAvatar(server.server_port, run_dir)
            stack.callback(scene.avatar.close)
            if (twitch and getattr(editorial_window, 'arm', None) == 'ja-19'
                    and config.get('program_avatar', {}).get('renderer') in ('ray-v2','ray-v3','ray-v4')):
                from ravora.slot_gpu import check_avatar
                print('JA_SLOT_GPU', check_avatar(scene.avatar), video_encoder, flush=True)
                if scene.avatar.renderer in ('ray-v3', 'ray-v4') and twitch_config.get('ja_gpu_compositor') is True:
                    from ravora.gpu_compositor import Compositor
                    from ravora.video_reload import Video
                    scene.video = Video()
                    stack.callback(scene.video.close)
                    scene.video.request(Compositor, scene.avatar.renderer)
                    scene.avatar.gpu_decode = True
            print('Conversation avatar:', scene.avatar.renderer, flush=True)
            if server.avatar_manifest:
                print('Avatar model:', server.avatar_manifest['name'], flush=True)
        if stop.is_set():
            return
        opening = None
        if twitch and scheduled:
            from ravora.opening_movie import prepare_opening
            opening = prepare_opening(stack, ROOT, twitch_config, scheduled, restarting=restarting, fresh=fresh)
            if opening:
                print('RAY_MOVIE_PREPARED', opening.status, flush=True)
        article_first = False
        if (news_first or not desk) and editorial_window and twitch and config.get('twitch_live', {}).get('conversation_series') is True:
            from ravora.world_topics import options
            opts = options(config.get('world_topics', {}), editorial_window, args.env)
            article_first = bool(opts and opts.article_reading)
        if news_first and not article_first:
            program.start_tier('news_disabled')
        if article_first:
            if (not topics and not news_first) or s.character_max_initiatives != -1:
                raise SettingsError('SCHEDULED_ARTICLE_OPENING_UNAVAILABLE')
            if not bgm or not bgm.prime():
                raise SettingsError('NEWS_WAITING_MUSIC_UNAVAILABLE')
            news_deadline = getattr(args, 'news_opening_deadline', None)
            if news_deadline is None:
                news_deadline = max(editorial_window.start, time.time()) + (NEWS_WAIT if news_first else NEWS_OPENING_WAIT_SECONDS)
                args.news_opening_deadline = news_deadline
            headline = wait_for_news_opening(pipeline, editorial_window, scheduled, prep, store, stop, deadline=news_deadline,
                                             allow_standby=opts.in_depth, tier_fallback=news_first)
            if not headline:
                return
            program.news_show = True
            program.presented_headline = None if headline is NEWS_STANDBY else headline
            if not news_first or headline is not NEWS_STANDBY:
                program.news_greeting = news_greeting_for_launch(args, scheduled, prep, pipeline.series)
        # Open the selected encoder before a managed broadcast is created or bound.
        def confirm_channel():
            nonlocal channel
            if not (scheduled or budgeted_start):
                return
            # Recheck just before opening the RTMPS destination after avatar setup.
            if scheduled and not in_launch_window(scheduled, launching=not (article_first or restarting or fresh or prestart_retry), preparation=prep):
                raise SettingsError('TWITCH_SLOT_EXPIRED')
            if fresh:
                channel = fresh_channel(ROOT/'state/twitch',scheduled.language,stop)
            else:
                channel = prepare_channel(ROOT/'state/twitch',scheduled.language if scheduled else args.host_language,
                                          update=False,independent_chat=True)
            if not channel['matches_slot']:
                raise SettingsError('TWITCH_CHANNEL_UPDATE_UNCONFIRMED')
        confirm_channel()
        if stop.is_set():
            return
        if scheduled:
            from ravora.twitch_identity import retired_ids
            from ravora.twitch_schedule import DURATION
            with store.connect() as db:
                prior_streams.update(retired_ids(db,scheduled.start-DURATION))
                if restarting:
                    prior_streams.update(retired_ids(db,scheduled.start))
        if fresh:
            from ravora.twitch_fresh import record_attempt
            attempt, prior_slot_ids = stack.enter_context(record_attempt(store,scheduled,*fresh,operator_stop))
            prior_streams.update(prior_slot_ids)
            previous = predecessor(store, scheduled)
            if previous and previous[0]:
                prior_streams.add(previous[0])
        if article_first and headline is not NEWS_STANDBY and (time.time() >= news_deadline or pipeline.series.opening_headline() != headline):
            headline = wait_for_news_opening(pipeline, editorial_window, scheduled, prep, store, stop,
                                             deadline=news_deadline, confirm=confirm_channel, allow_standby=opts.in_depth,
                                             tier_fallback=news_first)
            if not headline:
                return
            program.presented_headline = None if headline is NEWS_STANDBY else headline
        if article_first and headline is NEWS_STANDBY and news_first:
            program.start_tier('no_playable_lead')
            article_first = False
        if article_first and headline is NEWS_STANDBY:
            if not pipeline.world_topics or not pipeline.world_topics.thread.is_alive():
                raise SettingsError('SCHEDULED_NEWS_SOURCE_UNAVAILABLE')
            if not pipeline.series or not pipeline.series.thread.is_alive():
                raise SettingsError('SCHEDULED_NEWS_VOICE_UNAVAILABLE')
            if stop.is_set() or time.time() >= editorial_window.end:
                return
            print('SCHEDULED_NEWS_STANDBY music and chat while awaiting a playable article', flush=True)
        if scheduled:
            from ravora.twitch_schedule import slot_held
            with store.connect() as db:
                if not in_launch_window(scheduled, launching=False) or stop.is_set() or slot_held(db, scheduled):
                    raise SettingsError('TWITCH_SLOT_RESTART_CANCELLED')
        # Opening the writer can start RTMPS before the session row exists.
        args.publish_attempted = True
        try:
            writer = ProgramWriter(url if publishing else run_dir / 'program.flv', scene,
                                   publish=publishing, video_encoder=video_encoder)
        except Exception:
            raise SettingsError(f'PROGRAM_ENCODER_OPEN_FAILED ({video_encoder})') from None
        try:
            if twitch and writer.transport:
                from ravora.transport_history import transport_history
                stack.enter_context(transport_history(writer.transport, run_dir, pipeline.inbox.session))
        finally:
            # Close the muxer before the history takes its final sample, even on early exit.
            stack.callback(writer.close)
        if article_first:
            pipeline.series.news_writer_opened()
        if prep:
            prep.mark('encoder_open')
        if not broadcast:
            writer.bgm = bgm
        active_encoder = writer.video.codec_context.name
        print('Video encoder:', active_encoder, flush=True)
        if twitch:
            print('Publish destination: Twitch', flush=True)
        if broadcast:
            url = broadcast.resume_live(args.resume_live) if args.resume_live else broadcast.prepare()
            video_id = broadcast.state['broadcast']
            print('YouTube watch URL: https://www.youtube.com/watch?v=' + video_id, flush=True)
            if stop.is_set():
                return
            writer.start_publish(url)
        if writer.transport:
            program.transport = writer.transport
            def save_transport():
                (run_dir / 'transport.json').write_text(json.dumps(writer.transport.status(), indent=2) + '\n')
            stack.callback(save_transport)
        if broadcast:
            observations = program.observe('youtube', video_id, 'managed_youtube')
        elif destination == 'youtube' and s.youtube_video_id:
            observations = program.observe('youtube', s.youtube_video_id, 'configured_youtube_video')
        else:
            observations = program.observe(destination or 'local')
        if article_first or scheduled_idle is not None:
            pipeline.audience_size = observations.audience_size
        if scheduled:
            with store.connect() as db:
                if fresh:
                    bound = db.execute("""UPDATE twitch_slot_fresh_runs SET session=? WHERE attempt=?
                        AND scheduled_start=? AND result='starting' AND session IS NULL""",
                        (pipeline.inbox.session,attempt,scheduled.start))
                else:
                    table = 'twitch_slot_restarts' if restarting else 'twitch_schedule_runs'
                    bound = db.execute(f'UPDATE {table} SET session=? WHERE scheduled_start=? AND session IS NULL',
                                       (pipeline.inbox.session,scheduled.start))
                if bound.rowcount != 1:
                    raise SettingsError('TWITCH_SLOT_BINDING_FAILED')
        print('Studio session:', pipeline.inbox.session, flush=True)
        server.metrics.start(writer)
        stack.callback(server.metrics.close)
        operator_url = run_dir / 'operator.url'
        console_url = f'http://127.0.0.1:{server.server_port}/#{secret}'
        operator_url.write_text(console_url + '\n')
        stack.callback(operator_url.unlink, missing_ok=True)
        if args.operator_url_link:
            args.operator_url_link.symlink_to(operator_url)
            stack.callback(args.operator_url_link.unlink, missing_ok=True)
        print('Host console URL file:', operator_url, flush=True)
        if sys.stdout.isatty():
            print('Host console URL:', console_url, flush=True)
        stack.callback(program.stopped.set)
        stack.callback(pipeline.stop.set)
        startup = None
        chat_lookup = None
        chat = None
        live = False
        reused_stream = threading.Event()
        if broadcast:
            executor = stack.enter_context(ThreadPoolExecutor(max_workers=1, thread_name_prefix='youtube-start'))
            startup = (executor.submit(broadcast.wait_live, resume_only=True) if args.resume_live
                       else executor.submit(broadcast.wait_live))
            stack.callback(stop.set)
        elif twitch_chat:
            from ravora.twitch_chat import TwitchReader
            welcome = None
            if scheduled and not fresh:
                from ravora.twitch_welcome import ScheduledWelcome
                welcome = ScheduledWelcome(store, ROOT/'state/twitch', scheduled, pipeline.inbox.session, stop)

            recovery = None
            if scheduled and not restarting and not fresh:
                from ravora.twitch_playback_recovery import (
                    FIRST_RETRY_SECONDS, MAX_RETRY_SECONDS, RECHECK_SECONDS, PlaybackRecovery,
                )
                from ravora.twitch_schedule import slot_held

                def eligible(stream):
                    if stop.is_set() or time.time() + 75 >= scheduled.end:
                        return False
                    with store.connect() as db:
                        return not slot_held(db, scheduled) and db.execute("""
                            SELECT 1 FROM twitch_schedule_runs r JOIN studio_sessions s USING(session)
                            WHERE r.scheduled_start=? AND r.session=? AND r.result='claimed'
                              AND s.stopped IS NULL AND s.identity_conflict=0 AND s.stream_id=?
                              AND s.binding_source='twitch_helix'""",
                            (scheduled.start, pipeline.inbox.session, stream)).fetchone() is not None

                recovery = PlaybackRecovery(writer.transport, channel['user_id'], eligible)
                print(f'TWITCH_PLAYBACK_RECOVERY_ENABLED recheck_seconds={RECHECK_SECONDS} '
                      f'first_retry_seconds={FIRST_RETRY_SECONDS} max_retry_seconds={MAX_RETRY_SECONDS}', flush=True)

            opening_poll = time.monotonic()
            awaiting_live = getattr(scheduled, 'arm', None) == 'ja-19' and not (restarting or fresh)
            def record_audience(observed, status, stream_id=None, viewers=None, started=None):
                nonlocal awaiting_live
                if status == 'live':
                    awaiting_live = False
                if status=='live' and (stream_id in prior_streams or
                                       (scheduled and not restarting and previous_id and stream_id==previous_id)):
                    reused_stream.set()
                    stop.set()
                    if fresh:
                        with store.connect() as db:
                            db.execute('UPDATE studio_sessions SET identity_conflict=1 WHERE session=?',
                                       (pipeline.inbox.session,))
                    return
                evidence = writer.transport.status() if scheduled and writer.transport else None
                bound = observations.audience(observed,status,stream_id,viewers,started,transport=evidence)
                if welcome and not restarting and status == 'live':
                    welcome.on_live(stream_id)
                delay = recovery.observe(observed, status, stream_id, bound, evidence) if recovery and evidence else None
                if delay is None and awaiting_live and status == 'offline' and time.monotonic()-opening_poll < 60:
                    return 5
                return delay
            from ravora.twitch_audience import TwitchAudience
            account = {'user_id':channel['user_id'],'client_id':channel['client_id']} if scheduled or budgeted_start else {}
            stack.enter_context(TwitchAudience(ROOT/'state/twitch',record_audience,**account))
            reader = TwitchReader(pipeline.inbox, ROOT / 'state/twitch/oauth.json', on_removed=pipeline.check_removed,
                                  is_announcement=welcome.is_announcement if welcome else None,
                                  expected_user_id=account.get('user_id'), irc_token_path=ROOT/'state/twitch/irc-oauth.json')
            from ravora.twitch_intake import attach_intake
            from ravora.twitch_moderation import GeminiReview, ReviewWorker, suppress
            pipeline.inbox.twitch_moderation = suppress
            review_enabled = s.api_enabled and s.mode == 'cloud' and luna_policy is None
            luna_review = bool(luna_policy and luna_policy.public_interactions)
            if review_enabled:
                stack.enter_context(ReviewWorker(store, pipeline.inbox.session, s.gemini_model, GeminiReview(s)))
            elif luna_review:
                from ravora.llm.openai.moderation import LunaReviewWorker
                stack.enter_context(LunaReviewWorker(pipeline.bridge.controller.luna_live))
            attach_intake(program, reader)
            print(f'TWITCH_MODERATION_ENABLED local=1 gemini_review={int(review_enabled)} '
                  f'viewer_role_guard=1 luna_review={int(luna_review)}',
                  flush=True)
            pipeline.start(args.seconds, twitch_reader=reader)
        else:
            pipeline.start(args.seconds, wait_for_chat=True)
        start = time.monotonic()
        deadline = start + args.seconds if args.seconds is not None else float('inf')
        if scheduled or getattr(args, 'twitch_current_editorial_slot', False):
            deadline = min(deadline,start + max(0.0,editorial_window.end-time.time()))
        if ending and scheduled and scheduled.arm == 'ja-19' and article_first:
            ending.schedule_close(pipeline.series, deadline)
        max_lag = 0.0
        finish_event = False
        from ravora.ja_delivery import Watch
        delivery = Watch(writer.transport if twitch else None, scheduled, stop).start()
        try:
            while not stop.is_set():
                delivery.check()
                now = time.monotonic()
                if now >= deadline and (fresh or not scheduled or now >= deadline+DRAIN_SECONDS or not program.finish_slot_turn()):
                    break
                if startup and startup.done():
                    event = startup.result()
                    if event is None:
                        break
                    live = True
                    writer.bgm = bgm
                    observations.provider_event('live')
                    print('YouTube live confirmed:', video_id, flush=True)
                    program.chat_status = {'status':'waiting_for_chat'}
                    chat_lookup = executor.submit(broadcast.chat_id, event)
                    startup = None
                if chat_lookup and chat_lookup.done():
                    try:
                        chat = chat_lookup.result()
                    except YouTubeError as exc:
                        program.chat_status = {'status':'failed', 'code':str(exc)}
                        print('YouTube chat:', str(exc), flush=True)
                    if chat:
                        pipeline.s = replace(s, youtube_video_id='', youtube_chat_id=chat)
                        remaining_chat = None if args.seconds is None else max(1, deadline - time.monotonic())
                        pipeline.start(remaining_chat, access_token=api.access_token)
                    chat_lookup = None
                if reload_policy.is_set():
                    reload_policy.clear()
                    try:
                        program.restart_speech_policy()
                    except Exception:
                        print('SPEECH_POLICY_RELOAD_FAILED', flush=True)
                if opening and opening.write_next(writer):
                    # Keep the studio clock and chat observation, without pulling a speech turn.
                    stage = Stage()
                else:
                    stage, pcm = program.next_frame() if not broadcast or live else (Stage(), SILENCE)
                    if ending and ending.ended:
                        print('TWITCH_SLOT_ENDED_BY_RAY',flush=True)
                        break
                    scene.clip = program.clip
                    writer.write(stage, pcm)
                    if (prep and 'first_article_written' not in prep.timings and program.frame_signal
                            and getattr(pipeline.active_followup, 'article_url', '')):
                        prep.mark('first_article_written')
                program.encoded(stage)
                remaining = start + writer.frames / FPS - time.monotonic()
                max_lag = max(max_lag, -remaining)
                stop.wait(max(0, remaining))
            finish_event = live or not args.resume_live
            if broadcast and not live and not stop.is_set():
                raise YouTubeError('YOUTUBE_DURATION_ENDED_BEFORE_LIVE')
        finally:
            delivery.finish()
            playout_seconds = time.monotonic() - start
            stop.set()
            program.stopped.set()
            pipeline.stop.set()
            try:
                writer.close()
            finally:
                if broadcast:
                    executor.shutdown(wait=True)
                    # Only an operator stop or an explicit session deadline ends an owned event.
                    if finish_event and broadcast.finish() == 'complete':
                        observations.provider_event('ended')
        if reused_stream.is_set():
            raise SettingsError('TWITCH_PREVIOUS_STREAM_ID_REUSED')
        summary = program.status()
        summary.pop('stage')
        summary.pop('monitor_audio')
        summary.pop('monitor_offset_seconds')
        summary['elapsed_seconds'] = round(time.monotonic() - start, 3)
        summary['playout_seconds'] = round(playout_seconds, 3)
        summary['average_fps'] = round(writer.frames / max(playout_seconds, .001), 2)
        summary['video_encoder'] = active_encoder
        if opening:
            summary['ja_movies'] = opening.status
        summary['max_encoder_lag_ms'] = round(max_lag * 1000)
        if ending and ending.ended:
            summary['end_reason'] = 'RAY_TOPIC_COMPLETE'
        if prep:
            summary['slot_preparation_seconds'] = prep.timings.copy()
        summary['studio_session'] = pipeline.inbox.session
        summary['prefetch'] = args.prefetch
        summary['publish'] = publishing
        summary['publish_destination'] = destination
        summary['avatar_renderer'] = scene.avatar.renderer if scene.avatar else 'custom_scene'
        if scene.avatar:
            summary['avatar_name'] = server.avatar_manifest['name']
            summary['avatar_sha256'] = server.avatar_manifest['sha256']
        summary['avatar_frames_rendered'] = scene.avatar.rendered if scene.avatar else 0
        summary['reply_voice'] = getattr(bridge.controller.speech, 'voice', bridge.controller.s.voice) if s.mode == 'cloud' else 'flite-slt'
        if broadcast:
            summary['video_id'] = video_id
            summary['live_chat_id'] = chat
            summary['live_confirmed'] = live
    (run_dir / 'summary.json').write_text(json.dumps(summary, indent=2) + '\n')
    print(json.dumps(summary), flush=True)


def start_fresh(slot, original, cause, stop):
    main(['--mode','cloud','--publish-twitch','--host-language',slot.language,'--until-stopped',
          '--prefetch','--port','0'], scheduled=slot, operator_stop=stop, fresh_source=(original,cause))


def main(argv=None, *, scheduled=None, operator_stop=None, fresh_source=None, slot_preparation=None):
    previous_mask = os.umask(0o077)
    try:
        return _main(argv, scheduled=scheduled, operator_stop=operator_stop, fresh_source=fresh_source,
                     slot_preparation=slot_preparation)
    finally:
        os.umask(previous_mask)


def _main(argv, *, scheduled, operator_stop, fresh_source, slot_preparation):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=('offline', 'cloud'), default='offline')
    parser.add_argument('--env', type=Path, default=default_env_file())
    parser.add_argument('--program-config', '--config', type=Path, help='Program configuration for this invocation')
    duration = parser.add_mutually_exclusive_group()
    duration.add_argument('--seconds', type=int, default=180)
    duration.add_argument('--until-stopped', dest='seconds', action='store_const', const=None,
                          help='Publish until explicitly stopped, without a session timer')
    parser.add_argument('--operator-url-link', type=Path, help=argparse.SUPPRESS)
    parser.add_argument('--port', type=int, default=8790)
    parser.add_argument('--dell-mic', action='store_true', help='Control the configured Dell microphone from the host console')
    parser.add_argument('--prefetch', action=argparse.BooleanOptionalAction, default=False,
                        help='Prepare one queued viewer reply during Ray playback')
    parser.add_argument('--host-only', action='store_true', help='Record the conversation locally without YouTube or sample chat')
    parser.add_argument('--host-language', choices=('ja','en','auto'), help='Initial conversation language (auto detects microphone input)')
    parser.add_argument('--check', action='store_true', help='Check configuration without connecting or opening an encoder')
    parser.add_argument('--publish', action='store_true', help='Send the program to the configured YouTube RTMPS ingest')
    parser.add_argument('--publish-twitch', action='store_true', help='Send the program to Twitch using TWITCH_STREAM_KEY')
    parser.add_argument('--twitch-scheduled-budget', action='store_true',
                        help='Start a separate, finite Twitch broadcast under the shared scheduled budget')
    parser.add_argument('--twitch-current-editorial-slot', action='store_true',
                        help='Use the active timetable window and its topic history for a separate budgeted broadcast')
    parser.add_argument('--restart-twitch-session', help='Resume a stopped scheduled Twitch session for the remainder of its slot')
    parser.add_argument('--auto-broadcast', action='store_true', help='Create or resume a Ray broadcast, then go live over RTMPS')
    parser.add_argument('--resume-live', metavar='VIDEO_ID',
                        help='Reattach only to this already-live managed event, preserving its visibility')
    parser.add_argument('--authorize-youtube', action='store_true', help='Authorize the Ray channel on loopback port 8791')
    parser.add_argument('--privacy', choices=('unlisted', 'private', 'public'), help='Managed broadcast visibility (default: unlisted)')
    parser.add_argument('--title', help='Override the configured title for a new managed broadcast')
    parser.add_argument('--scene-dir', type=Path)
    args = parser.parse_args(argv)
    args.slot_preparation = slot_preparation
    args.fresh_source = fresh_source
    if args.twitch_scheduled_budget and (scheduled or args.restart_twitch_session or not args.publish_twitch
            or args.mode != 'cloud' or args.seconds is None or args.host_language not in ('en','ja')):
        parser.error('--twitch-scheduled-budget requires a separate timed cloud Twitch broadcast with an explicit language')
    if args.twitch_current_editorial_slot and not args.twitch_scheduled_budget:
        parser.error('--twitch-current-editorial-slot requires --twitch-scheduled-budget')
    if args.restart_twitch_session and (args.mode != 'cloud' or not args.publish_twitch
            or args.check or args.authorize_youtube or args.auto_broadcast or args.publish or args.host_only):
        parser.error('--restart-twitch-session requires a cloud Twitch broadcast')
    if args.publish_twitch and (args.publish or args.auto_broadcast or args.authorize_youtube):
        parser.error('--publish-twitch cannot be combined with YouTube publishing or authorization')
    if args.resume_live is not None and (not args.resume_live or not args.auto_broadcast or not args.privacy or args.title):
        parser.error('--resume-live requires --auto-broadcast and the current --privacy, without --title')
    if (args.seconds is not None and not 1 <= args.seconds <= 86400) or not 0 <= args.port <= 65535:
        parser.error('invalid duration or port')
    if args.seconds is None and not (args.auto_broadcast or args.publish or args.publish_twitch):
        parser.error('--until-stopped requires publishing')
    if args.authorize_youtube and (args.publish or args.auto_broadcast or args.check or args.host_only):
        parser.error('--authorize-youtube runs separately from checking or publishing')
    if args.restart_twitch_session and scheduled is None:
        from ravora.twitch_schedule import slot_at
        from ravora.twitch_fresh import WAIT_CODES, recover
        from ravora.luna_program import schedule_store
        slot = slot_at(time.time())
        stopping = operator_stop if operator_stop is not None else threading.Event()
        try:
            return execute(args, scheduled, stopping)
        except SystemExit as exc:
            if slot is None or slot_at(time.time()) != slot or str(exc) not in WAIT_CODES or stopping.is_set():
                raise
            return recover(schedule_store(ROOT,slot,ROOT/'state/conversation.sqlite3'),ROOT/'state/twitch',
                           slot,args.restart_twitch_session,str(exc),stopping,start_fresh)
    return execute(args, scheduled, operator_stop)


def execute(args, scheduled, operator_stop):
    if not scheduled or args.restart_twitch_session or args.fresh_source:
        return execute_once(args, scheduled, operator_stop)
    from ravora.database import Database
    from ravora.twitch_schedule import slot_held
    from ravora.twitch_schedule_api import retryable_start
    stop = operator_stop if operator_stop is not None else threading.Event()
    database = Database.existing(ROOT/'state/conversation.sqlite3', readonly=False)
    delay = 60
    args.prestart_retry = False
    args.publish_attempted = False
    while True:
        if stop.is_set() or not in_launch_window(scheduled, launching=not args.prestart_retry, preparation=getattr(args, 'slot_preparation', None)):
            sys.exit('TWITCH_SLOT_EXPIRED')
        with database.connect() as db:
            if slot_held(db, scheduled):
                sys.exit('TWITCH_SLOT_RESTART_CANCELLED')
            if args.prestart_retry and not db.execute(
                """SELECT 1 FROM twitch_schedule_runs WHERE scheduled_start=? AND arm=?
                   AND result='claimed' AND session IS NULL AND finished_at IS NULL""",
                (scheduled.start, scheduled.arm),
            ).fetchone():
                sys.exit('TWITCH_SLOT_PRESTART_CLAIM_LOST')
        try:
            return execute_once(args, scheduled, stop)
        except SystemExit as exc:
            if args.publish_attempted or not retryable_start(str(exc)):
                raise
            remaining = scheduled.end - time.time()
            if stop.is_set() or remaining <= 0:
                raise
            with database.connect() as db:
                if not db.execute(
                    """UPDATE twitch_schedule_runs SET reason=? WHERE scheduled_start=? AND arm=?
                       AND result='claimed' AND session IS NULL AND finished_at IS NULL""",
                    (str(exc), scheduled.start, scheduled.arm),
                ).rowcount:
                    sys.exit('TWITCH_SLOT_PRESTART_CLAIM_LOST')
            logging.getLogger(__name__).warning(
                'TWITCH_SLOT_PRESTART_RETRY slot=%s reason=%s delay_seconds=%d',
                scheduled.start_jst, exc, min(delay, int(remaining)))
            if stop.wait(min(delay, remaining)):
                sys.exit('TWITCH_SLOT_RESTART_CANCELLED')
            args.prestart_retry = True
            delay = min(300, delay * 2)


def execute_once(args, scheduled, operator_stop):
    try:
        if operator_stop is not None:
            run(args,scheduled=scheduled,operator_stop=operator_stop)
        elif scheduled is None:
            run(args)
        else:
            run(args, scheduled=scheduled)
    except (SettingsError, TwitchError, ModuleNotFoundError) as exc:
        sys.exit(str(exc))
    except ValueError as exc:
        code = str(exc)
        sys.exit(code if code.isupper() and len(code) < 100 else 'PROGRAM_CONFIGURATION_FAILED')
    except YouTubeError as exc:
        sys.exit(str(exc))
    except RuntimeError:
        sys.exit('PROGRAM_FAILED')
    except Exception as exc:
        if args.restart_twitch_session or args.fresh_source or scheduled and not args.publish_attempted:
            from ravora.twitch_schedule_api import transient_read
            if transient_read(exc):
                sys.exit('TWITCH_NETWORK_UNAVAILABLE')
        sys.exit('PROGRAM_IO_FAILED')


if __name__ == '__main__':
    logging.basicConfig(format='%(message)s')
    logging.getLogger('ravora.youtube').setLevel(logging.INFO)
    logging.getLogger('ravora.twitch_chat').setLevel(logging.INFO)
    main()
