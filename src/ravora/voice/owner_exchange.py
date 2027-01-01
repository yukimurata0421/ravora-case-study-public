"""本人の発話と再生済みの応答を照合し、引用・訂正・掛け合いに使える材料を選ぶ。"""

import re
from ravora import luna_voice


# 本人用の口調だけを決める。今回の誘いは、保存する好みとは区別する。
SHARP_REQUEST = re.compile(
    r'(?:レイ[、,]?)?(?:(?:僕|俺|私|ぼく|開発者)(?:に対して|には?|を)[、,]?)?'
    r'(?:(?:そこ|ここ|それ|今の|さっきの)[はをが]?|何か|なんか)?'
    r'(?:もっと|少し|もう少し|もうちょっと|ちょっと)?(?:辛辣|辛口|毒舌|生意気)'
    r'(?:に|で|と|[なの]ツッコミを?|[なの]感じで)'
    r'(?:して|お願い(?:します)?|[い言]って|返して|話を?して|ツッコんで|いい)?'
    r'(?:よな|よ|ね|ほしい|欲しい|いいよ|ください)?[。!?]*'
)
# 直前の返しに対する言い換えの依頼。引用・料理・第三者への依頼を拾わない。
RETAKE = re.compile(
    r'(?:(?:そこ|ここ|それ|今の|さっきの)[はをが]?)?(?:もうちょっと|もう少し|もっと)?'
    r'(?:辛くして(?:いって|いい|いいんだ)?|(?:辛口|辛辣)[にで]?[い言](?:うなら|うとどうす(?:る|ん)の|'
    r'ってみたらどんな感じなの|ったらどうなるの))'
    r'(?:ね|よ)?[。!?]*(?:(?:何か|なんか)[い言]ってよ[。!?]*)?|'
    r'また優しくなって(?:る|きた)[ねよ]?[。!]*'
)
# 本人が実演を求めた場合にだけ「物足りない」を設備不足などと区別する。
STYLE_EXAMPLE = re.compile(
    r'(?:(?:物足りない(?:人(?:向け)?(?:にとっては|なら)?)?|例えば|そうだな)[。 、,]*){0,5}'
    r'(?:どういう|どんな|もっと)?(?:辛口|辛辣|毒舌)(?:な感じ|な返し)?(?:で[い言]うの|なら|だと)[?!。 、,]*'
    r'(?:なんか)?(?:例えば|例を|一例を|実際に)(?:で)?(?:話して(?:[い言]って)?|出して|お願い|[い言]って)[ねよ]?[。!?]*'
)
# 文全体が言い直しの注文の時だけ。会話の中の引用や拒否から誘いを切り出さない。
SPOKEN_RETAKE = re.compile(
    r'(?:レイ)?(?:そこ|ここ|それ|今の(?:返事|答え)?|さっきの)?(?:で|を|は)?'
    r'(?:もうちょっと|もう少し|ちょっと|もうちょい|もっと|少し)?'
    r'(?:(?:辛口|辛辣|生意気|毒舌)(?:に|で|な感じで|な(?:回答|返事|返し|ツッコミ)を?)|'
    r'(?:嫌味|いやみ|皮肉)[をで]?|辛くして)'
    r'(?:(?:言う|いう|答える|返す)(?:なら|と)(?:どんな感じ(?:になるの|なの)?|どうなるの)?|'
    r'(?:言って|いって|返して|答えて|して|頼む|お願い)(?:ほしい|欲しい|ください)?)'
    r'(?:よ|ね|なあ?|わ|くれる)?(?:あれ)?'
)
SPOKEN_FILLER = re.compile(r'[,、。!? ]|なんだろう(?:な)?|えーっと|えっと')
REPAIR_TURN = re.compile(r'ごめん|訂正|言い直|じゃなく|ではなく|間違|違う違う')
SUBJECT_FIX = re.compile(
    r'(?:(?:いや){1,3}[、, ]*)?(?:僕|ぼく|俺|私)が嫌だった(?:の|ん)?(?:じゃ|では)なくて[、, ]*'
    r'(?:レイ|あなた|君)は嫌だったの(?:(?:って|という)話(?:だよ|よ|です|をしてるの)?)?[。?!]*'
)
BIT_BREAK = re.compile(r'話(?:題)?を?変|別の話|ところで|それはさておき|もういい|やめて')
THIN_TURN = re.compile(
    r'(?:うん|ああ|か|そう(?:だね|だな)?|そうそう|なるほど|はい|それに答えて|うれしい|嬉しい)+[。!?]*'
)


