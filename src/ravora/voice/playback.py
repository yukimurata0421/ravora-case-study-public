"""完走した返答と割り込みで停止した返答を区別し、再生を確認した範囲だけを記録する。"""

import asyncio
import time


def stopping_playout(session, token):
    pending = session.cut_confirmation
    return bool(
        pending
        and not pending[2].done()
        and not session.closed
        and not session.mic_muted
        and session.token == token == pending[0]
        and session.playout is not None
    )


def stopped_playout(session, token, next_id, frames, fade):
    """停止を依頼した旧ターンと再開IDの組だけ、一度だけ受理する。"""
    pending = session.cut_confirmation
    if not session.stopping_playout(token) or pending[1] != next_id:
        return False
    heard = session.playout.heard(frames, fade, session.expected_frames)
    pending[2].set_result(heard)
    return heard is not None


async def stop_reply(session, watch, next_id):
    """Dellマイクの再開時だけ、別タスクで受信するブラウザの停止位置を待つ。"""
    token, key = session.token, session.key
    message = dict(kind='resumed', input_id=session.input_id, next_id=next_id, offset_ms=watch.position)
    wait = None
    if session.session_memory and session.playout and token and session.playout.sent:
        wait = asyncio.get_running_loop().create_future()
        session.cut_confirmation = (token, next_id, wait)
        message['stop_token'] = token
    session.cancelled.set()
    session.fence.cancel()
    try:
        await session.send(message)
        if not wait:
            return False
        if session.task and not session.task.done():
            session.task.cancel()
            await asyncio.gather(session.task, return_exceptions=True)
        try:
            heard = await asyncio.wait_for(wait, 0.4)
        except TimeoutError:
            return False
        if (
            not heard
            or session.closed
            or session.mic_muted
            or session.key != key
            or session.monitor is not watch
            or session.token != token
            or not session.source_current(token['turn_id'])
        ):
            return False
        path = session.output / (token['turn_id'] + '-0.wav')
        if not session._remember_playout(token, voice_cut=(heard, key, path)):
            return False
        session.inbox.finish(session.receipt, 'played')
        session.phase = 'played'
        session.recent_questions.clear()
        session.memory.wake()
        session.evaluate(
            'update',
            outcome='played',
            error=None,
            reply=heard.text,
            backend=heard.metrics,
            interrupted_playback=bool(heard.metrics['interrupted_playback']),
            played_server_ms=time.monotonic() * 1000,
        )
        if session.flow:
            # played は終端イベント。中断フラグも同時に記録する。
            session.flow.mark('played', heard.frames, heard.metrics['interrupted_playback'])
        await session.send(
            dict(
                kind='playout_saved',
                input_id=next_id,
                token=token,
                question=session.recognized,
                reply=heard.text,
                partial=bool(heard.metrics['interrupted_playback']),
            )
        )
        return True
    finally:
        session.cut_confirmation = None


def remember_playout(session, token, *, voice_cut=None):
    return session.store.played(
        token['turn_id'],
        scope=session.s.mode,
        memory_enabled=session.s.memory_enabled,
        memory_ttl_days=session.s.memory_ttl_days,
        memory_capacity=session.s.memory_queue_size,
        memory_policy=session.memory.policy,
        memory_model=session.memory.model,
        memory_min_confidence=session.s.memory_min_confidence,
        relationship_enabled=session.s.memory_enabled and session.s.relationship_enabled,
        developer_id=session.s.developer_id,
        remember_tastes=bool(session.character),
        unspoken_hooks=session.character.hooks_for(session.key)
        if session.character and not voice_cut
        else None,
        **({'voice_cut': voice_cut} if voice_cut else {}),
    )


def confirm(session, token, frames):
    """呼出元の入力世代、発話、フレーム数、参照権限を保存直前にも確認する。"""
    if session.monitor and session.monitor.continuation:
        return False
    if (
        session.phase != 'generated'
        or not session.current(token)
        or type(frames) is not int
        or frames != session.expected_frames
        or not session.source_current(token['turn_id'])
    ):
        return False
    session.store.chunk_claimed(token['turn_id'], 0)
    accepted = session._remember_playout(token)
    if accepted:
        session.playout = None
        if not session.initiative:
            if session.generated_asked is None:
                session.recent_questions.clear()
            else:
                session.recent_questions.append(session.generated_asked)
        session.inbox.finish(session.receipt, 'played')
        session.phase = 'played'
        session.monitor = None
        if session.capture_task and not session.capture_task.done():
            session.capture_task.cancel()
        session.stop_listening_face()
        session.evaluate('update', outcome='played', played_server_ms=time.monotonic() * 1000)
        if session.flow:
            session.flow.mark('played', frames)
        if session.review_input:
            job, audio = session.review_input
            session.review_input = None
            session.analyzer.review.played(job, session.evaluation.rows[session.key]['transcript'], audio)
        if session.early is not None:
            session.early.stop()
        if session.s.memory_enabled:
            session.memory.wake()
        if session.character:
            turn = token['turn_id']
            exchange = (
                session.store.followup_exchange(turn, session.viewer, session.s.mode)
                if session.s.character_initiative_enabled and not session.initiative
                else None
            )
            session.character.played(
                session.key, turn, session.viewer, exchange, initiative=session.initiative
            )
            if not session.initiative:
                session.memory.offer_character(token['turn_id'])
    return accepted
