"""日本語の途中認識から、言い切り・保留・言い直しの内容を識別する。"""

import re
import unicodedata

from ravora.voice.intent import (
    asks_for_reply,
    continuation_request,
    turn_cue,
)
from ravora.voice_clauses import (
    dialect_question,
    local_invitation,
    local_question,
)

INVITE = re.compile(
    r'(?:ください|くれる|もらえる|お願い|聞かせて|教えて|どう思う|どうかな|'
    r'できますか|てほしい|て欲しい|どうですか|どうする|いいですか)(?:よ|ね|かな)?[。！!？?]?$'
)
THINKING = re.compile(r'(?:っけ|だろう|かな|よね|というか|待って(?:よ|ね)?|なくてもいい)[。？?…]*$')
CONTINUING = re.compile(
    r'(?:えー*っ?と|あの[ーね]?|うーん|その|つまり|けど|だけど|'
    r'途中|から|ので|とか|例えば|それで|待って(?:ね|よ)?|[をがはもとに、,])[。！!…]*$'
)


def reply_boundary(text, *, continuation=False, dialects=()):
    """監視を継続できるときの、相手に返答を求める語尾。引用や保留は優先して待つ。"""
    recent = re.sub(r'\s+', '', text[-64:])
    tail = re.split(r'[。！？!?]', recent.rstrip('。！？!?'))[-1]
    if (
        not tail
        or len(recent) < 5
        or CONTINUING.search(tail)
        or re.search(r'[「」『』“”"]', recent)
        or re.search(r'例文|引用|台詞|セリフ|独り言|例えば|それとも|待って', tail[-32:])
        or re.search(r'(?:どこ|どの辺|どのへん|どのあたり)まで$|なくてもいい$|っけ$', tail)
    ):
        return False
    cue = turn_cue(tail)
    invited = local_invitation(tail)
    if cue == 'wait' or (THINKING.search(tail) and not invited and cue != 'request'):
        return False
    if continuation:
        # 発話を取り消した後は、訂正部分だけで完結することが必要。
        return continuation_request(recent, stable=True)
    if invited or local_question(tail) or cue == 'feedback' or dialect_question(tail, dialects):
        return True
    if re.search(
        r'(?:どう|どんな|どの|何|いつ|誰|どれ|どっち|どちら|どこ|いくら|いくつ)'
        r'[^、,]{0,20}(?:だった|でした|なの|してる)$',
        tail,
    ):
        return True
    if re.search(r'(?:でしょうか|ますか|ですか|ませんか|お願いします|[てで]ください)$', tail):
        return True
    # 「して」「どうかな」「聞かせて…」だけで区切らない。依頼や対象が明らかな場合に限る。
    if tail.endswith(('して', 'みて', '聞いて', '聞かせて')):
        return bool(re.search(r'(?:を|だけ|詳しく|もう(?:一|1|いっ)(?:度|回|かい))聞かせて$', tail))
    return bool(
        cue == 'request'
        or INVITE.search(tail)
        or asks_for_reply(recent)
        or re.search(r'(?:[てで]よ[。？！!?]?|[てで]るの[？?])$', recent)
    )


# 助詞や列挙の途中には、Nanoが文末記号を補った場合にもすぐ答えない。
OPEN_CLAUSE = re.compile(
    r'(?:けれども?|けども?|だし|たり|なら|って|という|とか|それと|それから|あと|まず|または|あるいは|'
    r'たとえば|一方で|について|に関して|ついでに|にして|ながら|として|ですが|つ目は?|番目は?|'
    r'とき|[うくぐすつぬぶむるいなたの]時|場合|としたら|とすると|とすれば|[、,・:：/／〜…]|[-ー]{2,})$'
)
HESITATION = re.compile(
    r'(?:何|なん)て(?:い|言)うん?だろう|(?:ちょっと)?(?:待って|まって)|独り言|例文|引用|セリフ|台詞|それとも|'
    r'どうしよう|考え中|まだ続|言いかけ|言い直|取り消|やめて|どこまで|どの(?:辺|へん|あたり)まで'
)
REPAIR = re.compile(r'(?:じゃなく(?:て)?|ではなく(?:て)?|訂正|言い直し|やっぱり|違う[、,])')
ENUMERATION = re.compile(
    r'(?:^|[、,。！？!?])(?:まず|次は|次に|それと|(?:第)?[一二三四五六七八九十\d]+(?:[つ個点項番]目?|番目))'
)
# 明示された問いと保留すべき単独の「どうだろう」を区別する。
PROPOSAL = re.compile(r'(?:のは|のって|案は|案って|なら|たら|では)どうだろう$')
WAIT_QUESTION = re.compile(r'(?:何|なに|誰|だれ)を待ってい?る(?:の|と思う)?$')
SPELLING = re.compile(
    r'(?:[A-Za-z0-9]|エー|ビー|シー|ディー|イー|エフ|ジー|エイチ|アイ|ジェイ|ケー|エル|エム|エヌ|オー|'
    r'ピー|キュー|アール|エス|ティー|ユー|ブイ|ダブリュー|エックス|ワイ|ゼット|ゼロ|いち|にい|さん|よん|'
    r'ごー|ろく|なな|はち|きゅう)[、。・.‐—−\-/]*$'
)