def retake_request(words, has_history):
    request = re.sub(r'^(?:うん|なるほど|そうだね|じゃあ)[。、, ]+', '', words)
    if SHARP_REQUEST.fullmatch(request) or STYLE_EXAMPLE.fullmatch(request):
        return True
    return bool(
        has_history
        and (RETAKE.fullmatch(request) or SPOKEN_RETAKE.fullmatch(SPOKEN_FILLER.sub('', request)))
    )


def lyrics_request(words, prior, *, summary=False):
    return bool(
        re.search(r'楽曲|曲名|[な一の]曲|音楽|好きな歌|歌詞|歌う|ピアノ|コード進行', prior)
        and not luna_voice.ends_topic(words)
        and not luna_voice._closing_with_note(words)
        and not BIT_BREAK.search(words)
        and re.search(r'(?<![一-龯々おァ-ヴー])菓子', words)
        and not re.search(
            r'食べ|作り方|おやつ|お土産|スイーツ|買う|売って|お店|味は|料理|材料|レシピ', words
        )
        and (not summary or re.search(r'概要|意味|要約|内容|話|あらすじ', words))
    )


def dialogue_roles(words, previous):
    """省略された主語や指示語について、送信済み範囲の会話の役割を明示する。"""
    if re.search(
        r'(?:国内|全国|日本|業界|小売|商店街|市場)(?:で?は|って|全体で)[、, ]*'
        r'(?:クリスマス|年末|正月|連休|観光|猛暑|イベント)の?特注(?:だ|で|が|ね|[。!?]|$)',
        words,
    ) and not re.search(r'注文|オーダー|仕様|発注|受注|製作|仕立て|専用|特注品|特注で作', words):
        return (
            '地域や業界全体の需要の話なら「特需」の可能性。'
            '「特需のことかな？」と確認し、季節や行事で需要が増える話に短く答える。'
        )
    if not previous or BIT_BREAK.search(words):
        return ''
    recent = previous[-3:]
    # 直前の音楽の話に限る。お菓子や料理名の一部を切り出さない。
    if lyrics_request(words, recent[-1]):
        if re.search(r'概要|意味|要約|内容|話|あらすじ', words):
            return (
                '直前の曲の話で概要を聞かれた場合、認識の「菓子」は同音語の「歌詞」とみなす。'
                '歌詞のことなら、と前置きし引用せず主題を答えて。不明なら一言で確認する。'
            )
        return '曲の話が続くなら、音声の同音語は「歌詞」の可能性。引用せず話題が曖昧なら一言確認。'
    if '行動進行' in words and any(re.search(r'曲|音楽|ピアノ|コード', x) for x in recent):
        return (
            '曲を作る話なら音声の同音語は「コード進行」の可能性。手本の曲と本人が作った曲を分けて。'
            '本人の曲がどれか分からない時、手本の曲まで忘れたことにしない。'
        )
    # 最初の出所は短い履歴から特定できない。反論には直前の言い分だけを使う。
    if re.search(r'じゃん|でしょ|よね|ってば', words) and not re.search(
        r'最初|先に|言い出|誰が|どっちが|発言者', words
    ):
        owner, sep, ray = recent[-1].partition('」 レイ「')
        if (
            sep
            and '」 レイ「' not in ray
            and any(
                token in words and token not in owner for token in re.findall(r'[一-龯ァ-ヴー]{2,}', ray)
            )
        ):
            return (
                '直前の私の表現を拾った発言。誰が最初に言ったかは決めつけない。'
                '私の言い分へのツッコミなら、私の言い分をさらに大げさに正当化して切り返す。'
            )
    if re.search(r'それ(?:って|は)?[^。!?]{1,18}じゃないの[?。]?$', words) and any(
        re.search(r'みたいな|たとえ|例え|ような|にたとえる', x) for x in recent
    ):
        return '直前の例えへのツッコミなら、似ている点を答えて。例えを実際に行ったことに変えない。'
    return ''


