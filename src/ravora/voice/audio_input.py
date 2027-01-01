"""入力フレームの受付、音声認識と反応の開始、音声入力の終了。"""

import asyncio
import sys
from array import array
from types import SimpleNamespace

from ravora import voice_db_trace, voice_movie, voice_trace
from ravora.edge_grpc import EdgeError
from ravora.voice.capture import SpeechOnset
from ravora.voice_resume import ReplyMonitor


def dispatch_recognition(session, key, seconds):
    engine = session.recognizer
    provider = engine.provider if engine else 'local_cpu' if session.mic_trial else 'cloud_speech_grpc'
    model = 'faster-whisper-base' if session.mic_trial and not engine else session.recognition_model
    session.records.prepare_audio(key, SimpleNamespace(duration=seconds), session.s, provider, model)
    if session.mock:
        return True
    if engine and engine.local:
        return session.records.dispatch_local(key, session.s, streaming=True)
    return session.records.dispatch(key, session.s)


async def start_stt(session, key, input_id, language, initial=b''):
    session.phase = 'listening'
    session.reflex = (
        SpeechOnset(session.s.handsfree_onset_dbfs)
        if language == 'ja-JP' and not session.listening_face
        else None
    )
    if initial and session.reflex and session.reflex.feed(initial, visual=True) is not None:
        # SpeechOnset.feed の連続4フレーム検出直後。RPC・台帳準備を待たせない。
        session.reflex = None
        await session.send({'kind': 'listen_onset', 'input_id': input_id})
        if not session.input_current(key):
            return
    elif initial and session.reflex:
        # 同じ先頭サンプルを STT 送信キューで二重に数えない。
        session.reflex = SpeechOnset(session.s.handsfree_onset_dbfs)
    # Reserve the maximum duration before an open-ended microphone RPC.
    # Actual transmitted duration is separately retained in diagnostics, never refunded.
    with voice_trace.bind(session.flow), voice_db_trace.stage(4):
        dispatched = session._dispatch_recognition(key, session.max_input_seconds)
        if not dispatched:
            code = session.records.info(key)['code']
        elif session.mock:
            session.records.state(key, 'simulated')
    if not dispatched:
        session.phase = 'failed'
        session.audio_end = True
        session.evaluate('end', code)
        if session.flow:
            session.flow.mark('held')
        session.evaluate('update', outcome='held', error=code)
        await session.send({'kind': 'error', 'input_id': input_id, 'code': code})
        return
    if (
        not session.mock
        and session.luna
        and language == 'ja-JP'
        and getattr(session.store, 'console_allowance', None)
    ):
        session.luna.preconnect()
    with voice_trace.bind(session.flow):
        if not session.s.voice_cohost_preview:
            session._start_reactions(key, language)
        session.task = asyncio.create_task(session.audio_run(key, language))
    await session.send({'kind': 'listening', 'input_id': input_id})


def start_reactions(session, key, language):
    if session.s.early_reaction_enabled:
        session.early = session.make_reactions(key, session.input_id)
        session.early.japanese_voice = language == 'ja-JP' and (
            not session.mock or session.listening_face is not None
        )
        session.early.short_face = bool(
            session.listening_face
            and session.listening_face.mode in ('early', 'preview')
            and session.s.early_reaction_max_requests == 2
        )
        # 本人用の会話では意味記憶がオフでもJEVで表情を判定する。
        # 接続のみ準備。本文の送信は発話ごとの予約・入力確認を通った時だけ。
        if (
            session.endpoint
            and session.endpoint.owner_pause
            and session.s.jev_key
            and session.s.api_enabled
            and session.s.stt_api_enabled
        ):
            if session.jev_link is None:
                from ravora.providers import JevFinalConnection

                session.jev_link = JevFinalConnection(session.s, persistent=True)
            session.early.warm_final_connection(session.jev_link)
        else:
            session.early.warm_final_connection()


