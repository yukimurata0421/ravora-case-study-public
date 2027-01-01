"""発話が閉じた根拠を照合する。生成済みの返事や無音だけでは確定しない。"""

import re

from ravora.voice import utterance
from ravora.voice.intent import continuation_request, named_work_question, turn_cue
from ravora.voice_clauses import statement_preview


def completed_example(endpoint):
    """例を一つ挙げて同意を求めた説明。列挙・訂正・引用・待機中は除く。"""
    text = endpoint.interim
    if (
        not endpoint.owner_pause
        or not endpoint.monitored
        or endpoint.prefix
        or len(text) < 40
        or not text.endswith(('よね', 'よね。'))
        or utterance.HESITATION.search(text)
        or utterance.ENUMERATION.search(text)
        or utterance.REPAIR.search(text)
    ):
        return False
    parts = re.split('例えば|たとえば', text)
    if len(parts) != 2:
        return False
    tail = parts[1].lstrip('、, ').rstrip('。')
    if (
        len(tail) < 12
        or re.search('[。！？!?、,・]', tail)
        or not re.search(r'(?:[てで]い?る|だった|ました|です|ます|い|んだ)よね$', tail)
    ):
        return False
    # 例示の開始語を判定からだけ外す。検索と送信には元の全文を使う。
    return utterance.owner_pause_ms(''.join(parts), endpoint.dialects) == 900


def generated_close(endpoint, end_ms, draft, ready):
    """短い追記などで保留した発話。再生前の照合と割り込み監視は続ける。"""
    voice = endpoint.last_loud_ms
    if (
        not (endpoint.owner_pause or endpoint.owner_resume)
        or not endpoint.monitored
        or not draft
        or not endpoint.extended_pause
        or not voice
        or voice >= 15000
        or endpoint.longest_break_ms >= 1100
        or len(endpoint.interim) >= 120
        or end_ms - voice < max(1050, endpoint.silence_ms, endpoint.longest_break_ms + 300)
        or endpoint.snapshot_ms is None
        or (endpoint.quiet_speech.last_impulse_ms or 0) > endpoint.snapshot_ms
        or not endpoint._settled_tail()
    ):
        return False
    extra = endpoint.interim[len(endpoint.prefix) :].strip()
    if not ready:
        # 発声後の単発音で通常の発話末判定から外れたときだけ、同一文の
        # 再照合に進む。新しい文・未検証・弱音・初回の認識は待ち続ける。
        if (
            endpoint.prefix
            or not endpoint.repeated_snapshot
            or not endpoint.pause.resumed
            or endpoint.pause.active
            or not endpoint._snapshot_ready(end_ms, preparing=True)
        ):
            return False
    if endpoint.prefix and not endpoint.interim.startswith(endpoint.prefix):
        return False
    if ready and utterance.postposed_request(extra):
        return draft.generated_for(endpoint.interim, voice)
    if endpoint.prefix and not utterance.resumed_question(extra):
        return False
    # 短い相づちと同じ全文を別の時点で再認識した場合。取り消した音声は
    # 破棄したまま確定側へ渡し、資料・要求の一致と新しい音声合成を必要とする。
    if (
        not endpoint.prefix
        and endpoint.repeated_snapshot
        and endpoint.changed_at is not None
        and endpoint.changed_at < voice
        and endpoint._quiet_tail()
        and (utterance.CLEAR_BACKCHANNEL.fullmatch(extra) or utterance.closed_acknowledgment(extra))
        and draft.awaiting_final_for(extra)
    ):
        return True
    # 話し直し時の終話は追加部分で決めるが、生成済みの照合には前半も含める。
    return ready and utterance.finished_thought(extra) and draft.generated_for(endpoint.interim, voice)


