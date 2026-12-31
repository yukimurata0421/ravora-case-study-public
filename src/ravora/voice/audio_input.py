"""Accept PCM, start recognition and finish the active voice input."""

import asyncio
from array import array
from types import SimpleNamespace

from ravora import voice_movie
from ravora.edge_grpc import EdgeError
from ravora.voice.capture import SpeechOnset
from ravora.voice_resume import ReplyMonitor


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
    trial = session.mic_trial
    session.records.prepare_audio(
        key,
        SimpleNamespace(duration=session.max_input_seconds),
        session.s,
        'local_cpu' if trial else 'cloud_speech_grpc',
        'faster-whisper-base' if trial else session.s.voice_stt_model,
    )
    if not session.mock and not session.records.dispatch(key, session.s):
        code = session.records.info(key)['code']
        session.phase = 'failed'
        session.audio_end = True
        session.evaluate('end', code)
        session.evaluate('update', outcome='held', error=code)
        await session.send({'kind': 'error', 'input_id': input_id, 'code': code})
        return
    if session.mock:
        session.records.state(key, 'simulated')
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
    session.accept_pcm(input_id, data, source='windows')
    if session.endpoint:
        reason = session.endpoint.end_reason(session.audio_size / 32)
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
    samples = array('h')
    samples.frombytes(data)
    if __import__('sys').byteorder != 'little':
        samples.byteswap()
    power = sum(x * x for x in samples)
    session.power += power
    session.audio_size += len(data)
    session.hash.update(data)
    if session.endpoint:
        session.endpoint.observe_samples(session.audio_size / 32, samples, power)
    try:
        session.queue.put_nowait(data)
    except asyncio.QueueFull:
        raise EdgeError('INPUT_BACKPRESSURE_LIMIT') from None
    session.evaluate('pcm', data, captured_ms=captured_ms)
    if getattr(session, 'flow', None):
        session.flow.mark('mic', session.audio_size / 32, len(data), at=captured_ms)
        voice_movie.capture(session, data, source, captured_ms)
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
    audio = session.evaluate('end', reason)
    if getattr(session, 'flow', None):
        session.flow.stop(session.audio_size / 32, session.evaluation.rows.get(session.key))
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
    if (
        session.analyzer
        and audio
        and session.input_language == 'ja-JP'
        and not session.mock
        and session.evaluation.rows[session.key]['pcm_sha256'] == session.hash.hexdigest()
    ):
        session.review_input = (session.analyzer.start(audio), audio)
    if (
        session.s.voice_resume
        and session.endpoint
        and session.input_language == 'ja-JP'
        and reason not in ('client_end', 'duration_limit')
    ):
        session.monitor = ReplyMonitor(session.s.handsfree_onset_dbfs)
    else:
        await session.stop_capture()
