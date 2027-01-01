"""呼びかけ、保留、取り消し、言い直しを区別する日本語の語尾判定。"""

import re

# 相手への短い評価。途中の相づちや、引用・自問は含めない。
_FEEDBACK = re.compile(
    r'(?:ちょっと|かなり|だいぶ|少し|ずいぶん|すごく|とても|本当に)'
    r'[^。？！!?「」]{1,14}(?:いよ|かったよ|すぎるよ|過ぎるよ|すぎたよ)$'
)


def feedback_ending(text):
    return bool(_FEEDBACK.search(text.rstrip('。！!')))


# 暫定的な生成開始の目安。終話や公開の許可には使わない。
REQUEST = re.compile(r'(?:くれる|ください|教えて|お願い|聞かせて|どう思う|いいよ|いいからね)[。？！!?]?$')
# 低い安定度でも仮案だけは作れる完結した呼びかけ。終話判定や採用には使わない。
DIRECT = re.compile(
    r'(?:てくれる|でくれる|もらえる|てほしい|て欲しい|ください|[てで]よ|'
    r'どう思う|どうですか|いいからね|[てで]るの[？?])[。？！!?]?$'
)
CLOSED = re.compile(
    r'(?:した|だった|ました|です|ません|[いだる]よ|しない[？?]|'
    r'[とど]いて|教えて|聞かせて|お願いします)[。？！!?]?$'
)

# STTが疑問符を句点にした場合でも、疑問詞と結びを一緒に判定する。
_QUESTION = re.compile(
    r'(?:どこまで|(?:どっち|どちら|何|なに|どう|どの|どんな|どこ|どれ)[^。？！!?]{0,24}'
    r'(?:良かった|よかった|面白かった|楽しかった|[たな]らいい|ばいい|いいと思う|選ぶ|後でいいよ|でしょうか|ですか|になりますか)|'
    r'のは(?:どっち|どれ|どちら)|どこで(?:使う|試す|やる|会う)|'
    r'[てで]くれない[？?]|[一二三123]つ[^。？！!?]{0,8}[てで]くれない|[てで]くれますか|[てで]ほしい|[てで]欲しい|'
    r'(?:し|作れ|でき)たりしない[？?]|[とど]いて|しなくていいからね|'
    r'(?:どっち|どちら|どれ)(?:がいい|にする|が好き)|選んで|聞かせて|'
    r'(?:どんな|そうな)感じ(?:が)?した|[てで]みて|[てで]もらえますか)[。？！!?]?$'
)


def asks_for_reply(text):
    return bool(_QUESTION.search(re.sub(r'\s+', '', text[-64:])))


# 呼びかけと、考え中・言い直しを分ける。疑問符だけで話者を交代しない。
_WAIT = re.compile(
    r'待って(?:ね|よ|ください|くれる|ほしい|もらっていい)?$|(?:えー*っ?と|あのー|うーん|やっぱり|いや|じゃなくて|というか|訂正)$'
)
_ADVICE = re.compile(r'(?:[ただ]方が|[ただ]ほうが|[てで]も)(?:いい|良い)(?:かな|ですか)$')
_ASK = re.compile(
    r'(?:[一二三123]つ|ひとつ|ふたつ|一言|だけ|候補|案|名前|言葉|理由|例|説明|お祝い|要約|紹介|提案)'
    r'[^。？！!?]{0,16}(?:して|出して|挙げて|付けて|つけて|言って|聞いて|書いて|褒めて|まとめて|答えて|直して|教えて|選んで)$|'
    r'(?:どこ|何|なに|どっち|どれ|どちら|いつ|誰|どう|いくつ|いくら|どのくらい)'
    r'[^。？！!?]{0,20}(?:する|しようか|かかる|かかってる|になる|にしよう|必要|です|でしょう|たい|がいい)$|'
    r'(?:どこ|どっち|どちら)(?:に|へ)(?:ある|いる|行く|向かう)(?:の|んですか)?$|'
    r'(?:何分|何円|何個|何人|何時|何回|いくら|いくつ|どれくらい|どのくらい)(?:なの|になるの|かな)?$'
)


OPEN_TAIL = re.compile(r'(?:どこまで|聞いて|聞かせて)[。！!]*$')
UNSETTLED_TAIL = re.compile(r'(?:して|[てで]みて)[。！!]?$')