def open_sequence(text):
    # Nanoは綴りを英字・カナ・区切り記号の混在で返す。句点をまたぐ末尾も見る。
    if SPELLING.search(text) or re.search(r'(?:番号|綴り|スペル|英語で|記号|読み方)(?:は|だと)?$', text):
        return True
    clauses = re.split(r'[。!?]', text.rstrip('。!?'))
    if len(clauses) > 1 and len(clauses[-1]) <= 6:
        if CONTINUING.search(clauses[-2]) or OPEN_CLAUSE.search(clauses[-2]):
            return not INVITE.search(clauses[-1])
    return False


def owner_pause_ms(text, dialects=()):
    """本人用Nano。原則700 ms。継続の証拠がある場合は従来の長い猶予を残す。"""
    compact = re.sub(r'\s+', '', unicodedata.normalize('NFKC', text))
    tail = re.split(r'[。！？!?]', compact.rstrip('。！？!?'))[-1]
    if (
        len(tail) < 3
        or turn_cue(tail) == 'wait'
        or re.search(r'[「」『』“”"…（(]', compact)
        or HESITATION.search(tail)
        or OPEN_CLAUSE.search(tail)
        or CONTINUING.search(tail)
        or re.search(
            r'(?:えー*っ?と|えー+|あー+|うー*ん|そうだなあ?|だろうなあ?|なくてもいい|の途中)$', tail
        )
        or open_sequence(compact.rstrip('。!?'))
    ):
        return None
    proposal = PROPOSAL.search(tail)
    question = compact.endswith(('？', '?')) and len(tail) >= 4
    if REPAIR.search(compact):
        # 新しい節まで揃った言い直しだけを扱う。話し直しで別の入力に移った場合は対象外。
        rest = REPAIR.split(compact)[-1].lstrip('て、,。').rstrip('？?。！!')
        if len(rest) >= 8 and (
            proposal
            or (
                question
                and not THINKING.search(tail)
                and re.search(r'(?:の|ますか|ですか|くれる|いい)$', tail)
            )
        ):
            return 1050
        return None
    agreement = len(tail) >= 6 and (
        tail.endswith('よね') or re.search(r'と(?:嬉しい|うれしい|助かる|ありがたい)かな$', tail)
    )
    if THINKING.search(tail) and not (agreement or proposal):
        return None
    # 完結した依頼でも例示や項目の読み上げ中なら従来の保留を優先する。
    directed = reply_boundary(text, dialects=dialects)
    if ('例えば' in tail or 'たとえば' in tail or ENUMERATION.search(compact)) and not (
        directed or proposal
    ):
        return None
    if directed:
        return 360
    if question:
        return 420
    if agreement:
        return 900
    return 700


SCOPE_QUESTION = re.compile(
    r'どこまで(?:知ってる|知っている|分かる|わかる|覚えてる|覚えている|読める|見える)(?:の|んですか)?$'
)
NAMED_REQUEST = re.compile(
    r'(?:レイ|れい|Ray)[、,]?(?:笑って|怒って|驚いて|喜んで|泣いて|楽しんで)[。!?！？]?', re.I
)


