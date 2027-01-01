"""無音中の下書き開始と録音終了の条件。送信後も新しい声と認識結果を照合する。"""

import re
from ravora.voice_activity import QuietSpeech
from ravora.voice import utterance
from ravora.voice.intent import contextual_draft, turn_cue


def pause_covered(endpoint, end_ms, *, minimum=500):
    """無音は録音位置から数える。STTの到着待ちやキューの滞留を加算しない。"""
    voice = endpoint.last_loud_ms
    detector = endpoint.quiet_speech
    # 短い語尾では pause.active に戻らない。最後の音が声であり、
    # その位置まで全文で認識済みなら、発話を閉じずに先行準備できる。
    return bool(
        (endpoint.owner_pause or endpoint.owner_resume)
        and voice
        and voice >= 320
        and end_ms - voice >= minimum
        and endpoint.pause.count
        and (endpoint.pause.active or endpoint.last_loud_speech)
        and not endpoint.short_split
        and not endpoint.segment_final
        and endpoint.snapshot_ms is not None
        and voice <= endpoint.snapshot_ms <= end_ms
        and detector.model
        and detector.probability < 0.20
        and not detector.snapshot_waiting(end_ms)
        and (detector.last_impulse_ms or 0) <= endpoint.snapshot_ms
        and endpoint._settled_tail()
    )


_STYLE_PREFIX = re.compile(
    r'(?:(?:いつも|普段|普通|通常)の|(?:優し|やさし|明る|楽し|柔らか)い|元気な|丁寧な|落ち着いた|くだけた|カジュアルな)?'
    r'(?:話し方|口調|声|言葉|敬語|タメ口)で(?:[、, ]*(?:一言|ひとこと)(?:だけ|で)?)?')
_NOUN_PAIR = re.compile(r'(?:^|には|なら|[は、, ])[一-龥ァ-ヴーA-Za-z]{1,12}と[一-龥ァ-ヴーA-Za-z]{1,12}$')
_LEADING_CLAUSE = re.compile(
    r'(?:になると|っていうと|というと|ていうと|[たるの](?:時|とき)に?|の前に|る前に|の頃|のころ|'
    r'られて|くなって|ようになって|好きで|だけで|たけど)$')


def _open_phrase(text):
    """短い時・場所の前置きや連用節。語尾に疑問符が残る発言は対象外。"""
    if re.fullmatch(r'最近|今日は|最後に|最初に', text):
        return True
    # 文全体が長い補足には既存の300msの経路がある。末尾の一節だけで保留しない。
    if text.endswith(('んだけど', 'ですけど')):
        return len(text) <= 18
    clause = re.split(r'[、,。!?！？]', text)[-1].strip()
    return bool(3 <= len(clause) <= 18 and (
        _LEADING_CLAUSE.search(clause)
        or re.search(r'の[一-龥ァ-ヴー]{2,8}で(?:も)?$', clause)
        or re.search(r'口調で$|話し方で$', clause)
        or re.fullmatch(r'(?:例えば|たとえば)[^。！？?]{1,12}[一-龥ァ-ヴー]', clause)
    ))


def topic_intro_pending(endpoint, quiet):
    """本人が次の話に移ると宣言した直後だけ、短い息継ぎを一つの入力に収める。"""
    if not (endpoint.owner_b3 and endpoint.owner_pause and not endpoint.prefix
            and (endpoint.monitored or endpoint.watch_before_playback)
            and not endpoint.segment_final and quiet < 1100 and endpoint.interim):
        return False
    from ravora.developer_query import switched_topic
    return switched_topic(endpoint.interim) == ''


