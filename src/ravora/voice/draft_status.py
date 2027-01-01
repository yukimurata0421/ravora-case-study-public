"""下書きの検証状態を参照する。生成、音声の準備、再生は別々に判定する。"""


def checking_reference(draft, text, voiced_until, end_ms):
    """同じ区切りの本人照合が進行中に限る。生成や音声の完了は待たない。"""
    lead = draft.lead
    private = bool(
        getattr(draft.session, 'session_memory', False)
        and getattr(getattr(draft.session, 'luna', None), 'early_dispatch', False)
    )
    checking = draft.requests == 0 if private else draft.started is None
    active = bool(
        (private or not lead.prepare_only)
        and checking
        and not draft.reference_count
        and draft.current()
        and getattr(draft.store, 'console_allowance', None)
        and lead.draft
        and not lead.draft.done()
        and lead.binding
        and lead.binding[0] == ' '.join(text.split())
        and lead.draft_through is not None
        and voiced_until <= lead.draft_through <= end_ms
    )
    if not active:
        return False
    age = end_ms - lead.draft_through
    if age < (560 if private else 100):
        return True
    # 本人用の予約開始から送信前の再照合中だけ最大120 msの余地を残す。
    # 音声入力を継続し、確定側への切替で同じ照合をやり直す競合を減らす。
    if (
        private
        and age < 680
        and draft.reservation_started.is_set()
        and draft.recent is not None
        and draft.recent.query == lead.binding[0]
        and not draft.finalizing
    ):
        lead.metrics['draft_reservation_grace_ms'] = age - 560
        return True
    return False


def prepared_for(draft, text, voiced_until):
    """終話の補助。確認済みの同じ案に実際のPCMがあるかだけを読み、取り出さない。"""
    return not draft.lead.prepare_only and draft._matching_audio(text, voiced_until)


def private_buffered_for(draft, text, voiced_until):
    """本人用で準備専用の音声だけ。実際の再生には確定文と資料の再照合が必要。"""
    return bool(
        draft.lead.prepare_only
        and getattr(draft.session, 'session_memory', False)
        and draft._matching_audio(text, voiced_until)
    )


def matching_audio(draft, text, voiced_until):
    return draft.private_pcm and draft._matching_reply(text, voiced_until)


def generated_for(draft, text, voiced_until):
    """本人用で全文の検証が済んだ時点。合成完了・採用・再生はそれぞれ別。"""
    return bool(
        getattr(draft.session, 'session_memory', False)
        and draft.audio_allowed.is_set()
        and draft.luna_identity is not None
        and draft._matching_reply(text, voiced_until)
    )


def awaiting_final_for(draft, text):
    """追加音を含む全文が変わらず、同じ要求が確定後の再照合を待っているか。"""
    return bool(
        getattr(draft.session, 'session_memory', False)
        and draft.discarded
        and draft.valid
        and draft.output_checked.is_set()
        and not draft.confirmed.is_set()
        and draft.skip_reason == 'voice_resumed'
        and draft.luna_identity is not None
        and draft.luna_identity in draft.session.luna_sent
        and draft._final_source(' '.join(text.split())) is draft
    )


def matching_reply(draft, text, voiced_until):
    lead = draft.lead
    return bool(
        draft.valid
        and not draft.confirmed.is_set()
        and draft.current()
        and lead.binding
        and lead.binding[0] == ' '.join(text.split())
        and lead.draft_through is not None
        and lead.draft_through >= voiced_until
    )