def complete_revision(text):
    """訂正の語だけでなく、置き換え後の依頼や述語までそろったか。"""
    if (
        not text.endswith(('。', '?', '？'))
        or HESITATION.search(text)
        or re.search(r'[「」『』“”"…（(]|例えば|たとえば|(?:訂正|言い直|それとも)', text)
        or ENUMERATION.search(text)
        or len(REPAIR.findall(text)) != 1
    ):
        return False
    # 人物を先に指定し、末尾で相手側を除く倒置は、それだけで対象が一意。
    # 「昨日じゃなくて。」のような置換先が不明の訂正では使わない。
    if re.fullmatch(
        r'(?:あ[、,]?)?(?:(?:レイ|れい|あなた)(?:のこと|の話)?(?:だよ|です|ね)[。、,]\s*'
        r'(?:僕|俺|私|開発者)|(?:僕|俺|私|開発者)(?:のこと|の話)?(?:だよ|です|ね)[。、,]\s*'
        r'(?:レイ|れい|あなた))(?:じゃなくて|ではなくて)。',
        text,
    ):
        return True
    revised = REPAIR.split(text)[-1].lstrip('、,。 ')
    return (
        len(revised) >= 10
        and not open_sequence(revised.rstrip('。?？'))
        and bool(
            re.search(
                r'(?:と思う|ですか|でしょうか|できる|してほしい|ほしいです|ください|でいい)[。?？]$',
                revised,
            )
        )
    )


def resumed_focus(prefix, text):
    """話し直し後の完結した問い、または短い言い直しの反復だけ。保留依頼には応じない。"""
    if (
        not prefix
        or not text.startswith(prefix)
        or HESITATION.search(text)
        or re.search(r'[「」『』“”"…（(]|例えば|たとえば|訂正|言い直', text)
    ):
        return False
    rest = text[len(prefix) :].strip()
    if resumed_question(rest) and re.search(r'(?:ない|ある|ますか|の|なの|いい|ですか)[?？]$', rest):
        return True
    return bool('ごめん' in rest and re.search(r'[。、,]\s*([ァ-ヶー]{3,14})[、,]\s*\1。$', rest))


def context_question(text, *, modified_noun=False):
    """語尾だけでは独り言や継続と区別できない問い。疑問符だけでは許可しない。"""
    compact = re.sub(r'\s+', '', unicodedata.normalize('NFKC', text))
    if not modified_noun and NAMED_REQUEST.fullmatch(compact):
        return True
    if (
        not compact.endswith('?')
        or ENUMERATION.search(compact)
        or REPAIR.search(compact)
        or re.search(r'[「」『』“”"…（(]|例えば|たとえば', compact)
    ):
        return False
    tail = re.split(r'[。!?]', compact[:-1])[-1]
    if len(tail) < 5 or turn_cue(tail) == 'wait' or open_sequence(compact[:-1]):
        return False
    # 「何を待っている？」の動詞用法だけを待機指示から区別する。
    if HESITATION.search(SCOPE_QUESTION.sub('', WAIT_QUESTION.sub('', compact[:-1]))):
        return False
    # B3 の監視付き短文。修飾語と具体的な名詞が揃った「最近好きな映画は？」のような
    # 問いに限る。単なる話題提示、複数の節、考え中の言葉は従来どおり待つ。
    if modified_noun:
        return bool(
            len(compact) <= 28
            and not re.search(r'えっと|えーと|あのー|うーん|考え|まだ|続け|たしか|もしかして', compact)
            and re.fullmatch(r'[^。、,!?:：]{2,18}[一-龥][ぁ-ん]{0,2}[いなるた][一-龥ァ-ヶ]{1,8}は\?', compact)
        )
    return bool(
        WAIT_QUESTION.search(tail)
        or SCOPE_QUESTION.search(tail)
        or re.search(r'(?:が|は|て|じゃ)ないかな$', tail)
        or re.search(r'(?:どういう|どんな|何|なぜ|どうして|誰|どこ|いつ)[^、,]{1,18}だろう$', tail)
        or re.search(r'[一-龥ァ-ヶA-Za-zぁ-ん]の[一-龥ァ-ヶA-Za-z]{1,12}は$', tail)
    )


def opening_only(text):
    """相槌・話題の導入だけで先行枠を使わない。確定時の応答は通常どおり。"""
    words = re.sub(r'[、,。.!！\s]', '', text)
    return bool(
        re.fullmatch(
            r'(?:(?:ああ|あー|うん|はい|ええ|そうか|まあ)?(?:なるほど(?:ね|な)?|そうだね)|'
            r'(?:ああ|あー|うん)?そう(?:わかった|分かった)|[^。!?？]{1,10}ってさ[あぁー]?)',
            words,
        )
    )