def unfinished_opening(endpoint):
    """資料の指定や選択肢の前半に、途中認識が句点を補うことがある。"""
    if not (endpoint.owner_b3 and endpoint.watch_before_playback and endpoint.owner_pause
            and not endpoint.prefix and not endpoint.segment_final and endpoint.interim):
        return False
    text = endpoint.interim.rstrip(' 。！!…、,')
    return bool(
        re.fullmatch(r'(?:日本語版)?(?:ウィキ(?:ペディア)?|wiki(?:pedia)?)で', text, re.I)
        or re.fullmatch(r'(?:一言|ひとこと)(?:だけ|で)?', text)
        or _STYLE_PREFIX.fullmatch(text)
        or re.fullmatch(r'(?:最後|最初|次)は(?:短く|簡潔に|一言で|ひとことで)', text)
        or _NOUN_PAIR.search(text)
        or _open_phrase(text)
        or re.search(r'(?:たい|てる|ている)(?:もの|こと|物|事)がある(?:んだ|んです)?(?:よね|よ|ね)?$', text)
        # 条件節の後ろに続く問いを待つ。短い勧めや「〜してみたら？」は保留しない。
        or (len(text) >= 8 and text.endswith('たら') and not text.endswith(('みたら', '見たら')))
        or (text.endswith(('なら', 'だったら', 'だとしたら', 'だとすると'))
            and not text.endswith(('さよなら', 'さようなら', 'さいなら', 'おなら')))
    )


def dispatch_delay(endpoint):
    if endpoint.brief_question:
        return 540
    if unfinished_opening(endpoint):
        return 500
    # 早い再準備は本人の発言の全文が揃った短い言い切りだけ。
    # 連続した再開で通常の先読み枠を超える場合は呼び出し側で500msを保つ。
    if (
        endpoint.owner_b3
        and endpoint.owner_delay
        and endpoint.owner_delay <= 900
        and not endpoint.short_split
        and len(endpoint.interim) >= 6
        and not endpoint._pause_pending(endpoint.interim)
        and endpoint.longest_break_ms < 900
    ):
        return 360
    return 500


def silence_dispatch_due(endpoint, end_ms):
    """無音中に全文で生成を開始。通常は500ms、本人用の明瞭な言い切りのみ最短360ms。"""
    return endpoint._pause_covered(end_ms, minimum=endpoint.dispatch_delay()) and endpoint._dispatch_text()


def _complete_tail(endpoint, *, preparing=False):
    """途中認識の全文の末尾が単独の問い・発言として閉じているか。"""
    text = endpoint.interim
    tail = text.rstrip('。！？!? ')
    context = preparing and contextual_draft(text)
    # 文脈で解消済みの保留語だけを外す。本文は常に元の全文を渡す。
    check = re.sub('を待って|それとも|じゃなくて', '', text) if context else text
    return bool(
        len(tail) >= 4
        and not utterance.open_sequence(tail)
        and not utterance.REPAIR.search(check)
        and not utterance.ENUMERATION.search(check)
        and not utterance.HESITATION.search(check)
        and not utterance.OPEN_CLAUSE.search(tail)
        and not utterance.CONTINUING.search(tail)
        and not utterance.SPELLING.search(tail)
        and not utterance.quick_agreement(text, endpoint.last_loud_ms)
        and not re.search('続けるから|まだ話|それとも|綴り|番号は', check)
        and (context or (
            not re.search('たとえば|例えば', text)
            and (utterance.second_pause(text) or utterance.reply_boundary(text, dialects=endpoint.dialects))
        ))
    )


