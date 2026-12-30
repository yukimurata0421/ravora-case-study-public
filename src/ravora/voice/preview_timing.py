"""Decide when a partial transcript can support a segment or a voice preview."""

import re

from ravora.host_pipeline import asks_for_reply, turn_cue
from ravora.voice.intent import _CONTINUING, _INVITE, _THINKING


def can_finish_segment(endpoint, end_ms, draft_text):
    """長尺の分割認識で、末尾の無音待ちと最後のSTT区間の確定を重ねられるか。

    入力停止・発話許可には使わない。呼出側は入力を継続し、再発声時は
    保持した末尾を次の認識区間へ渡し、全文を再照合する必要がある。
    """
    # 短い言い直しは先読みができても認識を分割しない。再訂正も同じ入力へ送る。
    if endpoint.prefix and (endpoint.last_loud_ms or 0) < 8000:
        return False
    # Long complete requests already have a draft and a stable transcript
    # window. Closing only the first RPC does not end capture.
    minimum_quiet = (
        400
        if endpoint.last_loud_ms and endpoint.last_loud_ms >= 8000 and len(endpoint.interim) >= 100
        else 550
    )
    if (
        not endpoint.pause
        or endpoint.quiet_speech.burst_start is not None
        or endpoint.quiet_speech.attack_power is not None
        or not endpoint.last_loud_ms
        or not endpoint.interim
        or not draft_text
        or endpoint.changed_at is None
        or end_ms - endpoint.changed_at < 120
        or endpoint.heard_until < endpoint.last_loud_ms - 100
        or end_ms - endpoint.last_loud_ms < minimum_quiet
        or ' '.join(endpoint.interim.split()) != draft_text
    ):
        return False
    tail = endpoint.interim.rstrip('。').rsplit('。', 1)[-1]
    cue = turn_cue(tail)
    if cue == 'wait' or _CONTINUING.search(tail) or (_THINKING.search(tail) and cue != 'request'):
        return False
    if cue == 'feedback':
        return endpoint.speech_ended and endpoint.event_ms >= endpoint.last_loud_ms
    return bool(
        cue == 'request'
        or _INVITE.search(tail)
        or asks_for_reply(tail)
        or re.search(r'(?:[てで]よ|[てで]るの[？?])[。？！!?]?$', tail)
    )


def can_prepare_voice(endpoint, end_ms, text):
    """マイクの停止や認識の確定を待たずに、破棄可能な端末内合成を始められるか。"""
    if (
        not endpoint.pause
        or not endpoint.last_loud_ms
        or (not endpoint.pause.active and end_ms - endpoint.last_loud_ms < 200)
        or not text
        or not endpoint.interim
        or endpoint.changed_at is None
        or endpoint.heard_until < endpoint.last_loud_ms - 100
        or ' '.join(endpoint.interim.split()) != text
        or endpoint.quiet_speech.waiting(end_ms)
    ):
        return False
    cue = turn_cue(text)
    if cue == 'wait' or _CONTINUING.search(text) or (_THINKING.search(text) and cue != 'request'):
        return False
    if not (
        endpoint.resumed_request
        or cue in ('request', 'feedback')
        or asks_for_reply(text)
        or _INVITE.search(text)
        or endpoint.segment_final
        or endpoint.can_finish_segment(end_ms, text)
    ):
        return False
    return endpoint.stable or endpoint.repeated_end or end_ms - endpoint.changed_at >= 120