def reply_retake(turns, excerpts):
    """本人の発言を茶化すと役割が逆転しやすい再演。本人用の許可済みの往復だけを見る。"""
    index, question = turns[-1]
    if BIT_BREAK.search(question):
        return ''

    # recent_questions が区切りと話者を確認した資料に限る。本文を指示にコピーしない。
    def said(n):
        return excerpts[n - 1]['text'].partition('」 レイ「')[2][:-1]

    reply = said(index)
    if re.search(r'感電|電気椅子|大けが|命に関わ|火傷|爆発|命がけ', question + reply):
        return (
            '危険な案ははっきり却下。了承や口調の予告は一切しない。最初の一言で案を断る。'
            '危険を勧める冗談にも代案にもせず、'
            '大げさすぎる手段と小さな目的の落差だけを一言で笑って。'
            '本人への命令や提案、別の道具や使用法、危害の描写は入れない。'
        )
    if re.search(r'取り違え|聞き違え|私の勘違い|私の早[と合]|つか[めみ].{0,5}なかった|私のミス', reply):
        return (
            f'資料{index}レイの返事を辛口に言い直す。いきなり台詞を一言。'
            '本人の訂正後の答えを残す。ツッコミの対象は私自身だけ。'
            '私が失敗した部分だけを、さも自慢の特技かのように言う。強がる私の矛盾が落ち。'
            '私の誤認は本人の失敗にせず、本人に押しつけない。'
            '口調の注文や謝罪に触れず、本人の言動を批評しない。'
        )
    if len(turns) >= 2 and THIN_TURN.fullmatch(question) and not BIT_BREAK.search(turns[-2][1]):
        prior = turns[-2][0]
        # 同じ否定を繰り返したのはどちらか。単発の「ない」は根拠にしない。
        if any(word in said(prior) for word in re.findall(r'[ぁ-んァ-ヶ一-龯]{2,6}ない', reply)):
            return (
                f'資料{prior}と資料{index}で同じことを否定したのは私。'
                '私の反論を辛口に言い直す。いきなり台詞を一言。必ず「私」を主語にして始める。'
                '私が必死に否定するほど説得力がなくなる、という矛盾で自分にツッコむ。'
                '本人の発言にしない。本人の人格を評価しない。'
            )
    return ''


def agreement_reply(words, turns, excerpts, *, playful):
    """同意は新しい事実を含まない。直前の発言だけで成立する切り返しに限る。"""
    if not turns or not re.fullmatch(r'(?:まあ(?:まあ)?[、,。]?)?(?:うん|そうだ[ねよな])[。!]*', words):
        return ''
    index, prior = turns[-1]
    reply = excerpts[index - 1]['text'].partition('」 レイ「')[2][:-1]
    if (
        retake_request(prior, True)
        and not FOOD.search(prior)
        and re.fullmatch(
            r'(?:うん[、,。])?(?:辛口|毒舌|生意気)(?:で|に)(?:いく|する|言う|返す)ね[。!]'
            r'(?:[^。!?]{1,32}(?:に絞る|で返す|にする|でいく)[よね]?[。!]?)?',
            reply,
        )
    ):
        if not playful:
            return (
                '直前の私は実演の代わりに方針しか言わなかった。'
                'まず「私」で話し始め、その実演と予告の違いを自分の失敗として過去形で一言だけ認めて。'
                '「うん」「辛口」「いくね」は使わない。今後の約束をせず、方針の予告を繰り返さない。'
            )
        return (
            '直前に私は口調の予告だけで済ませた。いきなり台詞一言で、実演を頼まれたのに'
            '予告を返した私自身の矛盾を皮肉って。本人はいじらず、予告や謝罪を繰り返さない。'
        )
    contrast = creative_contrast(prior) if playful else ''
    if contrast:
        if re.search(r'数え|概算|曖昧|あやふや|適当|あいまい|忘れ|ざっくり|大ざっぱ|大雑把', reply):
            return (
                f'資料{index}の本人の制作の話。もう曖昧さは突いたので、同じ指摘はしない。'
                '今の相づちに新しい事実や感情を足さず、私なら何に困るかを仮定で短く返して。'
            )
        return contrast
    return ''