def _soft_tail(endpoint, quiet=0):
    """先行生成だけのための弱い定常音の確認。話者交代には使わない。"""
    detector = endpoint.quiet_speech
    if detector.split or len(detector.power) < 12:
        return False
    samples = list(detector.power)[-12:]
    low = 32768**2 * 10**(-48 / 10)
    if (max(samples) < 32768**2 * 10**(-42 / 10)
            and sum(samples) / 12 < low and max(samples[-4:]) < low):
        return True
    # 常時小さな音がある部屋向け。弱い一音・上昇する音と区別するため、VADの
    # 処理位置、直近160msの絶対音量と変動、最後の40msをすべて確認する。
    if (quiet < 200 or not endpoint.owner_b3 or not detector.model or detector.probability >= .50
            or len(detector.power) < 16 or not endpoint.last_loud_ms
            or detector.vad_through_ms < endpoint.last_loud_ms + quiet - 32
            or detector.snapshot_waiting(endpoint.last_loud_ms + quiet)):
        return False
    window = list(detector.power)[-16:]
    floor = sorted(window)[7]
    return (max(window) < min(32768**2 * 10**(-43 / 10), floor * 2.5)
            and sum(window) / 16 < 32768**2 * 10**(-46 / 10)
            and sum(window[-4:]) / 4 < floor * 1.5)


def short_request(endpoint, quiet):
    """短い依頼か独立した挨拶。第一声まで再発声を監視する場合の準備専用。"""
    return bool(
        endpoint.owner_b3 and endpoint.watch_before_playback and endpoint.owner_pause
        and not endpoint.prefix and not endpoint.segment_final and not endpoint.short_split
        and quiet >= 340 and endpoint.longest_break_ms < 400
        and re.fullmatch(r'(?:話して|答えて|教えて|続けて|選んで|してよ|もしもし|おはよう|こんにちは|こんばんは)'
                         r'[。！？?]', endpoint.interim)
        and (endpoint._quiet_tail() or _soft_tail(endpoint, quiet))
    )


def _before_playback(endpoint, quiet):
    # 再生前に監視中。仮案とその合成だけを許可し、新しい声が来たら失効させる。
    if not (endpoint.watch_before_playback and endpoint.owner_pause and not endpoint.prefix
            and quiet >= (240 if endpoint.longest_break_ms >= 900 else 120)):
        return False
    if unfinished_opening(endpoint) or (endpoint.brief_question and quiet < endpoint.dispatch_delay()):
        return False
    if short_request(endpoint, quiet):
        return True
    text = endpoint.interim
    if endpoint.hold_opening(quiet) and not (
            quiet >= 220 and utterance.SHORT_RESPONSE.fullmatch(text)):
        return False
    if not endpoint._quiet_tail() and not (quiet >= 180 and _soft_tail(endpoint, quiet)):
        return False
    if _complete_tail(endpoint, preparing=True):
        return True
    if (len(text) < 12 or endpoint.last_loud_ms < 1200
            or utterance.REPAIR.search(text) or utterance.ENUMERATION.search(text)
            or utterance.HESITATION.search(text)
            or re.search(r'例えば|たとえば|続けるから|まだ話|それとも|綴り|番号は', text)):
        return False
    # 伝聞を言い切った「〜んだって。」と、話題を出しただけの「〜って。」を区別する。
    # 文末記号のない確認は、語尾が明示されている場合だけ。録音停止には使わない。
    if (quiet >= 240 and endpoint.last_loud_ms >= 1500
            and not utterance.open_sequence(text.rstrip('。！!'))
            and not re.search(r'なんだって|何だって', text)
            and re.search(r'(?:[たるい]んだって[。！!]|だよね|ですよね|だね|でしょ)$', text)):
        return True
    # 「～なんだけども。」など、言い切りと継続の両方になり得る長い補足。
    # 待機・列挙・引用・訂正・言いかけの扱いは変えない。
    return quiet >= 300 and text.endswith(('けども。', 'けれども。', 'んだけど。', 'ですけど。'))


