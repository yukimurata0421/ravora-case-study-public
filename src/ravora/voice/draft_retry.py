"""同じ発話から生じた過去の案を調べ、送信の重複と失効済み応答の採用を防ぐ。"""

import re
import unicodedata

from ravora.host_delivery import request_spelling


def draft_words(text):
    """再準備の見送り専用。数値の符号や小数点は内容として残す。"""
    spelling = unicodedata.normalize('NFKC', request_spelling(text))
    spelling = re.sub(r'[\s。!?]+', '', spelling).replace('、', ',')
    # 数字の間の区切りだけは残し、「1、2番」と「12番」を区別する。
    return re.sub(r'(?<!\d),|,(?!\d)', '', spelling).rstrip('.')


def chain(draft):
    """同じ入力で作った案を新しい順にたどる。未送信で失効した案も含む。"""
    part = draft
    while part:
        yield part
        part = part.previous


def failed_duplicate(draft, exc):
    from ravora.llm.openai.voice import DuplicateRequest

    if isinstance(exc, DuplicateRequest):
        for part in draft._chain():
            if part.requests and part.luna_identity == exc.identity:
                return part.link_failure


def rejected_duplicate(draft, exc):
    from ravora.llm.openai.voice import DuplicateRequest

    return isinstance(exc, DuplicateRequest) and any(
        part.invalid_output and part.requests and part.luna_identity == exc.identity
        for part in draft._chain()
    )


def can_restart(draft, text):
    """再発声で失効した案から、同じ入力の未送信の内容にだけ進める。"""
    if not (
        draft.discarded
        and getattr(draft.session, 'session_memory', False)
        and draft.session.input_current(draft.key)
        and not draft.lead.closed
    ):
        return False
    words = draft_words(text)
    if draft.skip_reason != 'voice_resumed':
        # 資料照合で止まった未送信案を復活させない。さらに実際の発声が
        # あり、意味のある新しい全文ができた時だけ、別案で最初から照会。
        endpoint = getattr(draft.session, 'endpoint', None)
        if not (
            draft.skip_reason == 'reference_expired'
            and not draft.requests
            and draft.expired_through
            and getattr(endpoint, 'owner_b3', False)
            and (endpoint.last_loud_ms or 0) > draft.expired_through
            and words
            and draft.speech
            and words != draft_words(draft.speech.reply.source)
        ):
            return False
    sent = False
    for prior in draft._chain():
        if not prior.requests:
            continue
        if (
            prior.session is not draft.session
            or prior.key != draft.key
            or prior.lead is not draft.lead
            or prior.requests != 1
            or not prior.discarded
            or prior.luna_identity is None
            or prior.luna_identity not in draft.session.luna_sent
            or words == draft_words(prior.speech.reply.source)
        ):
            return False
        sent = True
    return sent


def restarted_for(draft, text):
    """再準備を送信済みで、その後の再発声により確定照合だけが残った問い。"""
    return bool(
        draft.restarted
        and draft.requests == 1
        and draft.skip_reason == 'voice_resumed'
        and draft.luna_identity in draft.session.luna_sent
        and draft._final_source(' '.join(text.split())) is draft
    )


def pending_for(draft, text):
    """再発声時にまだ一文字も届いていなかった要求のみ。新規送信は許可しない。"""
    return bool(
        draft.unanswered
        and draft.unanswered is draft.lead.draft
        and draft.discarded
        and draft.requests == 1
        and draft.speech.reply.source == text
        and not draft.lead.closed
        and draft.session.input_current(draft.key)
    )


def same_pending(draft, prior, text):
    return bool(
        prior
        and prior.unanswered
        and prior.key == draft.key
        and prior.session is draft.session
        and prior.store is draft.store
        and prior.lead is draft.lead
        and prior.luna_identity == draft.luna_identity
        and draft.luna_identity in draft.session.luna_sent
        and getattr(prior.recent, 'events', ()) == getattr(draft.recent, 'events', ())
        and prior.reference_count == draft.reference_count
        and prior._same_context(draft.options)
        and prior.speech.reply.source == text == draft.speech.reply.source
    )


def final_source(draft, text):
    # 受信開始後の再発声では途中案同士の合流は禁止する。本人用の確定経路
    # だけが、照合後に受信完了を待って検証済みの全文を読み直せる。
    if (
        draft.final_only
        and draft.final_only is draft.lead.draft
        and draft.discarded
        and draft.requests == 1
        and draft.speech.reply.source == text
        and not draft.lead.closed
        and draft.session.input_current(draft.key)
    ):
        return draft
    if draft.pending_for(text):
        return draft
    prior = draft.previous
    # 確定文が何案か前に戻った場合も、実際の送信元を特定してから再照合する。
    if (
        prior
        and draft.restarted
        and draft.discarded
        and getattr(draft.session, 'session_memory', False)
        and not draft.lead.closed
        and draft.session.input_current(draft.key)
    ):
        for candidate, task in zip(prior._chain(), reversed(draft.lead.retired)):
            if (
                candidate.session is draft.session
                and candidate.key == draft.key
                and candidate.lead is draft.lead
                and candidate.discarded
                and candidate.skip_reason == 'voice_resumed'
                and candidate.requests == 1
                and candidate.reference_count == 0
                and candidate.speech.reply.source == text
                and task is (candidate.unanswered or candidate.final_only)
            ):
                return candidate
    # 2案目が1案目の未応答要求に合流し、さらに再発声した場合。
    # 2案目は送信も合成もしていない。元の要求だけを確定時の再検査に回す。
    if (
        draft.discarded
        and not draft.requests
        and not draft.voice
        and draft.options is not None
        and draft.luna_identity is not None
        and not draft.lead.closed
        and draft.session.input_current(draft.key)
        and draft._same_pending(prior, text)
        and prior.discarded
        and draft.lead.retired
        and draft.lead.retired[-1] is prior.unanswered
    ):
        return prior