async def finish_capture(session, input_id, reason):
    key = session.key
    await session.end_audio(input_id, reason=reason)
    if session.input_current(key):
        await session.send(
            {
                'kind': 'capture_ended',
                'input_id': input_id,
                'reason': reason,
                'monitor': bool(session.monitor),
                'duplex': session.duplex,
            }
        )


async def audio_chunk(session, input_id, data):
    if session.mic_muted:
        return
    # 音声デバイスを開き直さずに入力IDだけを交代する。遅延した別録音の
    # パケットは引き継がない。
    if session.input_source == 'windows' and input_id == session.capture_id:
        input_id = session.input_id
    # Windows may have PCM in flight when the server seals an automatic input.
    if (
        session.input_source == 'windows'
        and session.endpoint
        and session.audio_end
        and input_id == session.input_id
    ):
        await session.monitor_audio(data)
        return
    if session.phase == 'armed':
        if session.input_source != 'windows' or input_id != session.input_id:
            raise EdgeError('MIC_SOURCE_MISMATCH')
        if not data or len(data) > 6400 or len(data) % 2:
            raise EdgeError('INPUT_AUDIO_LIMIT')
        data = session.onset.feed(data)
        if data is None:
            return
        session.onset = None
        await session.start_stt(session.key, input_id, session.input_language, initial=data)
        if session.phase != 'listening':
            return
        while len(data) > 3200:
            session.accept_pcm(input_id, data[:3200], source='windows')
            data = data[3200:]
    limit = session.max_input_seconds * 32000
    if session.endpoint and 0 < len(data) <= 6400 and len(data) % 2 == 0:
        data = data[: limit - session.audio_size]
    if (
        session.input_source == 'windows'
        and input_id == session.input_id
        and session.phase == 'listening'
        and not session.audio_end
        and 0 < len(data) <= 6400
        and not len(data) % 2
    ):
        # 初回も描画中にマイクは動いている。WebSocketに溜まった音を
        # 一度に流し込まず、認識側が次の枠を空けるまで受信に制動をかける。
        key, queue = session.key, session.queue
        await queue.wait_for_space(data)
        if session.mic_muted or session.queue is not queue or not session.input_current(key):
            return
        if session.endpoint and session.audio_end:
            await session.monitor_audio(data)
            return
    session.accept_pcm(input_id, data, source='windows')
    if session.endpoint:
        reason = session.endpoint.end_reason(session.audio_size / 32, draft=session.active_draft)
        if reason or session.audio_size == limit:
            await session.finish_capture(input_id, reason or 'duration_limit')


def accept_pcm(session, input_id, data, *, source, captured_ms=None):
    if source != session.input_source:
        raise EdgeError('MIC_SOURCE_MISMATCH')
    if input_id != session.input_id or session.phase != 'listening' or session.audio_end:
        raise EdgeError('STALE_MIC_AUDIO')
    if (
        not data
        or len(data) % 2
        or len(data) > 6400
        or session.audio_size + len(data) > session.max_input_seconds * 32000
    ):
        raise EdgeError('INPUT_AUDIO_LIMIT')
    try:
        session.queue.put_nowait(data)
    except asyncio.QueueFull:
        raise EdgeError('INPUT_BACKPRESSURE_LIMIT') from None
    samples = array('h')
    samples.frombytes(data)
    if sys.byteorder != 'little':
        samples.byteswap()
    power = sum(x * x for x in samples)
    session.power += power
    session.audio_size += len(data)
    session.hash.update(data)
    if session.endpoint:
        session.endpoint.observe_samples(session.audio_size / 32, samples, power)
    session.evaluate('pcm', data, captured_ms=captured_ms)
    voice_movie.capture(session, data, source, captured_ms)
    if session.flow:
        voiced = session.endpoint.last_loud_ms if session.endpoint else None
        if session.endpoint is None:
            # 手動で終わる経路にも観測用の音量判定を付ける。入力の終了条件には使わない。
            for end in range(len(samples), 0, -320):
                window = samples[max(0, end - 320) : end]
                if sum(x * x for x in window) >= len(window) * 32768**2 * 10 ** (-42 / 10):
                    voiced = (session.audio_size / 2 - len(samples) + end) / 16
                    break
        session.flow.packet(
            session.audio_size / 32,
            len(data) / 32,
            session.queue.pending.qsize(),
            voiced,
            captured_ms,
            manual=session.endpoint is None,
        )
    if session.listening_face:
        detector = session.endpoint.quiet_speech if session.endpoint else None
        speech = detector.probability if detector and detector.model else None
        session.listening_face.feed(samples, speech_probability=speech)