def snapshot_dispatch_due(endpoint, end_ms):
    """本人用の全文認識と直近の無音（通常120ms、再開時240ms）が一致した時点で生成だけを許す。"""
    voice = endpoint.last_loud_ms
    detector = endpoint.quiet_speech
    # 再開時は前置きが一致し、付け足した発声だけでも判定できるときに限る。
    if endpoint.prefix and (
        not endpoint.owner_resume
        or not endpoint.interim.startswith(endpoint.prefix)
        or len(endpoint.interim[len(endpoint.prefix) :].strip()) < 5
    ):
        return False
    return bool(
        endpoint.owner_b3
        and (endpoint.owner_pause or endpoint.owner_resume)
        and voice
        and voice >= 320
        and end_ms - voice >= (240 if endpoint.prefix else 120)
        and not endpoint.short_split
        and not endpoint.segment_final
        and endpoint.snapshot_ms is not None
        and voice <= endpoint.snapshot_ms <= end_ms
        # VADの残響が続く場合も、直前まで発声と分かり、実音の無音が
        # 連続している場合だけ準備する。終話には従来のVAD条件を使う。
        and detector.model
        and (detector.probability < 0.20 or endpoint.last_loud_speech)
        and not detector.snapshot_waiting(end_ms)
        and (detector.last_impulse_ms or 0) <= endpoint.snapshot_ms
        and endpoint._dispatch_text()
        and ((endpoint.monitored and endpoint._quiet_tail())
             or _before_playback(endpoint, end_ms - voice))
    )


def dispatch_text(endpoint):
    if not endpoint.interim.startswith(endpoint.prefix):
        return False
    extra = endpoint.interim[len(endpoint.prefix) :].strip()
    # 待機・独り言・呼び掛けだけのときは引き続き聞く。引用や保護対象は
    # VoiceLead.preview と送信直前の照合でも除外する。
    return bool(
        extra
        and turn_cue(endpoint.interim) != 'wait'
        and not endpoint._pause_pending(extra)
        and not utterance.thinking_only(extra)
        and not utterance.opening_only(extra)
        and not re.search(
            r'[「」『』“”"]|まだ続|まだ話して|取り消|考え中|言いかけ|言い直|'
            r'(?:^|[。、!?！？,\s]|ちょっと|少し)まって|'
            r'(?:聞き|話し|質問し|相談し)たい(?:んだ)?けど[。！？!?]*$',
            extra,
        )
    )


def pause_pending(text):
    return bool(re.search(r'(?:えー*っ?と|うー*ん|あの[ーね]?|まだ話してる|続けるから)[。！？!?…]*$', text))


def _answered_question(text):
    # 語尾の「かな」だけで独り言とは決めない。対象がある完結した問いに限る。
    tail = re.split('[。！？!?]', text.rstrip('。！？!? '))[-1].strip()
    return bool(
        len(tail) >= 8 and text.endswith(('。','？','?'))
        and re.search(r'(?:かな|だろう|だっけ)$', tail)
        and re.search(r'[一-龯ァ-ヶa-zA-Z]', tail)
        and not re.search(r'どうしよう|どこまで|考え|言おう|なんだっけ|何だっけ|'
                          r'何ていう|迷って|途中|まだ|どう言|何を話|なにを話|それとも', tail)
    )


_RESTATE = re.compile(
    r'(?:それ|そこ|今の(?:話|説明|返事|答え)?|その(?:話|説明|返事|答え))を'
    r'(?:もっと)?(?:短く|簡潔に|一言で|ひとことで|分かりやすく|わかりやすく)'
    r'(?:言って|説明して|まとめて|教えて)(?:よ|ね|ください)?[。！!]'
)


def _style_request(text):
    """口調、対象、依頼の順で一文が閉じたときだけ。引用・修正や二つ目の依頼を除く。"""
    style = _STYLE_PREFIX.match(text)
    if not style:
        return False
    task = text[style.end():].lstrip('、, ')
    return bool(
        re.fullmatch(r'[^、,。！？!?…]{2,26}(?:を言って|に誘って|に挨拶して|に伝えて|を励まして)[。！!]', task)
        and not re.search('例えば|たとえば|もう一つ|まだ|それから|あとで|から先|言ってから|って言って', task)
        and not utterance.REPAIR.search(task)
        and not utterance.ENUMERATION.search(task)
        and not utterance.HESITATION.search(task)
    )