def brief_agreement(text):
    """文が閉じている肯定だけ。話題を出しかけた語尾とつなぎ声は区別する。"""
    return bool(re.fullmatch(r'(?:ああ|あー|うん|はい|ええ)?[、,]?(?:そうだね|なるほどね)[。！!]', text))


SHORT_RESPONSE = re.compile(
    r'(?:おはよう(?:ございます)?|こんにちは|こんばんは|どうもありがとう|そうそう(?:そう)*|その通り|しょうがない(?:ね|っしょ)?|まあいいや)[。！!]'
)

CLEAR_BACKCHANNEL = re.compile(r'うん[、,]?(?:まあ[、,]?)?そうだな[。！!]')
SHORT_WHY = re.compile(r'(?:なんで|何で|どうして|なぜ)[。?？]')


def finished_thought(text):
    """言い切った文にかかる短い補足と、新しい節の出だしを区別する。"""
    compact = re.sub(r'\s+', '', unicodedata.normalize('NFKC', text))
    if (
        turn_cue(compact) == 'wait'
        or REPAIR.search(compact)
        or HESITATION.search(compact)
        or ENUMERATION.search(compact)
        or re.search(r'例えば|たとえば|それから|まだ話|続けるから', compact)
    ):
        return False
    if (
        SHORT_RESPONSE.fullmatch(compact)
        or closed_acknowledgment(compact)
        or CLEAR_BACKCHANNEL.fullmatch(compact)
    ):
        return True
    parts = re.split(r'[。!?]+', compact.rstrip('。!?'))
    tail = parts[-1]
    # 倒置は修飾先も必要。「明日のために。」や「これから。」だけでは閉じない。
    if (
        len(parts) > 1
        and re.fullmatch(
            r'昔|以前|最近|昨日|今日|先週|去年|この前|(?:前|近く|地元|ここ|そこ|家)に(?:ね)?|(?:私|僕|俺|自分|あなた)のために',
            tail,
        )
        and re.search(r'(?:た|る|ない|ある|です|ます|して)(?:んだ)?(?:よ|よね|ね)?$', parts[-2])
    ):
        return True
    # 相手に選択を求める質問と独り言を分ける。条件を述べているだけの「なら」は対象外。
    if compact.endswith('?') and re.fullmatch(r'(?:何|なに|どれ|どっち|どちら)が(?:いい|良い)かな', tail):
        return True
    if OPEN_CLAUSE.search(tail) or CONTINUING.search(tail) or turn_cue(tail) == 'wait':
        return False
    return bool(
        (compact.endswith('?') and len(tail) >= 4 and not THINKING.search(tail))
        or re.search(r'(?:すごい|よかった|だった|だよね|でした|ました|だね|だよ|だっけ)$', tail)
    )


def thinking_only(text):
    """つなぎ声だけなら、同じ認識文で息継ぎしても下書きを消費しない。"""
    if CLEAR_BACKCHANNEL.fullmatch(re.sub(r'\s+', '', text)):
        return False
    words = re.sub(r'[、,。.!！\s]', '', text)
    return bool(
        re.fullmatch(r'(?:えー*っ?と+|あのー*|うー*ん|えー+|あー+)(?:ね|そうだな[あぁー]*)?', words)
    )


def second_pause(text):
    """遅い区切りでも、認識が声の末尾に追いついたら長文だけを理由に3秒待たない。"""
    compact = re.sub(r'\s+', '', unicodedata.normalize('NFKC', text))
    tail = compact.rstrip('。!?')
    if (
        len(tail) < 4
        or turn_cue(tail) == 'wait'
        or re.search(
            r'[「」『』“”"…（(]|待って|まって|独り言|引用|例文|台詞|セリフ|まだ続|言い直|取り消', compact
        )
        or REPAIR.search(compact)
        or ENUMERATION.search(compact)
        or re.search(
            r'(?:えー*っ?と|うー*ん|それと|それから|あと|まず|次に|という|じゃなくて|[、,・:：/／])$', tail
        )
    ):
        return False
    # 数字や一文字だけで渡さない。複数の文字を一区切り読んだ後も通常より長く待つ。
    if open_sequence(tail):
        return bool(re.search(r'(?:[A-Za-z][・.‐—−\-/]){2,}[A-Za-z]$', tail))
    return bool(compact.endswith(('?', '。', '!')) or tail.endswith(('けども', 'けれども', 'とか')))