def completed_alternative(text):
    """「それとも」で止まった途中認識と、二つ目の選択肢を言い切った全文を分ける。"""
    before, marker, after = text.rpartition('それとも')
    after = after.strip(' 、,。')
    return bool(
        marker
        and len(before.strip(' 、,。')) >= 4
        and 'それとも' not in before
        and len(after) >= 6
        and text.endswith(('。', '？', '?', '！', '!'))
        and (
            after.endswith(('?', '？'))
            or CLOSED.search(after)
            or re.search(r'(?:と思う|と思ってる|のかな|かもしれない)$', after)
        )
    )


def turn_cue(tail):
    """無音中の暫定的な判断。再発話・STTの訂正があれば現時点の末尾で再評価する。"""
    text = re.sub(r'\s+', '', tail[-80:]).rstrip('。？！!?…')
    if _WAIT.search(text) or text.endswith(('なくてもいいかな', '待ってもいいかな')):
        return 'wait'
    if feedback_ending(text):
        return 'feedback'
    if _ADVICE.search(text) or _ASK.search(text):
        return 'request'
    return ''


STOP_REQUEST = re.compile(
    r'(?:(?:やめ|止め)(?:よう|ておこう|とこう)(?:か|ね)?|(?:やめ|止め|中止し)て(?:ください)?|'
    r'ここまでにしよう(?:か)?|(?:答え|続け|話さ|聞か)なくていい(?:よ|からね)?)$'
)


def continuation_request(rest, *, stable, stop_only=False):
    """前半の依頼を手掛かりにせず、言い直した部分の完結だけを見る。"""
    text = re.sub(r'\s+', '', rest)
    if not stable and not text.endswith(('。', '！', '？', '!', '?')):
        return False
    tail = re.split(r'[。？！!?]', text.rstrip('。？！!?'))[-1]
    cue = turn_cue(tail)
    if (
        not tail
        or cue == 'wait'
        or '待って' in tail
        or OPEN_TAIL.search(tail)
        or re.search(r'[「」『』“”"]', text)
    ):
        return False
    if STOP_REQUEST.search(tail):
        return True
    return not stop_only and bool(
        DIRECT.search(tail) or (stable and (cue == 'request' or asks_for_reply(tail)))
    )


# 引用文そのものには答えない。短い作品名の外側に、対象と問いが揃う場合だけ。
_WORK_NAME = r'「[ぁ-んァ-ヶー一-鿿々A-Za-z0-9０-９・]{2,24}」'
_WORK_QUESTION = re.compile(
    r'[^「」『』“”"…（(。？！!?]{0,60}'
    rf'(?:{_WORK_NAME}(?:っていう|という|の))?{_WORK_NAME}'
    r'(?:っていう|という|って|の)?(?:えっと)?(?:[一-鿿ァ-ヶー]{2,6}の)?'
    r'(?:曲|歌|作品|本|小説|映画|ドラマ|アニメ|ゲーム)(?:を|は|って)?'
    r'(?:知って(?:い?る|ますか)|分かる|わかる)[？?]'
)


def named_work_question(text):
    if '「' not in text or len(text) > 120:
        return False
    compact_text = re.sub(r'\s+', '', text)
    return bool(
        _WORK_QUESTION.fullmatch(compact_text)
        and not re.search(
            r'待って|まって|引用|セリフ|台詞|例文|例えば|たとえば|独り言|まだ続|取り消|'
            r'言い直|訂正|じゃなく|ではなく|それとも|やめて|ください|してくれ',
            compact_text,
        )
    )


def resumed_conclusion(text):
    """B3の再発声後。待機や例示の続きに、新しい依頼か結論がある場合だけ。"""
    if (
        len(text) < 12
        or turn_cue(text) == 'wait'
        or re.search(r'[「」『』“”"…]|取り消|独り言|まだ続|まだ話|続けるから|まって|引用|台詞|例文', text)
    ):
        return False
    clean = text.rstrip('。！？!? ')
    if ('待って' not in clean and clean.count('例えば') == 1
            and not re.search(r'それとも|一つ目|二つ目|言い直|じゃなく|まだ考え|取り消', clean)
            and re.search(r'例えば[、, ]*どういう(?:こと|意味|場合)(?:だろう|ですか|なの)$', clean)
            and text.endswith(('?', '？'))):
        return True
    if '待って' in clean:
        return bool(
            clean.count('待って') == 1
            and '例えば' not in clean
            and re.search(
                r'待って[、,。 ]*(?:(?:それ|これ|そこ)を)?(?:調べ|教え|確認し|説明し|読み上げ)(?:ろ|て(?:よ|ほしい|ください)?)$',
                clean,
            )
        )
    return bool(
        len(clean) >= 40
        and clean.count('例えば') == 1
        and not re.search(r'それとも|次に|一つ目|二つ目|もう一つ|言い直|じゃなく', clean)
        and re.search(
            r'例えば.{24,}(?:分か[らん]ない|わか[らん]ない|できない|思ってる|と思う|思った)(?:わ|よ|ね|よね)?$',
            clean,
        )
    )