def buffered_close(endpoint, end_ms, draft, ready):
    """長い説明の終端。本人用の実音・完結した全文・同一案の音声がすべて必要。"""
    voice = endpoint.last_loud_ms
    detector = endpoint.quiet_speech
    if (
        not endpoint.monitored
        or not (endpoint.owner_pause or endpoint.owner_resume)
        or not voice
        or not draft
        or end_ms - voice < max(1600, endpoint.silence_ms, endpoint.longest_break_ms + 200)
        or endpoint.short_split
        or endpoint.segment_final
        or endpoint.snapshot_ms is None
        or not voice <= endpoint.snapshot_ms <= end_ms
        or not detector.model
        or detector.snapshot_waiting(end_ms)
        or detector.probability >= 0.20
        or (detector.last_impulse_ms or 0) > endpoint.snapshot_ms
        or not endpoint._settled_tail()
        or not draft.private_buffered_for(endpoint.interim, voice)
    ):
        return False
    # 「連絡はしたけど」など後件があり得る文は、準備だけ行う。
    # 記憶が曖昧だと付け足した場合だけ長い猶予を短縮する。
    if endpoint._trailing_remark(end_ms) and re.search(
        r'(?:どれか|どこか|名前(?:は|を)?|題名(?:は|を)?|何か|いつか)忘れ(?:ちゃっ|てしまっ)?たけど[。！!]*$',
        endpoint.interim,
    ):
        return True
    if not ready or (voice < 8000 and len(endpoint.interim) < 40):
        return False
    if endpoint.owner_resume:
        addition = endpoint.interim[len(endpoint.prefix) :].strip()
        return bool(
            endpoint.interim.startswith(endpoint.prefix)
            and 8 <= len(addition) < 40
            and 320 <= voice < 8000
            and endpoint.longest_break_ms < 1300
            and utterance.second_pause(addition)
            and not utterance.HESITATION.search(addition)
            and utterance.owner_pause_ms(addition, endpoint.dialects) == 900
        )
    return (
        endpoint._completed_example()
        or endpoint._long_restart(end_ms, closing=True)
        or (endpoint._finished_explanation() and draft.generated_for(endpoint.interim, voice))
    )


def example_conclusion(endpoint):
    """例示の後に別の一文で評価まで述べた場合。仮案の準備に限る。"""
    if not (endpoint.monitored and endpoint.owner_pause and not endpoint.prefix and endpoint.owner_delay):
        return False
    text = re.sub(r'\s+', '', endpoint.interim)
    if (
        utterance.HESITATION.search(text)
        or utterance.ENUMERATION.search(text)
        or utterance.REPAIR.search(text)
        or re.search(r'[「」『』“”"]|まだ話|続けるから', text)
    ):
        return False
    parts = re.split('例えば|たとえば', text)
    return bool(
        len(parts) == 2
        and re.fullmatch(
            r'[^。！？!?]{5,}。(?:そういうの|こういうの|それ|これ|そこ|あれ)[がはも].{0,14}'
            r'(?:よかった|良かった|好きだった|面白かった|楽しかった|便利だった)(?:ね|な|よ|よね)?。',
            parts[1],
        )
    )


