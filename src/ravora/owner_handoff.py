"""本人用の再発声監視中だけ、短い反応の仮生成と無音末の判断を補う。"""

import re


# 呼び掛け、つなぎ声、助詞で途切れた句を文字数だけで許さない。
_REACTION = re.compile(
    r'(?:え|ね|えっ|何|なに|へえ|へぇ|そう|はい|うん|ええ|本当|ほんと|うそ|そっか|いいね|そうか|だよね)[。？！?]'
)


def short_reaction(text):
    return bool(_REACTION.fullmatch(text))


def _eligible(endpoint):
    return (
        endpoint.owner_b3 and endpoint.owner_pause and endpoint.monitored
        and not endpoint.prefix and not endpoint.short_split and not endpoint.segment_final
        and endpoint.last_loud_ms and endpoint.last_loud_ms >= 320
        and endpoint.owner_floor_ms <= 1600
    )


def can_prepare(endpoint, quiet, words):
    """全文と静音の照合済み。再開すれば通常の仮案と同じく取り消す。"""
    if not (quiet >= 420 and _eligible(endpoint) and endpoint.last_loud_ms <= 1200
            and words == endpoint.interim and short_reaction(words)):
        return False
    now = endpoint.last_loud_ms + quiet
    vad = endpoint.quiet_speech
    return (vad.vad_through_ms >= now - 32 and vad.probability < .20
            and endpoint.snapshot_dispatch_due(now))


def can_finish(endpoint, end_ms, draft, ready, finished_thought):
    """録音終了だけを決める。仮案の採否・資料・再発声は従来の確定経路で再照合する。"""
    if not (ready and draft and _eligible(endpoint)):
        return False
    voice = endpoint.last_loud_ms
    quiet = end_ms - voice
    vad = endpoint.quiet_speech
    text = endpoint.interim
    # ready は発声末を覆う全文・音量・VAD を確認済み。時刻の遅れも個別に除く。
    # 疑問や列挙、短い相づちでは待ち時間を維持。言い切りは既存の下限を守る。
    closed = (quiet >= 1000 and 1200 <= voice < 12000 and 8 <= len(text) < 100 and text.endswith('。')
              and not re.search(r'[「『（…]|それとも|どうしよう|まだ|途中|待って|けど。|から。', text)
              and endpoint.longest_break_ms < 500 and endpoint.owner_floor_ms <= 1100
              and finished_thought(text))
    if (quiet < max(1000 if closed else 1100, endpoint.silence_ms, endpoint.longest_break_ms + 500)
            or endpoint.changed_at is None or end_ms - endpoint.changed_at < 600
            or vad.vad_through_ms < end_ms - 32 or vad.last_possible_voice_ms > end_ms - 500
            or (vad.last_impulse_ms or 0) > endpoint.snapshot_ms or not endpoint._settled_tail()
            or not endpoint._dispatch_text() or draft.checking_reference(text, voice, end_ms)):
        return False
    if (closed and quiet >= endpoint.owner_floor_ms and vad.probability < .20
            and draft.generated_for(text, voice)):
        return True
    if voice <= 1200 and short_reaction(text):
        # 2音以上は息継ぎ後に話を続け得る。1文字＋句点の応答と区別する。
        return quiet >= (1100 if len(text) == 2 else 1400)
    if (voice >= 1000 and quiet >= 1200 and len(text) >= 6
            and text.endswith(('。', '！', '？', '!', '?')) and finished_thought(text)
            and draft.generated_for(text, voice)):
        return True
    # 話が長いという理由だけで3秒は待たない。明示的な保留・考え中は残す。
    return bool(voice >= 8000 and len(text) >= 40 and quiet >= 2000
                and not re.search(r'待って|えー*っ?と|うーん|まだ途中|まだ続', text[-40:]))
