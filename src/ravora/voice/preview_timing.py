"""音声の区切りで下書きと先行合成を始められるかを判定する。実際の終話は確定しない。"""

import re

from ravora.voice import utterance
from ravora.voice.intent import asks_for_reply, completed_alternative, turn_cue
from ravora.voice_clauses import (
    local_invitation,
    local_question,
    local_withdrawal,
    statement_preview,
)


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
    if (
        cue == 'wait'
        or utterance.CONTINUING.search(tail)
        or (utterance.THINKING.search(tail) and cue != 'request')
    ):
        return False
    if cue == 'feedback':
        return endpoint.speech_ended and endpoint.event_ms >= endpoint.last_loud_ms
    return bool(
        cue == 'request'
        or utterance.INVITE.search(tail)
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
    invited = endpoint.incremental and local_invitation(text)
    if (
        cue == 'wait'
        or utterance.CONTINUING.search(text)
        or (utterance.THINKING.search(text) and cue != 'request' and not invited)
    ):
        return False
    if not (
        endpoint.resumed_request
        or cue in ('request', 'feedback')
        or asks_for_reply(text)
        or utterance.INVITE.search(text)
        or invited
        or (
            endpoint.incremental
            and (
                local_question(text)
                or local_withdrawal(text)
                or (end_ms < 8000 and end_ms - endpoint.last_loud_ms >= 600 and statement_preview(text))
            )
        )
        or endpoint.preview_cue(end_ms, text)
        or endpoint.segment_final
        or endpoint.can_finish_segment(end_ms, text)
    ):
        return False
    return endpoint.stable or endpoint.repeated_end or end_ms - endpoint.changed_at >= 120


def preview_cue(endpoint, end_ms, text):
    """実音の区切りで、次の文字更新がなくても取り消せる準備を始める。"""
    if (
        not endpoint.monitored
        or endpoint.prefix
        or not endpoint.pause.active
        or not endpoint.last_loud_ms
        or not endpoint.quiet_speech.model
        or endpoint.quiet_speech.probability >= 0.20
        or endpoint.quiet_speech.waiting(end_ms)
        or end_ms - endpoint.last_loud_ms < endpoint.pause.minimum_ms
        or (endpoint.snapshot_ms if endpoint.snapshot_ms is not None else endpoint.word_ms or 0)
        < endpoint.last_loud_ms
        or text != ' '.join(endpoint.interim.split())
    ):
        return False
    if utterance.reply_boundary(text, dialects=endpoint.dialects):
        return True
    # 追記型で否定の直後は助詞や続きが未着の場合がある。言い切りの従来の条件を残す。
    uncertain = endpoint.snapshot_ms is None and text.endswith('ない')
    return end_ms < 8000 and not uncertain and statement_preview(text)


def draft_floor_ms(endpoint):
    if endpoint.owner_pause and utterance.quick_agreement(endpoint.interim, endpoint.last_loud_ms):
        return 900
    # 短い名詞句だけで長い待ちを選んだ場合、直後の修飾語を聞く余地を残す。
    # 記事の先読み・明確な問い・実際の終話時刻は変えない。
    if (
        endpoint.owner_pause
        and endpoint.owner_delay
        and endpoint.owner_delay >= 700
        and endpoint.last_loud_ms
        and endpoint.last_loud_ms < 1500
        and not endpoint.interim.rstrip().endswith(('？', '?'))
        and not utterance.INVITE.search(endpoint.interim)
        and not utterance.NAMED_REQUEST.fullmatch(endpoint.interim)
    ):
        return 300
    return 60


def hold_opening(endpoint, quiet):
    """呼び掛けや短い導入で仮送信を使い切らない。先読み・録音は継続。"""
    if (
        not endpoint.owner_pause
        or not endpoint.last_loud_ms
        or endpoint.prefix
        or endpoint.snapshot_ms is None
        or endpoint.segment_final
        or quiet >= 580
    ):
        return False
    text = endpoint.interim.strip()
    if (
        utterance.NAMED_REQUEST.fullmatch(text)
        or text.endswith(('？', '?'))
        or utterance.reply_boundary(text, dialects=endpoint.dialects)
    ):
        return False
    if endpoint.last_loud_ms < 2000 and re.search(r'(?:じゃない|ではない)[。！!]?$', text):
        return True
    if (
        endpoint.monitored
        and quiet >= 220
        and endpoint._quiet_tail()
        and not endpoint.short_split
        and endpoint.last_loud_ms <= endpoint.snapshot_ms
        and (endpoint.quiet_speech.last_impulse_ms or 0) <= endpoint.snapshot_ms
        and (utterance.SHORT_RESPONSE.fullmatch(text) or utterance.SHORT_WHY.fullmatch(text))
    ):
        return False
    return endpoint.last_loud_ms < 900 or (
        endpoint.last_loud_ms < 3600 and not endpoint.owner_delay and not endpoint.extended_pause
    )


def long_restart(endpoint, end_ms, *, closing=False):
    """長い話の続きで新しい全文が揃い、説明が完結した時だけ。"""
    voice = endpoint.last_loud_ms
    if (
        not endpoint.owner_pause
        or not endpoint.monitored
        or not endpoint.incremental
        or endpoint.prefix
        or not voice
        or not (voice >= 8000 or len(endpoint.interim) >= 40)
        or not endpoint.pause.resumed
        or not endpoint.pause.active
        or endpoint.changed_at is None
        or endpoint.changed_at < voice
        or end_ms - voice < 420
        or not endpoint._snapshot_ready(end_ms, preparing=True)
    ):
        return False
    text = endpoint.interim.strip()
    if 'それとも' in text:
        if not completed_alternative(text):
            return False
        # 「それと」の列挙規則とは別の接続詞。判定にだけ使い、検索・送信は原文のまま。
        text = text.replace('それとも', 'または')
    # 前の文の言いよどみや「まず」は、別の文で説明を言い切れば解消する。
    # 待機指示・引用・訂正・番号付きの列挙は、前の文にあっても引き続き保留。
    body = text.rstrip('。！？!?')
    tail = re.split(r'[。！？!?]', body)[-1]
    complete = len(tail) >= 8 and re.search(r'(?:[てで]い?る|だった|ました|です|と思う)(?:よ|ね)?$', tail)
    if closing and not complete:
        # 句点だけで閉じた名詞句や接続形は、先読みできても長い猶予を残す。
        return False
    if complete:
        start = len(body) - len(tail)
        earlier = re.sub(r'(?:何|なん)て(?:い|言)うん?だろう', '', text[:start])
        earlier = re.sub(r'(^|[、,。！？!?])まず', r'\1', earlier)
        # 一文で条件を挙げ、指示語でそれを受けて結果まで述べた場合。
        # 次の手順や番号が残る場合は列挙のまま待つ。
        if (
            tail.startswith('まず')
            and len(tail) >= 14
            and re.search(
                r'[、,](?:それ|これ)を(?:元に|もとに|基に|踏まえて|ふまえて|使って|生かして|活かして).{3,}',
                tail,
            )
            and not re.search(r'一つ目|次に|次は|それから|二つ目|最初に', tail)
        ):
            start += 2
        text = earlier + text[start:]
    return bool(
        utterance.second_pause(text)
        and utterance.owner_pause_ms(text, endpoint.dialects)
        and not utterance.open_sequence(text.rstrip('。！!？?'))
        and not utterance.HESITATION.search(text)
        and not utterance.REPAIR.search(text)
    )


def trailing_remark(endpoint, end_ms):
    """弱い語尾になった補足。直前の言い切りと短い過去形を両方確認する。"""
    voice, through = endpoint.last_loud_ms, endpoint.snapshot_ms
    detector = endpoint.quiet_speech
    if (
        not endpoint.owner_pause
        or not endpoint.monitored
        or not endpoint.pause.resumed
        or not voice
        or voice < 5000
        or end_ms - voice < 1100
        or endpoint.short_split
        or endpoint.segment_final
        or through is None
        or not voice <= through <= end_ms
        or endpoint.changed_at is None
        or endpoint.changed_at < voice
        or not detector.model
        or detector.snapshot_waiting(end_ms)
        or detector.probability >= 0.20
        or (detector.last_impulse_ms or 0) > through
        or not endpoint._quiet_tail()
    ):
        return False
    text = endpoint.interim.rstrip('。！!')
    if not re.search(r'[るいだた]よね?[。、,]?[^。！？!?、,]{4,18}たけど$', text):
        return False
    # 「けど」の手前に独立した述語があることを判定。送信内容は常に補足まで含む全文。
    return bool(
        utterance.second_pause(text[:-2] + '。')
        and utterance.owner_pause_ms(text[:-2], endpoint.dialects)
        and not utterance.HESITATION.search(text)
    )


def draft_only(endpoint, end_ms, *, retry=False, renewed=False, previous_position=None):
    """言い切りの判断を保留した時点で、現在の発話を止めずに準備できるか。"""
    if not (endpoint.owner_pause or endpoint.owner_resume) or (endpoint.last_loud_ms or 0) < 320:
        return False
    # 送信前の取り消し直後、ほんの一息の追記で最後の枠を使わない。
    # 収録位置の差で判定し、復号時間・呼び出し回数には依存しない。
    if (
        renewed
        and endpoint.owner_pause
        and endpoint.monitored
        and previous_position is not None
        and 0 < endpoint.last_loud_ms - previous_position < 360
        and end_ms - endpoint.last_loud_ms < endpoint._retry_delay()
    ):
        return False
    if endpoint.work_question_ready(end_ms):
        return True
    if (retry or renewed) and endpoint._trailing_remark(end_ms):
        return True
    if (
        endpoint.monitored
        and endpoint.owner_resume
        and endpoint.extended_pause
        and not retry
        and not renewed
        and endpoint.interim.startswith(endpoint.prefix)
        and utterance.postposed_request(endpoint.interim[len(endpoint.prefix) :])
        and endpoint.pause.count
        and not endpoint.short_split
        and not endpoint.segment_final
        and endpoint.snapshot_ms is not None
        and endpoint.last_loud_ms <= endpoint.snapshot_ms <= end_ms
        and endpoint.quiet_speech.model
        and not endpoint.quiet_speech.snapshot_waiting(end_ms)
        and (endpoint.quiet_speech.last_impulse_ms or 0) <= endpoint.snapshot_ms
        and end_ms - endpoint.last_loud_ms >= 300
        and endpoint._quiet_tail()
    ):
        return True
    if (
        not retry
        and not renewed
        and endpoint.monitored
        and utterance.SHORT_WHY.fullmatch(endpoint.interim)
        and endpoint.private_candidate(end_ms)
        and endpoint._quiet_snapshot(end_ms, preparing=True)
    ):
        return True
    if (
        not retry
        and not renewed
        and endpoint.monitored
        and endpoint.owner_pause
        and endpoint.extended_pause
        and utterance.SHORT_RESPONSE.fullmatch(endpoint.interim)
        and end_ms - endpoint.last_loud_ms >= 240
        and endpoint._quiet_tail()
        and endpoint._quiet_snapshot(end_ms, preparing=True)
    ):
        return True
    if (
        not endpoint.short_split
        and not endpoint.segment_final
        and endpoint.quiet_speech.model
        and not endpoint.quiet_speech.snapshot_waiting(end_ms)
        and endpoint._fresh_statement(end_ms)
    ):
        return True
    if not (
        endpoint._quiet_snapshot(end_ms, preparing=True) or (retry and endpoint._repeated_question(end_ms))
    ):
        return False
    if endpoint.prefix:
        if not endpoint.owner_resume or not endpoint.interim.startswith(endpoint.prefix):
            return False
        addition = endpoint.interim[len(endpoint.prefix) :].strip()
        tail = addition.rstrip('。！!？?')
        if not (
            endpoint.resumed_request
            or endpoint.extended_pause
            or utterance.resumed_focus(endpoint.prefix, endpoint.interim)
            or (
                len(tail) >= 5
                and utterance.second_pause(addition)
                and not utterance.HESITATION.search(tail)
                and not utterance.OPEN_CLAUSE.search(tail)
                and not utterance.CONTINUING.search(tail)
                and not utterance.open_sequence(tail)
            )
        ):
            return False
    elif not (endpoint.extended_pause or endpoint.owner_delay):
        if endpoint._completed_example():
            return (
                endpoint.changed_at is not None
                and endpoint.changed_at >= endpoint.last_loud_ms
                and end_ms - endpoint.last_loud_ms >= max(500, endpoint._retry_delay())
                and endpoint.quiet_speech.probability < 0.20
                and endpoint._settled_tail()
            )
        if (retry or renewed) and endpoint._long_restart(end_ms):
            # 既に全文の継続語と迷いを検査済み。今回の息継ぎ幅も超えてから準備する。
            return end_ms - endpoint.last_loud_ms >= endpoint._retry_delay()
        # 後続の物音で無音の起点が何度も動く場合でも、最後の音を含む
        # 全文を再確認できた短い同意だけは裏で準備する。終話条件は変えない。
        if not (
            not retry
            and endpoint.monitored
            and endpoint.owner_pause
            and endpoint.repeated_snapshot
            and endpoint.pause.active
            and endpoint.pause.resumed
            and not endpoint.short_split
            and endpoint.last_loud_ms < 8000
            and end_ms - endpoint.last_loud_ms >= 700
            and endpoint.snapshot_ms is not None
            and endpoint.last_loud_ms <= endpoint.snapshot_ms <= end_ms
            and endpoint.changed_at is not None
            and endpoint.changed_at < endpoint.last_loud_ms
            and endpoint.quiet_speech.model
            and endpoint.quiet_speech.probability < 0.20
            and endpoint._quiet_tail()
            and utterance.closed_acknowledgment(endpoint.interim)
        ):
            return False
    # 息継ぎの多い説明では仮送信を使い切らない。終話・再生許可は別に判定する。
    delay = 420 if endpoint.longest_break_ms >= 1300 or endpoint.last_loud_ms >= 15000 else 240
    rearming = retry or (renewed and endpoint.monitored and endpoint.owner_pause)
    if rearming:
        # 通常は直前の息継ぎより長く待つ。短く完結した質問は終話前に準備する。
        if not (
            endpoint.owner_delay in (360, 420) and endpoint.pause.active and endpoint.longest_break_ms < 500
        ):
            delay = max(delay, endpoint._retry_delay())
        # 初案を送信前に取り消した場合も残りは一案。説明の途中で使い切らない。
        if endpoint.monitored and endpoint.owner_delay and endpoint.owner_floor_ms >= 1100:
            delay = max(delay, 720)
    if end_ms - endpoint.last_loud_ms < max(delay, endpoint.draft_floor_ms()):
        return False
    tail = endpoint.interim[-80:].rstrip('。！!？? ')
    if rearming and (utterance.OPEN_CLAUSE.search(tail) or utterance.CONTINUING.search(tail)):
        return False
    if utterance.CONTINUING.search(tail):
        delay = max(delay, 680)
    if utterance.HESITATION.search(
        re.split('[。！？!?]', tail)[-1]
    ) and not utterance.SCOPE_QUESTION.search(tail):
        delay = max(delay, 1100 if retry else 680)
    return end_ms - endpoint.last_loud_ms >= delay


def retry_delay(endpoint):
    return min(720, max(420, endpoint.longest_break_ms + 80))


def repeated_question(endpoint, end_ms):
    """短い音の前後で同じ全文の問いを認識。末尾だけの一致は使わない。"""
    voice = endpoint.last_loud_ms
    return bool(
        endpoint.owner_pause
        and endpoint.monitored
        and endpoint.owner_delay
        and voice
        and endpoint.pause.resumed
        and not endpoint.pause.active
        and endpoint.repeated_snapshot
        and endpoint.changed_at is not None
        and endpoint.changed_at < voice
        and endpoint.snapshot_ms is not None
        and voice <= endpoint.snapshot_ms <= end_ms
        and (endpoint.quiet_speech.last_impulse_ms or 0) <= endpoint.snapshot_ms
        and endpoint.quiet_speech.probability < 0.20
        and endpoint._quiet_tail()
        and endpoint.private_candidate(end_ms)
        and utterance.resumed_question(endpoint.interim)
    )