def fresh_statement(endpoint, end_ms):
    """全文の更新と最後の実音が揃った言い切り。再準備の可否だけに使う。"""
    voice = endpoint.last_loud_ms
    if (
        not endpoint.monitored
        or not endpoint.owner_pause
        or endpoint.prefix
        or not voice
        or not 320 <= voice < 12000
        or endpoint.longest_break_ms >= 1300
        or not endpoint.pause.count
        or endpoint.changed_at is None
        or endpoint.changed_at < voice
        or end_ms - voice < (240 if endpoint.pause.active else 360)
        or endpoint.snapshot_ms is None
        or not voice <= endpoint.snapshot_ms <= end_ms
        or (endpoint.quiet_speech.last_impulse_ms or 0) > endpoint.snapshot_ms
        or not endpoint._quiet_tail()
    ):
        return False
    text = re.sub(r'\s+', '', endpoint.interim)
    if len(text) < 100 and endpoint._example_conclusion():
        return True
    if (
        not 5 <= len(text) < 100
        or utterance.ENUMERATION.search(text)
        or utterance.REPAIR.search(text)
        or re.search(
            r'例えば|たとえば|まだ話|続けるから|待って|まって|例文|引用|取り消|独り言|それとも|[「」『』“”"]',
            text,
        )
    ):
        return False
    tail = re.split('[。！？!?]', text.rstrip('。！？!?'))[-1]
    # ためらいの後に内容のある節が続いた場合だけ、末尾の節で再準備を判断する。
    final = utterance.HESITATION.split(tail)[-1]
    if (
        len(final) < 5
        or utterance.CONTINUING.search(final)
        or turn_cue(final) == 'wait'
        or utterance.open_sequence(final)
    ):
        return False
    # 「と思って」は「って」で終わるが、意向が聞けたら準備だけはできる。
    # 同じ語尾でも伝聞や依頼の言いかけは通常の保留を通す。
    if re.search(r'(?:[おこごそぞとのぼもろよ]うかなと思って|[てで]みようと思って)$', final):
        return True
    if utterance.OPEN_CLAUSE.search(final):
        return False
    if re.search(r'(?:[いな]いからさ|してたんだよね)$', final):
        return True
    return bool(
        (endpoint.owner_delay or endpoint.extended_pause)
        and (
            text.endswith(('?', '？'))
            or re.search(
                r'(?:だよ[ねな]?|だね|だな|たっけ|だっけ|った|た[よねな]|ました|ですね|でしょ|てる|ってるよ|よね|みたいな話)$',
                final,
            )
        )
    )


def work_question(endpoint):
    return (
        endpoint.owner_pause
        and endpoint.monitored
        and not endpoint.prefix
        and named_work_question(endpoint.interim)
        and not utterance.REPAIR.search(endpoint.interim)
        and not utterance.HESITATION.search(endpoint.interim)
        and not utterance.ENUMERATION.search(endpoint.interim)
    )


def work_question_ready(endpoint, end_ms):
    """本人用。引用の外で問いが完結した最新の全文を、仮案にだけ使う。"""
    voice = endpoint.last_loud_ms
    return bool(
        voice
        and 320 <= voice < 15000
        and endpoint.longest_break_ms < 1300
        and end_ms - voice >= 420
        and endpoint.changed_at is not None
        and endpoint.changed_at >= voice
        and endpoint._work_question()
        and endpoint._snapshot_ready(end_ms, preparing=True)
        and endpoint._quiet_tail()
        and (endpoint.quiet_speech.last_impulse_ms or 0) <= endpoint.snapshot_ms
    )


def rejoined_question(endpoint, end_ms):
    if (
        not endpoint.quiet_rejoin
        or endpoint.short_split
        or endpoint.segment_final
        or not endpoint.last_loud_ms
    ):
        return False
    boundary, through = endpoint.quiet_rejoin
    detector = endpoint.quiet_speech
    return bool(
        endpoint.monitored
        and endpoint.owner_pause
        and endpoint.snapshot_ms == boundary
        and boundary < endpoint.last_loud_ms <= through <= end_ms
        and end_ms - endpoint.last_loud_ms >= max(1600, endpoint.silence_ms, endpoint.owner_floor_ms)
        and detector.model
        and detector.vad_through_ms >= end_ms
        and detector.last_possible_voice_ms <= through
        and not detector.snapshot_waiting(end_ms)
        and (detector.last_possible_voice_ms <= boundary or endpoint._hold_after_sound(boundary))
        and (detector.last_impulse_ms or 0) <= through
        and endpoint._quiet_tail()
    )