def contextual_draft(text):
    """例示後の問い、二択の結び、過去の説明。これだけで終話にはしない。"""
    if re.search(r'[「」『』“”"]|それから|この後|次[はに]|まだ話|まだ続|続けるから|まって|'
                 r'例文|引用|独り言|台詞|セリフ|訂正|取り消|やっぱり|ではなく|言い直', text):
        return False
    parts = re.split('たとえば|例えば', text)
    if 'じゃなく' in text:
        # 一度の言い直しに続き、置換先を含む説明を過去形で言い切った時だけ。
        before, marker, after = text.partition('じゃなくて')
        return bool(
            marker and before and len(parts) == 1 and text.count('じゃなく') == 1
            and not re.search(r'待って|それとも|まだ|考え中|やめて|…', text)
            and re.fullmatch(r'[、, ]*[^。!?！？]{8,}(?:でした|ました|かった|だった)[。！!]', after)
        )
    if 'それとも' in text:
        # 「それとも」だけや三つ目の列挙を除く。後半に選ぶ対象と結びが両方必要。
        if (len(parts) > 2 or text.count('それとも') != 1 or '待って' in text
                or re.search(r'考え中|迷って|まだ|言い直|もう一つ|やめて|…', text)):
            return False
        left, _, choice = parts[-1].partition('それとも')
        return bool(
            len(left.strip(' 、,。！？!?')) >= 3
            and re.fullmatch(r'[、, ]*[^。、,？！!?]{2,36}(?:にしようかな|にするのはどう|がいいかな|'
                             r'がいいですか|にしようか|どっちがいい|どちらがいい)[。？?]', choice)
        )
    if '待って' in text:
        if len(parts) != 1 or text.count('待って') != 1:
            return False
        story = re.search(r'[一-龯ァ-ヴー]を待ってい?たら[、, ]*(.{6,})$', text)
        return bool(story and re.search(r'た(?:んだ|よ|ね|な|なあ)?[。！!]$', story[1]))
    if len(parts) != 2:
        return False
    # 区切りに使う句点と、疑問の語尾に付いた句点を分ける。
    split = re.sub(r'。(?!$)|,', '、', parts[1].strip('、, '))
    example, sep, question = split.rpartition('、')
    # 口頭の好みの質問は末尾が「？」から「。」に変わる場合がある。
    # 「どんな〜が好きか考え中」など続きのある文は対象外。
    return bool(sep and len(example) >= 3 and len(question) >= 6
                and (question.endswith(('？', '?'))
                     or re.fullmatch(r'(?:どんな[^。！？?]{1,32}|何|なに|どちら|どっち)が好き(?:ですか)?。', question))
                and re.search('どんな|何を|なにを|どちら|どっち|どう思|何が|なにが', question))


def explained_example(text):
    """本人用の無音中だけ。話の途中に例を挟み、自分の判断まで述べた全文。"""
    if (
        len(text) < 40
        or text.count('例えば') != 1
        or re.search(
            r'「|」|『|』|["“”]|訂正|取り消|言い直|やっぱり|まだ続|まだ話|それとも|'
            r'続けるから|例文|台詞|セリフ|独り言|ちょっと待|まって|じゃなく|ではなく',
            text,
        )
    ):
        return False
    # 「判定を待って直列にする」のような動詞だけ除外。待機の指示は一つでも残れば保留。
    if '待って' in re.sub(r'を待って(?=から|次|順|直列|処理|開始|送|実行|判断|決め)', '', text):
        return False
    example = text.rpartition('例えば')[2].strip('、, ').rstrip('。！？!?')
    # 例示そのものが一文で終わるときは、その続きを待つ。
    first, stop, tail = example.rpartition('。')
    if not stop or len(first) < 3 or len(tail) < 6:
        return False
    # 例の説明を言い切った後、同じ入力で別の明確な依頼まで続けた場合も全文を作り直す。
    if DIRECT.search(tail) or REQUEST.search(tail):
        return True
    return bool(
        re.search(
            r'(?:わけ|ということ|ってこと|感じ[かだ]|思ったんだ|考えたんだ|[てで]い?る|んだよ|ですよ|なんだ)'
            r'(?:よ|ね|な)?[。！？!?]?$',
            tail,
        )
    )