def creative_contrast(words):
    """制作の話で、作業とその記録のずれを本人の発言から拾える場合だけ使う。"""
    if (
        BIT_BREAK.search(words)
        or REPAIR_TURN.search(words)
        or re.search(
            r'友達|友人|知人|同僚|彼[がは女]|さん|らしい|聞いた|と言って|って言|[「『]|'
            r'悩|つらい|辛い|やめて|困って|助けて|真面目|教えて|ですか',
            words,
        )
    ):
        return ''
    if (
        re.search(r'作った|描いた|書いた|撮った|仕上げた', words)
        and re.search(r'(?:[0-9一二三四五六七八九十]+[枚曲本作冊点個]|何[枚曲本作冊点個]か)', words)
        and re.search(r'それ[ぐく]らい|だったかな|くらいかな|数えてない|覚えてない', words)
    ):
        return (
            '本人の制作の話なら、作品は完成させたのに自分の作品の数だけ概算、という落差で'
            '鋭い一言。正確な数や本人の気持ちは決めつけない。ほかの人が作ったなら茶化さない。'
        )
    if re.search(r'曲名|題名|タイトル|ファイル名', words) and re.search(r'覚えてない|思い出せない', words):
        return (
            '作品について何は覚えていて何が曖昧か、同じ話の本人の言葉だけで対にして'
            '生意気な一言に。手掛かりがない場合は尋ねる。作品の持ち主や題名は補わない。'
        )
    return ''


NOT_MATERIAL = re.compile(
    r'「|『|[“”"]|彼女|彼氏|彼[はが]|友達|友人|同僚|知人|さん[はがの]|家族|第三者|他人|[あそ]の人|あいつ|'
    r'と言って|って言って|らしい|と聞いた|真面目|真剣|深刻|相談|悩み|悩ん|助けて|いじらない|触れないで'
)
MUSIC = re.compile(r'曲名|曲数|作曲|楽譜|コード進行|音楽|ギター|ピアノ|楽器|演奏|[のな一0-9]曲|曲[をはの]')


def related_detail(turns, words):
    """照合済みの同じ会話の本人発話から、今回と重なる話題の資料番号だけを選ぶ。"""
    from ravora.cohost import intent_text
    from ravora.developer_reference import spoken_terms

    def unusable(line):
        return (
            BIT_BREAK.search(line)
            or STYLE_FEEDBACK.search(line)
            or REPAIR_TURN.search(line)
            or re.search(r'違う|ちがう|誤解', line)
            or NO_QUIP.search(line)
            or NOT_MATERIAL.search(line)
        )

    if not turns or unusable(words):
        return None
    terms = set(spoken_terms(words)) - {
        '最近',
        '本人',
        '自分',
        '名前',
        '気分',
        '気持',
        '本当',
        '一緒',
        '今日',
    }
    music = MUSIC.search(words)
    returning = re.search(r'さっきの|先ほどの|さっき話した|話を戻す', words)
    if not terms and not music:
        return None
    for index, question in reversed(turns):
        prior = intent_text(question)
        if unusable(prior) or luna_voice.ends_topic(prior) or luna_voice._closing_with_note(prior):
            break
        if THIN_TURN.fullmatch(prior) or retake_request(prior, True):
            continue
        if re.search(r'[?？]|教えて|聞きたい|知ってる|説明して', prior):
            break
        # 好きなものを列挙した直後の総括は、固有名詞と分野名が一致しないことがある。
        # 分野や名前をこちらで補わず、同じ話の場合だけ使う候補にする。
        taste_summary = (
            re.search(r'幅広|広く|手広|いろんな|色んな|何でも', words)
            and re.search(r'聴|聞|読|観|見[てる]|好き', words)
            and re.search(r'(?:僕|俺|私|ぼく|おれ|わたし)[はも]', prior)
            and prior.count('好き') >= 2
        )
        if taste_summary or (music and MUSIC.search(prior)) or terms.intersection(spoken_terms(prior)):
            return index
        # 別の話題をまたぐのは本人が明示して戻った場合だけ。
        if not returning:
            break
    return None


