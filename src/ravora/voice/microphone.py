"""マイクの取得と終了、再生中の割り込み監視。取得の世代と権限はセッション側で確認する。"""

import asyncio
import time
import uuid

from ravora.edge_grpc import EdgeError
from ravora.voice.errors import error_code


async def stop_capture(session):
    task = session.capture_task
    if task is None or task is asyncio.current_task():
        return
    session.capture_task = None
    if not task.done():
        task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def stop_monitor(session):
    watch, session.monitor = session.monitor, None
    if watch:
        watch.clear.set()
        await session.stop_capture()
        await session.send({'kind': 'monitor_ended', 'input_id': session.input_id})


def playout_started(session, token):
    """音声を送った時点では早い。再生開始通知のある同じ返答だけを対象にする。"""
    if (
        session.monitor
        and session.duplex
        and session.incremental_voice
        and token == session.token
        and session.current(token)
        and not session.monitor.continuation
    ):
        session.monitor.playing = True


async def monitor_audio(session, data):
    """自動終話後の音声は、再発声が確定するまで端末内にだけ保持する。"""
    watch = session.monitor
    if not watch or not session.input_current(session.key) or session.mic_muted:
        return
    if not data or len(data) > 6400 or len(data) % 2:
        raise EdgeError('INPUT_AUDIO_LIMIT')
    was_pending = bool(watch.continuation)
    watch.feed(data)
    if not watch.continuation:
        if watch.position >= 60000:
            await session.stop_monitor()
        return
    if not was_pending and watch.playing:
        decoder = getattr(session.recognizer, 'reply_probe', None)
        if callable(decoder) and session.recognizer.local:
            watch.check_reply(decoder)
            await session.send(
                {
                    'kind': 'speech_check',
                    'input_id': session.input_id,
                    'token': session.token,
                    'pending': True,
                }
            )
    if watch.probe:
        result = await watch.probe.decide(watch.continuation)
        if session.monitor is not watch or session.mic_muted or result is None:
            return
        quiet_only = getattr(watch.probe, 'quiet_only', False) is True
        watch.resolve(result)
        if result:
            if not quiet_only:
                session.evaluate('event', {'kind': 'backchannel', 'offset_ms': watch.position})
            await session.send(
                {
                    'kind': 'speech_check',
                    'input_id': session.input_id,
                    'token': session.token,
                    'pending': False,
                }
            )
            return
        was_pending = False
    if not was_pending:
        if session.active_draft:
            session.active_draft.lead.resumed()
            session.active_draft.discard()
        session.stop_listening_face()
        if session.early:
            session.early.stop()
        session.evaluate('event', {'kind': 'voice_resumed', 'offset_ms': watch.position})
    # 前半の確定が遅れても、追加の入力1回分まで音声を受け続ける。
    # 未確定の前半に答えたり、末尾だけに答えたりしない。
    if len(watch.continuation) > session.max_input_seconds * 32000:
        await session.cancel('INPUT_AUDIO_LIMIT')
        return
    if not session.recognized:
        return
    previous, prefix = session.key, session.recognized
    buffered_end_ms = time.monotonic() * 1000
    next_id = uuid.uuid4().hex
    # 返事を聞いた後の声は新しい発話。再生前の話し直しだけ前半と結合する。
    heard = await session._stop_reply(watch, next_id)
    if session.key != previous or session.closed or session.mic_muted:
        return
    if heard:
        prefix = ''
    await session.cancel('VOICE_RESUMED', keep_capture=True)
    if session.closed or session.mic_muted:
        return
    buffered = bytes(watch.continuation)
    key = session._prepare_audio(next_id, prefix=prefix, previous=previous, buffered_bytes=len(buffered))
    await session.start_stt(key, next_id, session.input_language, initial=buffered)
    if not session.input_current(key):
        return
    for pos in range(0, len(buffered), 3200):
        chunk = buffered[pos : pos + 3200]
        # 認識待ちの音声は最後に届いた時刻から逆算し、待った時間も評価に含める。
        captured = buffered_end_ms - (len(buffered) - pos - len(chunk)) / 32
        session.accept_pcm(next_id, chunk, source=session.input_source, captured_ms=captured)
    if session.audio_size == session.max_input_seconds * 32000:
        await session.finish_capture(next_id, 'duration_limit')


def flush_capture(session, input_id):
    # Only the incomplete final sample, if any, is discarded at release.
    size = len(session.capture_pending) & ~1
    if size:
        session.accept_pcm(input_id, bytes(session.capture_pending[:size]), source='dell')
        del session.capture_pending[:size]


async def capture_dell(session, key, input_id, language, device, *, open_device):
    # The WebSocket remains responsive while the device opens. Reserve STT only after PCM arrives.
    chunk_bytes = session.s.voice_input_chunk_ms * 32
    limit = session.max_input_seconds * 32000
    loop = asyncio.get_running_loop()
    reason = 'duration_limit'
    try:
        async with open_device(device) as stream:
            first = await asyncio.wait_for(stream.readexactly(min(640, chunk_bytes)), 2)
            if session.onset:
                session.phase = 'armed'
                await session.send({'kind': 'armed', 'input_id': input_id})
                buffered = session.onset.feed(first)
                while buffered is None:
                    buffered = session.onset.feed(await asyncio.wait_for(stream.readexactly(640), 2))
                first = buffered
                session.onset.observe(session.flow)
                session.onset = None
            await session.start_stt(key, input_id, language, initial=first)
            if not session.input_current(key):
                return
            session.capture_pending.extend(first)
            while len(session.capture_pending) >= chunk_bytes:
                session.accept_pcm(input_id, bytes(session.capture_pending[:chunk_bytes]), source='dell')
                del session.capture_pending[:chunk_bytes]
            deadline = loop.time() + session.max_input_seconds
            while session.input_current(key):
                if session.audio_end:
                    if not session.monitor:
                        break
                    block = await asyncio.wait_for(stream.readexactly(640), 2)
                    await session.monitor_audio(block)
                    if key != session.key:
                        key, input_id = session.key, session.input_id
                        deadline = loop.time() + session.max_input_seconds
                    continue
                if session.audio_size == limit:
                    break
                size = min(chunk_bytes, limit - session.audio_size) - len(session.capture_pending)
                if not size:
                    session.flush_capture(input_id)
                    if session.endpoint:
                        detected = session.endpoint.end_reason(
                            session.audio_size / 32, draft=session.active_draft
                        )
                        if detected:
                            await session.finish_capture(input_id, detected)
                    continue
                if loop.time() >= deadline:
                    break
                try:
                    async with asyncio.timeout_at(min(deadline, loop.time() + 2)):
                        data = await stream.read(size)
                except TimeoutError:
                    if loop.time() >= deadline:
                        break
                    raise
                if not data:
                    raise EdgeError('DELL_MIC_UNAVAILABLE')
                session.capture_pending.extend(data)
        if session.input_current(key) and not session.audio_end:
            await session.finish_capture(input_id, reason)
    except Exception as exc:
        if session.input_current(session.key) and session.capture_task is asyncio.current_task():
            code = (
                'DELL_MIC_UNAVAILABLE'
                if isinstance(exc, (TimeoutError, EOFError, OSError))
                else error_code(exc)
            )
            await session.cancel(code)
    finally:
        session.capture_pending.clear()