def resumed_question(text):
    """取り消し後は新しい発話だけを見る。質問が終わり、続く補足も閉じた時だけ通常の猶予に戻す。"""
    part = re.sub(r'\s+', '', unicodedata.normalize('NFKC', text))
    # 「待って」で前の応答を止めた後に質問が続く場合。単独の待機指示には触れない。
    part = re.sub(r'^(?:ちょっと)?(?:待って|まって)[、,。]*', '', part)
    question, mark, rest = part.rpartition('?')
    if not mark or len(re.split('[。!?]', question)[-1]) < 5 or not second_pause(part):
        return False
    tail = (rest or question).rstrip('。!')
    if (
        OPEN_CLAUSE.search(tail)
        or CONTINUING.search(tail)
        or HESITATION.search(tail)
        or open_sequence(tail)
    ):
        return False
    return not rest or (rest.endswith(('。', '!')) and owner_pause_ms(rest) is not None)


def resumed_statement(text):
    """長い前置きの後に加えた短い文。待機や言い直しだけでは閉じない。"""
    part = re.sub(r'\s+', '', unicodedata.normalize('NFKC', text))
    if len(part) >= 40 or not part.endswith(('。', '!')):
        return False
    rest = re.sub(r'^(?:ちょっと)?(?:待って|まって)(?!くださ|下さい|ほし|欲し|もら|くれ)[、,。]*', '', part)
    tail = re.split(r'[。!?]', rest.rstrip('。!'))[-1]
    return (
        len(tail) >= 5
        and not THINKING.search(tail)
        and owner_pause_ms(rest) is not None
        and second_pause(rest)
    )


def postposed_request(text):
    """言い終えた依頼に受益者だけを付け足した形。修飾先のない「私のために」は除く。"""
    compact = re.sub(r'\s+', '', unicodedata.normalize('NFKC', text))
    return bool(
        len(compact) < 48
        and second_pause(compact)
        and not HESITATION.search(compact)
        and not re.search(r'例えば|たとえば|まだ話|続けるから|やめ|ないで', compact)
        and re.search(
            r'.{2,}(?:してよ|お願いね|教えてよ|作ってよ|聞かせてよ|見せてよ)[、,。]'
            r'(?:僕|俺|私|自分)のために[。!]$',
            compact,
        )
    )


QUOTED_NAME = re.compile(r'「[^「」『』。!?…]{1,48}」|『[^「」『』。!?…]{1,48}』')
DIRECT_QUESTION = re.compile(
    r'(?:知って(?:る|いる|い?ますか)|[分わ]か(?:る|りますか)|覚えて(?:る|いる|い?ますか)|'
    r'(?:何|なん|誰|どこ|いつ)だっけ)(?:の)?\?$'
)


def closed_question(text, *, resumed):
    """作品名の引用は外側の問いで判定。引用内の質問や未完の訂正は対象外。"""
    part = re.sub(r'\s+', '', unicodedata.normalize('NFKC', text))
    if not part.endswith('?') or re.search(r'例えば|たとえば|まだ話|続けるから', part):
        return False
    # 話し直しの冒頭で相手を止めてから、別の候補を明確に確認した場合のみ。
    if resumed:
        part = re.sub(
            r'^(?:(?:ちょっと)?(?:待って|まって)(?!くださ|下さい|ほし|欲し|もら|くれ|て|よ|ね)[、,。]*)+',
            '',
            part,
        )
    if HESITATION.search(part) or REPAIR.search(part) or ENUMERATION.search(part):
        return False
    outside = QUOTED_NAME.sub('題名', part)
    if not second_pause(outside):
        return False
    question = re.split('[。!?]', outside[:-1])[-1]
    if len(question) < 5 or turn_cue(question) == 'wait' or CONTINUING.search(question):
        return False
    return bool(
        DIRECT_QUESTION.search(question + '?')
        or (resumed and len(question) >= 8 and question.endswith(('じゃない', 'ではない')))
    )