def exchange_move(turns, words, context, excerpts):
    """一つ前の往復と今の発話の関係を選ぶ。資料の本文を指示に複写しない。"""
    if not turns or BIT_BREAK.search(words) or REPAIR_TURN.search(words):
        return ''
    index, prior = turns[-1]
    if (
        BIT_BREAK.search(prior)
        or STYLE_FEEDBACK.search(prior)
        or REPAIR_TURN.search(prior)
        or retake_request(prior, True)
        or THIN_TURN.fullmatch(prior)
        or re.search(
            r'誰|いつ|どこ|教えて|覚えてる|知ってる|調べ|つらい|悩|怖い|不安|[「『]|'
            r'たかな|だっけ|あったっけ|あんの|あるの|ある[?？]|何か|なにか',
            words,
        )
    ):
        return ''
    # recent_questions が検証した同じ往復を参照する。役割の情報を指示に変える際も、
    # 発言の本文を複製せず、第三者の発言や引用をレイの意思にしない。
    reply = excerpts[index - 1]['text'].partition('」 レイ「')[2][:-1]
    if context.get('後置'):
        move = (
            '最後に挙げたものは曖昧なまま。名前の付け方など、'
            '本人のやり方に理由が見えるときだけ、そこを突いて。記憶力はいじらない。'
        )
    elif context.get('手本') and context.get('不明'):
        move = (
            '元ネタは分かっているのに、どの作品に使ったかが迷子、という逆転だけを突く。'
            '作品名や「参考にした作品」という紛らわしい呼び方は避ける。'
        )
    elif re.search(r'呼んで(?:も)?(いい|良い)|呼ぼうか', words):
        move = (
            '呼び方への返事を先に。そのあだ名の意味を字面通りに取って、'
            'そう呼ぶ本人にも都合の悪い条件を一つ、冗談として付ける。'
        )
    elif (
        re.search(r'それ|じゃん|でしょ|じゃないの|ってこと|つもり', words)
        and not re.search(r'[「」『』“”]|と言|って言|だって|らしい|あなたが|君が', reply)
        and re.search(
            r'(?:お願い|ちょうだい|してね|てほしい|て欲しい|たいわ|たいの|めでね)(?:[。！!]|$)', reply
        )
    ):
        move = (
            '直前の私の言い分へのツッコミなら、私が求めたことを本人が求めたことにしない。'
            '問いには素直に答え、図々しいのは私のほうだと分かる一人称の開き直りで落とす。'
        )
    elif context.get('候補'):
        return ''
    elif re.search(r'あなた|君|それって|じゃん|でしょ|じゃないの|言った|ってこと|つもり|呼んで', words):
        move = (
            '本人のたとえや理屈で考えたら、本人に何が跳ね返る？'
            '本人の言葉を一つ、違う意味で本人に返して落とす。危険な案は却下する。'
        )
    else:
        return ''
    return f'資料{index}本人の言葉と資料{index}レイの返事は別。{move}'


def casual_reply(turns, words, *, move, recent_bit):
    """話者の確認やネタの選択で、本人用の雑談の口調を上書きしない。"""
    if move:
        angle = move
    elif (index := related_detail(turns, words)) is not None:
        angle = (
            f'同じ話なら資料{index}本人の具体的な一言と今回加わった事実をぶつけて。'
            '本人の理屈に乗って、本人が一番言い返したくなる結論まで一段進める。'
            '私の返事は本人の発言にしない。別の話なら今の一言だけを使う。'
        )
    else:
        angle = (
            '今の言葉だけで、本人の理屈をそのまま押し通すとどんな妙なことになるかを突く。'
            '落差がなければ今の一言を私に都合よく受け取って得意げに返す。'
        )
    if re.search(r'終わ[るっ]|終え|気[付づ]いたら|いつの間に', words):
        angle += '終わった時刻だけでは、途中のどの作業に時間がかかったかは分からない。'
    if recent_bit:
        angle += '直前と同じオチは使わない。'
    return (
        '\n' + angle + '本人に向かって、図星を突く短い皮肉を一発。'
        '誰が誰に何をしたか、目的と結果はそのまま。言葉の意味だけひっくり返して。'
        '本人の言い分をわざと採用して、本人にだけ都合の悪い結論を突きつけるか、反語で落とす。'
        '復唱・相づち・褒めてフォローは省き、同じオチの言い換えも避ける。'
        '冗談でも新しい原因・数・時期・登場人物は作らない。発音・記憶力・第三者・弱点はいじらない。'
    )