def finished_explanation(endpoint):
    """全文一致の音声が既にある時だけ、長い発話の最後の問い・言い切りを再評価。"""
    text = endpoint.interim.strip()
    if (
        endpoint.prefix
        or not endpoint.owner_pause
        or endpoint.longest_break_ms >= 1600
        or len(text) < 40
        or turn_cue(text) == 'wait'
        or endpoint.owner_floor_ms > 1600
        or re.search(
            r'[「」『』“”"…]|引用|例文|台詞|セリフ|独り言|待って|まって|まだ続|まだ話|'
            r'続けるから|取り消|それとも|言いかけ|言い直',
            text,
        )
        or utterance.ENUMERATION.search(text)
    ):
        return False
    tail = re.split('[。！？!?]', text.rstrip('。！？!?'))[-1].strip()
    # 完結した以前の文にある「じゃなくて」で、次の独立した問いを保留しない。
    if (
        (utterance.REPAIR.search(text) and (len(tail) < 10 or utterance.REPAIR.search(tail)))
        or utterance.open_sequence(tail)
        or utterance.CONTINUING.search(tail)
        or utterance.OPEN_CLAUSE.search(tail)
        or utterance.SPELLING.search(tail)
        or re.search('例えば|たとえば', tail)
    ):
        return False
    return bool(
        re.search(r'(?:じゃないの|じゃないか|どう|どう思う|どうかな|ですか)[？?]$', text)
        or re.search(r'(?:んだよ|いいな|[いた]よね|だね|んだよね|んだよな|んです|でした)。$', text)
    )


def completed_tail(endpoint, end_ms, draft):
    """長い説明では冒頭のフィラーより、最後に完結した節と実際の無音を使う。"""
    if (
        not endpoint.monitored
        or endpoint.short_split
        or endpoint.segment_final
        or endpoint.owner_floor_ms >= 3000
        or not endpoint.interim.startswith(endpoint.prefix)
        or endpoint.changed_at is None
    ):
        return False
    voice = endpoint.last_loud_ms
    quiet = end_ms - voice
    # 言い切りが途中にあると、次の文の前に1.3秒近く空くこともある。
    # ここは従来の早い質問判定に追加した経路だけの下限。
    if (
        quiet
        < max(
            1400,
            endpoint.silence_ms,
            endpoint.owner_floor_ms,
            endpoint.longest_break_ms + 300,
            1600 if voice >= 15000 or endpoint.prefix else 0,
        )
        or end_ms - endpoint.changed_at < 400
    ):
        return False
    # 弱い末尾だけで再び区切りを作れない場合も、発声判定と全文の位置が
    # 一致し、無音が継続した時に限る。単発音や不明な入力は従来のまま。
    if not endpoint._snapshot_ready(end_ms, preparing=True) and not (
        quiet >= 1600
        and endpoint.last_loud_speech
        and endpoint._quiet_tail()
        and endpoint.quiet_speech.vad_through_ms >= end_ms - 32
    ):
        return False
    text = endpoint.interim[len(endpoint.prefix) :].strip()
    tail = re.split(r'[。！？!?、,]', text.rstrip('。！？!? '))[-1].strip()
    direct = bool(
        text.endswith(('？', '?'))
        and re.search(r'誰|どこ|どれ|どう|何|いつ|どの|だろう|ですか', tail)
        and not utterance.CONTINUING.search(tail)
    )
    if (
        len(text) < 12
        or turn_cue(endpoint.interim) == 'wait'
        or endpoint._pause_pending(text)
        or re.search(r'[「」『』“”"…（(]|まだ話|まだ続|続けるから|訂正中|独り言|それとも|取り消', text)
        or utterance.ENUMERATION.search(text)
        or (not direct and utterance.open_sequence(text.rstrip('。！？!? ')))
    ):
        return False
    if len(tail) < 5 or utterance.open_sequence(tail) or utterance.OPEN_CLAUSE.search(tail):
        return False
    if re.search(r'待って|まって|例えば|たとえば', text):
        from ravora.host_pipeline import resumed_conclusion

        if not resumed_conclusion(text):
            return False
    elif not direct and not re.search(
        r'(?:だよね|なんです|ました|でした|だった|と思う|と思った|みたいな感じ|かなみたいな)$', tail
    ):
        return False
    return (
        draft.generated_for(endpoint.interim, voice)
        and draft.private_buffered_for(endpoint.interim, voice)
        and not draft.checking_reference(endpoint.interim, voice, end_ms)
    )