async def end_audio(session, input_id, *, reason='client_end'):
    if session.mic_muted:
        return
    if session.monitor and input_id == session.input_id and reason == 'client_end':
        if session.monitor.continuation:
            await session.cancel('DEVELOPER_CANCELLED')
        else:
            await session.stop_monitor()
        return
    if (
        (session.input_source == 'dell' or session.endpoint)
        and input_id == session.input_id
        and session.audio_end
    ):
        return
    if input_id != session.input_id or session.phase != 'listening' or session.audio_end:
        raise EdgeError('STALE_MIC_END')
    if session.input_source == 'dell':
        session.flush_capture(input_id)
    session.audio_end = True
    session.end_reason = reason
    if session.flow:
        if session.endpoint and session.endpoint.flow and session.endpoint.last_loud_ms:
            position = session.endpoint.last_loud_ms
            code = {
                'monitored_silence': 1,
                'owner_silence': 2,
                'transcript_silence': 3,
                'local_silence': 4,
                'client_end': 5,
                'duration_limit': 6,
            }.get(reason, 0)
            session.flow.mark('endpoint', position, session.audio_size / 32 - position, code)
        rows = getattr(session.evaluation, 'rows', None)
        if session.endpoint and (session.endpoint.owner_pause or session.endpoint.owner_resume):
            mode = {
                'owner_silence': 1,
                'monitored_silence': 2,
                'client_end': 3,
                'duration_limit': 4,
            }.get(reason, 0)
            session.flow.mark('turn_end', session.audio_size / 32, mode, session.endpoint.handoff_ms or 0)
        session.flow.stop(
            session.audio_size / 32, rows.get(session.key) if isinstance(rows, dict) else None
        )
    audio = session.evaluate('end', reason)
    rms = (session.power / max(1, session.audio_size // 2)) ** 0.5 / 32768
    if session.audio_size < 6400 or rms < session.s.stt_min_rms:
        if session.end_mode == 'handsfree' and reason in ('duration_limit', 'client_end'):
            session.wait_for_quiet = True
        await session.cancel('NO_SPEECH')
        return
    try:
        session.queue.put_nowait(None)
    except asyncio.QueueFull:
        raise EdgeError('INPUT_BACKPRESSURE_LIMIT') from None
    session.phase = 'transcribing'
    if session.listening_face:
        session.listening_face.seal()
    owner_ser = getattr(getattr(session, 'store', None), 'owner_ser', None)
    if (
        (session.analyzer or owner_ser)
        and audio
        and session.input_language == 'ja-JP'
        and not session.mock
        and session.evaluation.rows[session.key]['pcm_sha256'] == session.hash.hexdigest()
    ):
        if session.analyzer:
            session.review_input = (session.analyzer.start(audio), audio)
        elif session.session_memory:
            # モデルへの送信や本人の学習用キューとは独立。発話をまたいで流用しない。
            session.owner_ser_input = (session.key, owner_ser.start(audio))
    if (
        session.s.voice_resume
        and session.endpoint
        and session.input_language == 'ja-JP'
        and reason not in ('client_end', 'duration_limit')
    ):
        session.monitor = ReplyMonitor(session.s.handsfree_onset_dbfs)
    else:
        await session.stop_capture()