def owner_floor(text, voiced, delay):
    """仮案を用意できても、別の判定経路で早く閉じてはいけない無音長。"""
    if quick_agreement(text, voiced):
        # 送信前の本人照合が速くても、その分だけ早く相手の発言を切らない。
        return 1100
    compact = re.sub(r'\s+', '', unicodedata.normalize('NFKC', text))
    # 短く名前や略称だけを復唱した直後は、疑問符が付いても説明が続き得る。
    # 資料取得と下書きは許し、照合が速く終わっても話を渡す時刻だけを守る。
    if (
        delay == 420
        and 0 < voiced <= 1200
        and re.fullmatch(r'[ァ-ヶー一-鿿々A-Za-z0-9・-]{4,8}\?', compact)
    ):
        return 900
    if delay in (360, 420):
        return 0
    sentences = re.split('[。!?]+', compact.rstrip('。!?'))
    tail = re.sub('[、,・]', '', sentences[-1])
    # 先行を控えた長い説明でも、最後が明確な問いなら以前からの依頼判定を使える。
    # この場合に新たな先行送信は許可しない。
    if delay is None and (
        resumed_question(compact)
        or (
            len(tail) >= 5
            and turn_cue(tail) != 'wait'
            and not re.search(r'[「」『』“”"…（(]|引用|例文|セリフ|台詞|独り言|それとも|取り消', compact)
            and not CONTINUING.search(tail)
            and not OPEN_CLAUSE.search(tail)
            and (INVITE.search(compact) or local_question(compact))
        )
    ):
        return 0
    # 言い切った後の短い挿入句には、新しい文の冒頭しか届いていないことがある。
    if len(sentences) > 1 and len(tail) <= 5 and not INVITE.search(tail):
        return 3000 if voiced >= 8000 or len(compact) >= 40 else 1600
    if delay is None:
        return 1600
    # 説明の一文には、息継ぎの後に条件や訂正が続く猶予を残す。
    return 1100 if delay == 700 and len(tail) >= 12 else 0


def quick_agreement(text, voiced):
    """短い同意で話し始めた場合。続きが来たら全文が変わり、通常の判定に戻る。"""
    return bool(voiced and voiced < 900 and brief_agreement(re.sub(r'\s+', '', text)))


def closed_acknowledgment(text):
    """短い同意と了解の組合せ。疑問・引用・言いかけは含めない。"""
    words = re.sub(r'\s+', '', unicodedata.normalize('NFKC', text))
    return brief_agreement(words) or bool(
        re.fullmatch(
            r'(?:うん|はい|そうだね|なるほど(?:ね)?)[、,]?(?:OK|オーケー|オッケー|了解|わかった|分かった)[。!]',
            words,
            re.I,
        )
    )


def buffered_statement(text):
    """先行音声と一致した文だけで使う。文末の修正が済んだ説明と従属節を区別。"""
    compact = re.sub(r'\s+', '', unicodedata.normalize('NFKC', text))
    if (
        turn_cue(compact) == 'wait'
        or HESITATION.search(compact)
        or ENUMERATION.search(compact)
        or open_sequence(compact.rstrip('。!?'))
        or re.search(r'[「」『』“”"…(]|まだ話|続けるから|たとえば|例えば|綴り|番号は', compact)
    ):
        return False
    # 「やっぱり」や訂正前の内容で判定を止めず、最後に言い切った節を見る。
    last = REPAIR.split(compact)[-1].lstrip('て、,。').rstrip('。!?')
    if len(last) < 8:
        return False
    tail = re.split(r'[。!?]', last)[-1]
    if OPEN_CLAUSE.search(tail) or SPELLING.search(tail):
        return False
    if CONTINUING.search(tail):
        # 理由だけの「…から」、主題だけの「…は」では閉じない。
        return bool(
            re.search(
                r'(?:でしょ|だよね|ですよね)(?:[。!?、,]|(?=[ァ-ヶー一-龥A-Za-z])).{5,}(?:てる|た|ない)から$',
                last,
            )
            or re.search(r'(?:ない|かった|だと思う)かな[、,]?[ァ-ヶー一-龥A-Za-z]{2,10}は$', tail)
        )
    return len(tail) >= 6 and bool(
        re.search(r'(?:よね|だね|なの|んだよ|んです|でした|ました|だと思う)$', tail)
    )