def answered_sentence(endpoint, end_ms, draft):
    """監視中の本人用。全文に対応する回答と、発声後のVADの両方が揃った時だけ引き渡す。"""
    voice = endpoint.last_loud_ms
    detector = endpoint.quiet_speech
    if (
        not endpoint.monitored
        or not endpoint.owner_pause
        or endpoint.prefix
        or endpoint.owner_floor_ms >= 3000
        or endpoint.changed_at is None
        or end_ms - endpoint.changed_at < 650
        or not voice
        or voice < 1200
        or not endpoint._quiet_tail()
        or detector.vad_through_ms < end_ms - 32
        or detector.last_possible_voice_ms > end_ms - 320
        or end_ms - voice < max(endpoint.silence_ms, 1600 if voice >= 12000 else 1300)
        or not endpoint._dispatch_text()
    ):
        return False
    text = endpoint.interim
    tail = re.split('[。！？!?、,]', text.rstrip('。！？!? '))[-1]
    from ravora.host_pipeline import resumed_conclusion

    request = resumed_conclusion(text)
    # 口語の平叙文は語尾のリストに載らない場合がある。句点単独では閉じず、
    # 同一の全文に対する音声が手元にあり、未完・逡巡の兆候がない時だけ。
    wondering = tail.endswith('かな') and not tail.endswith(('どうしようかな', '何かな', 'どれかな'))
    buffered = (
        (text.endswith(('。', '！', '!')) or wondering)
        and len(tail) >= 8
        and endpoint.longest_break_ms < 600
        and not endpoint._pause_pending(text)
        and not utterance.HESITATION.search(text)
        and (wondering or not utterance.THINKING.search(tail))
        and not utterance.REPAIR.search(text)
        and not utterance.open_sequence(text)
        and not re.search('例えば|たとえば|それとも|あるいは|まだ話|次に|そのあと', text)
        and end_ms - endpoint.changed_at >= 850
        and (wondering or draft.private_buffered_for(text, voice))
    )
    if (
        len(tail) < 5
        or utterance.open_sequence(tail)
        or utterance.OPEN_CLAUSE.search(tail)
        or utterance.CONTINUING.search(tail)
        or utterance.ENUMERATION.search(text)
        or utterance.SPELLING.search(text)
        or utterance.REPAIR.search(tail[-5:])
        or (utterance.HESITATION.search(tail[-5:]) and not request)
        or not (
            request
            or buffered
            or text.endswith(('?', '？'))
            or utterance.buffered_statement(text)
            or re.search(
                r'(?:ました|だった|と思う|よね|みたいな感じ|って感じ|かなみたいな|でした|んです)[。！!]$',
                text,
            )
        )
    ):
        return False
    return draft.generated_for(text, voice) and not draft.checking_reference(text, voice, end_ms)


def buffered_question(endpoint, end_ms, draft):
    """長い問いの口語の語尾。全文と音声が揃い、再発声も監視できる時だけ短縮する。"""
    voice = endpoint.last_loud_ms
    if (
        not endpoint.owner_b3 or not endpoint.owner_pause or endpoint.prefix
        or not endpoint.quiet_speech.model
        or voice < 3000 or voice >= 15000 or endpoint.longest_break_ms >= 1200
        or end_ms - voice < max(1800, endpoint.owner_floor_ms, endpoint.silence_ms,
                                endpoint.longest_break_ms + 600)
        or endpoint.changed_at is None or end_ms - endpoint.changed_at < 900
        or endpoint.quiet_speech.vad_through_ms < end_ms - 32
        or endpoint.quiet_speech.last_possible_voice_ms > end_ms - 500
    ):
        return False
    text = endpoint.interim
    tail = re.split('[。！？!?、,]', text.rstrip('。！？!? '))[-1].strip()
    if (len(tail) < 8 or turn_cue(text) == 'wait' or endpoint._pause_pending(text)
            or utterance.HESITATION.search(text) or utterance.REPAIR.search(text)
            or utterance.ENUMERATION.search(text) or utterance.open_sequence(tail)
            or re.search(r'[「」『』“”"…（(]|まだ話|続ける|例えば|たとえば|考えてる|えっと|うーん', text)):
        return False
    # 「どうしようかな」「何だっけ」など、思い出す間を含む独り言は保留する。
    if not re.search(r'(?:どう思う|教えてくれる|聞かせてくれる|してもらえる|できる|していい)かな$'
                     r'|(?:何|どこ|いつ|誰|どれ|どんな|どう).{2,30}(?:でした|だった|ます|です)っけ$'
                     r'|(?:なんです|なんだ|ました|だった|ている|てる|だ|ます|です)よね$', tail):
        return False
    return (draft.generated_for(text, voice) and draft.private_buffered_for(text, voice)
            and not draft.checking_reference(text, voice, end_ms))