def complete_handoff(endpoint, end_ms, draft=None):
    """実際に再生前の監視がある場合の、言い切り後の入力停止だけを判定する。"""
    voice = endpoint.last_loud_ms
    if not (endpoint.owner_b3 and endpoint.watch_before_playback and endpoint.owner_pause
            and not endpoint.prefix and voice and voice >= 600 and endpoint.pause.active
            and endpoint.longest_break_ms < 1100 and not endpoint.short_split
            and endpoint.snapshot_ms is not None and endpoint.changed_at is not None):
        return False
    detector = endpoint.quiet_speech
    quiet = end_ms - voice
    if (quiet < max(800, endpoint.silence_ms, endpoint.longest_break_ms + 350)
            or end_ms - endpoint.changed_at < 260
            or endpoint.owner_floor_ms > 1600
            or (detector.last_impulse_ms or 0) > endpoint.snapshot_ms
            or detector.vad_through_ms < end_ms - 32
            or detector.last_possible_voice_ms > end_ms - 500
            or not endpoint._quiet_tail()
            or not endpoint._dispatch_text()):
        return False
    text = endpoint.interim
    # 「言って」だけでは接続中にもなる。対象・言い換え方・依頼が一文で
    # 閉じた場合だけ、通常の長い待ちを、全文と合成済み音声の照合で短縮する。
    if endpoint.owner_floor_ms == 1600 and (_RESTATE.fullmatch(text) or _style_request(text)):
        return bool(
            draft and 1100 <= quiet < 1600 and 1000 <= voice < 12000
            and endpoint.longest_break_ms < 500
            and (draft.private_buffered_for(text, voice) or draft.prepared_for(text, voice))
        )
    # 一般の列挙は閉じない。「A、それともBにしようかな」のような二択が完結し、
    # 同一の全文と声の位置に対する生成と合成の両方が済んでいる場合だけ。
    if 'それとも' in text and contextual_draft(text):
        return bool(
            draft and 1150 <= quiet < 1600 and 1500 <= voice < 12000
            and endpoint.longest_break_ms < 500
            and re.search(r'[、,。？！!?]\s*それとも', text)
            and not re.search(r'一つ目|二つ目|三つ目|まず|どうしよう|考えて|続き|選択肢|悩ん', text)
            and draft.generated_for(text, voice)
            and (draft.private_buffered_for(text, voice) or draft.prepared_for(text, voice))
        )
    if not _complete_tail(endpoint):
        return False
    # 終わりにも思案にもなる語尾、または通常なら1.6秒待つ文。声と本文を
    # 照合した完成済みの返答があり、音声まで用意できた時だけ引き渡す。
    question = _answered_question(text)
    if endpoint.owner_floor_ms == 1600 or question or voice >= 15000:
        return bool(
            draft and (1150 if question and voice < 12000 else 1300) <= quiet < 1600
            and endpoint.longest_break_ms < 700
            and 10 <= len(text) < 120 and voice < 20000
            and (question or (not utterance.THINKING.search(text) and utterance.finished_thought(text)))
            and draft.generated_for(text, voice)
            and (draft.private_buffered_for(text, voice) or draft.prepared_for(text, voice))
        )
    if utterance.closed_question(text, resumed=False) or utterance.INVITE.search(text):
        return quiet >= max(800, endpoint.owner_floor_ms)
    # 長い説明と短い名詞句は通常の規則を優先する。
    if (len(text) < 8 or voice >= 15000 or len(text) >= 120
            or utterance.THINKING.search(text) or not utterance.finished_thought(text)):
        return False
    return quiet >= max(1000, endpoint.owner_floor_ms)