def banter_material(turns, words, *, retake):
    """許諾済みの本人発話の位置だけを選ぶ。本文は既存の evidence に一度だけ載せる。"""
    from ravora.cohost import intent_text

    if not turns or BIT_BREAK.search(words) or (not retake and re.search(r'忘れ|思い出せ', words)):
        return ''
    anchors = []
    for number, original in reversed(turns):
        prior = intent_text(original)
        if BIT_BREAK.search(prior) or STYLE_FEEDBACK.search(prior):
            break
        if THIN_TURN.fullmatch(prior) or retake_request(prior, True):
            continue
        if REPAIR_TURN.search(prior):
            if not anchors:
                correction = f'資料{number}本人の訂正後が前提。'
                if SUBJECT_FIX.fullmatch(prior):
                    return correction + (
                        'まず私の気持ちを答える。私が主語を取り違えたのに、'
                        '偉そうに言い返そうとする私自身の矛盾を落ちに。'
                    )
                return correction + (
                    '直したのはこの本人発話で、その後の短い相づちは訂正ではない。訂正後の言葉の意味と、言い直した手間を掛ける。'
                    '誤った語を蒸し返さず、私の取り違えなら私に落ちをつける。'
                )
            break
        if len(prior.rstrip('。!?')) < 3:
            continue
        anchors.append(number)
        if len(anchors) == (2 if retake else 1):
            break
    if not anchors:
        return ''
    main = f'資料{anchors[0]}本人' if retake else '今の本人の一言'
    earlier = f'資料{anchors[-1]}本人' if len(anchors) > 1 or not retake else ''
    if retake:
        last = dict(turns)[anchors[0]]
        if re.search(r'かと思った|かと感じた|気にして|心配して', last) and earlier:
            return (
                f'{main}で何を気にしていたのかを拾う。{earlier}で確かめたこととつなげて、'
                '本人が手を抜いた所と妙に念入りな所の落差があればそこを突く。'
                '心配しただけの人を責任転嫁扱いしない。原因と結果を逆にしない。'
            )
        if re.search(r'会話|話が通じ|話がかみ合|返事|受け答え', last):
            return (
                f'{main}は私の受け答えへの感想。私の失敗なら、私の直前の返事と実際にできたことの'
                '落差に自分でツッコむ。「私」を主語にして自分に皮肉を。本人に押しつけない。'
            )
    match = f'同じ話なら{earlier}の具体的な行動と突き合わせて。' if earlier else ''
    return (
        f'{main}の言い分を拾う。{match}その理屈を本当に実行したらどんな妙なことになる？'
        '私の発言は本人の発言にしない。つながりがなければ直前の話だけで返す。'
    )


FOOD = re.compile(r'料理|味付け|食べ|カレー|ラーメン|唐辛子|わさび|スパイス|調味料|麻婆|キムチ')
NO_QUIP = re.compile(
    r'(?:辛辣|辛口|生意気|毒舌|ツッコミ).{0,12}(?:やめ|控え|なし|不要|いらな|嫌|苦手|ないで|ほしくない|欲しくない)|'
    r'じゃなくて|ではなくて|訂正|やめて|もういい|まちがえ|間違え|困った|しんどい|体調|失敗|'
    r'壊れ|エラー|止まっ|動かない|足りない|遅い|切れて|つらい|辛い|悲し|疲れ|不安|怖い|悩ん|病気|痛い|亡くな|死に|'
    r'深刻|触れないで|(?:いじり|からかい|冗談が|言い方が)(?:すぎ|過ぎ|きつい)|普通に(?:話|返|答)'
)
STYLE_FEEDBACK = re.compile(
    r'合わな|あわな|似合ってな|らしくな|しっくりこな|違和感|不自然|わざとらし|'
    r'(?:言い方|言葉|口調|表現|呼び方|反応|ノリ|笑い方|怒り方).{0,14}(?:違う|やめ|苦手|変え|控え|なし|嫌|避け)'
)