def answered_pause(endpoint, end_ms, draft):
    """全文が一致し、再生可能な音が既にある時だけ、長い無音猶予を再評価する。"""
    if not endpoint.owner_b3 or not draft or not endpoint._pause_covered(end_ms):
        return False
    if (endpoint._completed_tail(end_ms, draft) or endpoint._answered_sentence(end_ms, draft)
            or buffered_question(endpoint, end_ms, draft)):
        return True
    voice = endpoint.last_loud_ms
    if (
        endpoint.longest_break_ms >= 900
        or endpoint.short_split
        or endpoint.segment_final
        or endpoint.owner_floor_ms >= 3000
        or not endpoint.interim.startswith(endpoint.prefix)
        or not endpoint._snapshot_ready(end_ms, preparing=True)
    ):
        return False
    extra = endpoint.interim[len(endpoint.prefix) :].strip()
    # 無音500msの準備とは独立。従来の推定がなく3秒待ちになる場合だけ、
    # 同じ全文に対する音声を確認して確定処理へ。再生前の再照合はそのまま。
    if (
        not (endpoint.owner_delay or endpoint.extended_pause or endpoint.tail_delay)
        and end_ms - voice >= max(1600, endpoint.silence_ms, endpoint.owner_floor_ms)
        and endpoint.changed_at is not None
        and end_ms - endpoint.changed_at >= 500
        and turn_cue(endpoint.interim) != 'wait'
        and not endpoint._pause_pending(extra)
        and utterance.buffered_statement(extra)
        and draft.generated_for(endpoint.interim, voice)
        and draft.private_buffered_for(endpoint.interim, voice)
        and not draft.checking_reference(endpoint.interim, voice, end_ms)
    ):
        return True
    delay = utterance.owner_pause_ms(extra, endpoint.dialects)
    tail = extra.rstrip('。！？!? ')
    if (
        not delay
        or turn_cue(extra) == 'wait'
        or len(tail) < 5
        or endpoint._pause_pending(extra)
        or utterance.opening_only(extra)
        or utterance.thinking_only(extra)
        or utterance.quick_agreement(extra, voice)
        or utterance.open_sequence(tail)
        or utterance.HESITATION.search(extra)
        or utterance.ENUMERATION.search(extra)
        or utterance.REPAIR.search(extra)
        or utterance.THINKING.search(tail)
        or utterance.SPELLING.search(tail)
        or utterance.CONTINUING.search(tail)
        or utterance.OPEN_CLAUSE.search(tail)
    ):
        return False
    floor = max(
        delay,
        endpoint.silence_ms,
        endpoint.longest_break_ms + 200,
        850 if endpoint.monitored else 1050,
        1200 if voice >= 15000 else 0,
    )
    return bool(
        end_ms - voice >= floor
        and draft.generated_for(endpoint.interim, voice)
        and draft.private_buffered_for(endpoint.interim, voice)
        and not draft.checking_reference(endpoint.interim, voice, end_ms)
    )