def pause_handoff(endpoint, end_ms, draft):
    """録音を閉じる条件は生成開始と独立。現在の音声と全文で改めて確認する。"""
    if (
        not endpoint.last_loud_ms
        or end_ms - endpoint.last_loud_ms < 1350
        or not endpoint._pause_covered(end_ms)
        or not endpoint._snapshot_ready(end_ms, preparing=True)
        or not endpoint.interim.startswith(endpoint.prefix)
    ):
        return False
    quiet = end_ms - endpoint.last_loud_ms
    if quiet < max(endpoint.silence_ms, endpoint.tail_delay or 0, endpoint.longest_break_ms + 200):
        return False
    extra = endpoint.interim[len(endpoint.prefix) :].strip()
    tail = extra.rstrip('。！？!? ')
    # 列挙・言い直し・考え中は、合成が済んでも従来の猶予を保つ。
    if (
        len(extra) < 5
        or turn_cue(endpoint.interim) == 'wait'
        or endpoint._pause_pending(extra)
        or utterance.thinking_only(extra)
        or utterance.opening_only(extra)
        or utterance.open_sequence(tail)
        or utterance.HESITATION.search(extra)
        or not (utterance.second_pause(extra) or utterance.owner_pause_ms(extra, endpoint.dialects))
        or endpoint.longest_break_ms >= 1600
        or utterance.ENUMERATION.search(extra)
        or utterance.REPAIR.search(extra)
        or utterance.THINKING.search(tail)
        or utterance.SPELLING.search(tail)
    ):
        return False
    # 長い説明や補足の「〜けども。」は準備を先行し、再開を監視しながら引き渡す。
    trailing = len(tail) >= 12 and extra.endswith(('けども。', 'けれども。'))
    if quiet < endpoint.owner_floor_ms and not (trailing and endpoint.owner_floor_ms == 1600):
        return False
    if not trailing and (utterance.CONTINUING.search(tail) or utterance.OPEN_CLAUSE.search(tail)):
        return False
    if quiet >= 1600:
        # 長い発話を再開した後の名詞句だけでは話者交代しない。送信は継続できる。
        if (
            endpoint.pause.resumed
            and not trailing
            and not endpoint.prefix
            and endpoint.last_loud_ms >= 15000
            and not (
                utterance.finished_thought(extra)
                or utterance.INVITE.search(extra)
                or re.search(r'(?:[るうくすた]|です|ます|ない)(?:よ|ね)?$', tail)
            )
        ):
            return False
        return bool(
            utterance.second_pause(extra)
            and (trailing or utterance.owner_pause_ms(extra, endpoint.dialects))
        )
    # 再生中も監視でき、同じ声・同じ案の検査済みPCMがある場合だけ残りを短縮する。
    return bool(
        endpoint.monitored
        and draft
        and endpoint.longest_break_ms < 900
        and endpoint.last_loud_ms < 15000
        and (trailing or utterance.finished_thought(extra))
        and draft.generated_for(endpoint.interim, endpoint.last_loud_ms)
        and (
            draft.private_buffered_for(endpoint.interim, endpoint.last_loud_ms)
            or draft.prepared_for(endpoint.interim, endpoint.last_loud_ms)
        )
    )


def closed_after_sound(endpoint, text):
    return bool(
        endpoint.owner_pause
        and endpoint.monitored
        and not endpoint.prefix
        and text.endswith(('。', '？', '！', '?', '!'))
        and turn_cue(text) != 'wait'
        and not endpoint._pause_pending(text)
        and not utterance.thinking_only(text)
        and not utterance.opening_only(text)
        and not re.search(r'(?:けど|から|途中|続く|まだ話して|言いかけ|待って)[。！？!?]*$', text)
    )


def hold_after_sound(endpoint, boundary):
    q = endpoint.quiet_speech
    return (
        endpoint.owner_pause
        and endpoint.snapshot_ms == boundary
        and not endpoint.segment_final
        and not endpoint.short_split
        and isinstance(q, QuietSpeech)
        and q.ambiguous_after(boundary)
    )