def can_handoff(endpoint, end_ms, draft=None):
    """確定処理へ渡した後も同じマイクで監視。これだけでは再生を許可しない。"""
    voiced = endpoint.last_loud_ms
    if (
        not voiced
        or not endpoint.interim
        or endpoint.short_split
        or endpoint.segment_final
        or not endpoint.pause.count
        or not endpoint.quiet_speech.model
        or endpoint.quiet_speech.probability >= 0.20
        or endpoint.quiet_speech.snapshot_waiting(end_ms)
    ):
        return False
    quiet = end_ms - voiced
    # 最後の孤立音だけでは新しい区切りにならない。弱い語尾か次の語かを見届ける。
    if quiet < (endpoint.pause.minimum_ms if endpoint.pause.active else 360):
        return False
    if endpoint.snapshot_ms is not None:
        # Nanoの短窓・部分ブロックは対象外。最後の声まで含む実音の全文だけ。
        if not voiced <= endpoint.snapshot_ms <= end_ms:
            return False
    elif (
        endpoint.word_ms is None
        or endpoint.word_ms < voiced
        or endpoint.decoded_ms > end_ms
        or endpoint.decoded_ms - endpoint.word_ms < 160
        or end_ms - endpoint.changed_at < 160
    ):
        # 追記型は語尾の後、実音をさらに2ステップ復号して変化がないこと。
        # 仮想の無音を足した先読みや、入力キューの滞留時間は数えない。
        return False
    if endpoint.prefix and (
        not endpoint.resumed_request or not endpoint.interim.startswith(endpoint.prefix)
    ):
        return False
    if utterance.reply_boundary(
        endpoint.interim[len(endpoint.prefix) :],
        continuation=bool(endpoint.prefix),
        dialects=endpoint.dialects,
    ):
        # 入力確定が照合を失効させないよう、同じ全文を照合中だけ短い猶予を置く。
        # 実送信・中止・入力変化ならこの猶予を持ち越さない。
        if (
            endpoint.snapshot_ms is not None
            and not endpoint.prefix
            and draft
            and draft.checking_reference(endpoint.interim, voiced, end_ms)
        ):
            return False
        return True
    # 短い近況など、言い切りだけでは閉じない。訂正や別の発声がなく、
    # 同じ入力で非公開の一声が用意できた場合のみ最終照合に移る。
    # 8秒は最後の声まで。先行合成を待つ無音で短い発話が長い発話に変わるのを防ぐ。
    return bool(
        draft
        and voiced < 8000
        and not endpoint.prefix
        and statement_preview(endpoint.interim)
        and draft.prepared_for(endpoint.interim, voiced)
    )


def decoded_stop(endpoint, end_ms, voiced):
    """話し直しによる明確な中止だけ。末尾の弱い音の後の実音も復号済みかを確認。"""
    if (
        not endpoint.monitored
        or not endpoint.prefix
        or not endpoint.resumed_request
        or endpoint.short_split
        or endpoint.segment_final
        or endpoint.snapshot_ms is not None
        or endpoint.word_ms is None
        or not 0 < voiced - endpoint.word_ms <= 160
        or not voiced + 160 <= endpoint.decoded_ms <= end_ms
        or not endpoint.interim.startswith(endpoint.prefix)
        or not endpoint.pause.active
        or endpoint.quiet_speech.snapshot_waiting(end_ms)
    ):
        return False
    rest = endpoint.interim[len(endpoint.prefix) :]
    return continuation_request(rest, stable=True, stop_only=True) and utterance.reply_boundary(
        rest, continuation=True, dialects=endpoint.dialects
    )


def owner_tail_ms(endpoint, end_ms, tail, *, waiting, thinking, incomplete):
    """本人用B3で他の終話条件を満たさなかった時の無音長。入力の長さには依存しない。"""
    vad = endpoint.quiet_speech
    voice = endpoint.last_loud_ms
    # 音声と途中認識の両方が最新の発声まで届いてから短縮する。
    # 復号が遅れたままの場合も、無期限には待たず最終復号に進める。
    if (not vad.model or vad.vad_through_ms < end_ms - 32 or vad.probability >= .20
            or vad.last_possible_voice_ms > end_ms - 500
            or endpoint.snapshot_ms is None or endpoint.snapshot_ms < voice
            or endpoint.changed_at is None or end_ms - endpoint.changed_at < 600):
        return 2600
    if waiting or turn_cue(tail) == 'wait':
        return 2600
    # 直前までの本人の息継ぎに余裕を持たせる。長い説明の後も同じ規則で判定する。
    breath = min(2600, endpoint.longest_break_ms + 500)
    if incomplete or utterance.OPEN_CLAUSE.search(tail) or utterance.open_sequence(tail):
        return max(2200, breath)
    return max(1800 if thinking else 1600, breath)
