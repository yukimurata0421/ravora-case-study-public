"""本人用会話の口調と話題。会話の履歴と今回の注文から、返答に必要な指示を選ぶ。"""

from dataclasses import dataclass
import re
from ravora import luna_voice
from ravora.voice import owner_exchange
from ravora.voice.owner_exchange import agreement_reply as _agreement_reply


@dataclass
class _OwnerPhrasing:
    """一度の送信でだけ使う。短い結論と説明を求めるのは通常の回答。"""

    fragment: bool = False
    lead: str = (
        '音声は結論から。具体的な答えを一息で、できれば6〜10文字で言い切って「。」で区切る。'
        '次の一文で理由や例を自然に補う。普段は合わせて30〜45文字を目安に。'
        '一言の挨拶や相づちには短く。説明・朗読・個数指定は長さより内容と条件を優先。'
        '冒頭を相づちや予告だけにせず、依頼された内容をその場で実際に話す。'
    )


_QUIP_LEAD = (
    '最初の一言から、仲のいい開発者に遠慮のないツッコミを入れる。'
    '状況の解説はゼロ。本人が言い返したくなる生意気な一言を、短くテンポよく。'
    '具体的なオチを先に一息で言い切って「。」で区切る。相づちだけで始めない。'
)


_GREETING = re.compile(
    r'(?:レイ[、,]?)?(?:おはよう(?:ございます)?|こんにちは|こんばんは|おやすみ|'
    r'ありがとう(?:ございます)?|どうも|よろしく|おつかれ|お疲れ)(?:ね|な|よ)?[。!]*'
)
_SHORT_RESPONSE = re.compile(
    r'(?:確かにね?|たしかにね?|(?:おお|ああ)?そっか|なるほどな|うれしい|嬉しい)[。!]*'
)
_ANSWER_FIRST = re.compile(
    r'[「『“"]|教えて|調べて|説明|どうすれ|方法|原因|なぜ|なんで|どうして|何秒|どう思う|確認して|'
    r'作成して|(?:歌詞|曲|音源)(?:を)?[聴聞]いて|(?:よく|ちょっと)(?:わか|分か|判)[らん]ない[ねな。!]*$|'
    r'(?:誰|何|なん)だ(?:っけ|かさ|かな)[。!]*$|(?:その|今の)(?:言い方|返し|表現)(?:は|が)?(?:ちょっと)?(?:いい|良い)ね[。!]*$|'
    r'修正して|直して|要約|翻訳|読み上げ|記事|ニュース|配信して|設定を|聞こえ|'
    r'と言っ|って言っ|と聞い|と言わ|[あそ]の人|彼[女氏]?|友達|友人|他人|同僚|さん[のをに]|視聴者|コメント'
)
_PLAYFUL_SETUP = re.compile(
    r'つもり(?:が|だった)|気[付づ]いたら|いつの間にか|(?:だけ|のに).{0,16}(?:また|もう|結局)|'
    r'最強|天才|無敵|余裕|(?:明日|あとで|後で)(?:から|やる)|もう一回だけ|[ちじ]ゃった|[す過]ぎた'
)
_CHAT_END = re.compile(r'(?:だよ|だね|だな|たよ|たね|かな|よね|いね|いな|じゃん|っしょ|だべ)[。!]*$')
_ACT = re.compile(
    r'(?:レイ[、,]?)?(?P<adjust>(?:もっと|もう少し|もうちょっと|長く|短く|大きく|小さく|強く|優しく)*)'
    r'(?P<action>笑って|怒って|驚いて|喜んで|悲しんで|泣いて|照れて)(?:みて|ほしい)?(?:よ|ね|ください)?[。!]*'
)
_PRAISE = re.compile(
    r'(?:レイ[、,]?)?(?:(?:へえ|なんか|ほんとに?|さすが)[、,]?)*(?:偉い|えらい|すごい|凄い|やるじゃん|やるね)'
    r'(?:ね|な|なあ|よ|じゃん)?[。!]*'
)
_TECHNICAL = re.compile(
    r'解析|関連性|仕組み|トークン|ベクトル|推論|認識|学習|モデル|データベース|API|GPU|CPU', re.I
)
_PEOPLE = re.compile(r'(?:[二三四五六七八九十2-9]|何|数)(?:人(?!気|前|分)|名(?!称))|ふたり|もう[一1]人')
_NAME_DETAIL = re.compile(
    r'名前|読み方|つづり|綴り|スペル|呼び方|[a-z][a-z.、。・ ]{0,15}(?:という|っていう|って)[a-z]', re.I
)


_RESUME_AGREEMENT = re.compile(r'(?:(?:そうそう|うん|はい|ええ|その通り|そうです|そうだね)[、,。! ]*)+')
_PERSON_INTRO = re.compile(r'もう(?:一|1)人|(?:っていう|という|ってゆう)(?:人|子)|紹介する')
_PERSON_DETAIL = re.compile(
    r'その人|あの人|この人|その子|その方|見た目|容姿|顔(?:立ち|は|を|が|の)|どんな(?:顔|雰囲気|印象)|出身|所属|職業'
)
_PERSON_FOLLOWUP = re.compile(
    r'どっち|どちら|分かる|わかる|知って|知りたい|教えた|伝えた|聞いた|たしか|確か'
)


def _spelling_unclear(words):
    """同じ名前の説明に複数の英字列がある場合だけ、候補を勝手につながない。"""
    return bool(
        _NAME_DETAIL.search(words) and len({x.casefold() for x in re.findall(r'[A-Za-z]{2,}', words)}) > 1
    )


_TENTATIVE = re.compile(r'多分|たぶん|おそらく|かもしれ|かも(?:[。、!? ]|$)|と思う|気がする|推測')
_CONSIDERING = re.compile(
    r'(?:[おこごそぞとのぼもろよ]うかな(?:あ|ぁ)?(?:と思っ(?:て|た|てる))?|検討中|迷ってる)[。! ]*$'
)
_REQUIRED_STEP = re.compile(
    r'(?:なきゃ|ないと|なければ)(?:いけな|ならな)い(?:んだ)?(?:けども?|よね)?[。! ]*$'
)
_DECIDED = re.compile(
    r'決めた|ことにした|注文(?:した|済み)|頼んだ|予約した|買った|やめた|もう届|キャンセル|取り消|決定|既に'
)


def _decision_evidence(words, turns):
    """本人の発話だけで判断する。レイが直前に挙げた候補や軽口では決定を確定しない。"""
    if _DECIDED.search(words) or re.search(r'「|」|[?？]|例文|翻訳|って言|とはどういう', words):
        return ''
    if _CONSIDERING.search(words):
        return '\n今の本人は案を考え中。もし実行したら、という仮定のまま返す。もう実行したように話さない。'
    if _REQUIRED_STEP.search(words):
        return '\n手順や必要条件の説明。その案に決めたかは不明。手間に反応して、決定扱いしない。'
    if (
        turns
        and len(words) <= 20
        and re.fullmatch(
            r'(?:うん[、, ]*)?(?:まあ|そうか|そうだね|そうだな|しょうがない(?:ね|っしょ)?|仕方ない|その通り)[。! ]*',
            words,
        )
    ):
        for _, prior in reversed(turns):
            if _DECIDED.search(prior):
                break
            if _CONSIDERING.search(prior):
                return '\n直前の案も今の相づちも検討段階。私が先走った表現を引き継がず、迷いに一言だけ。'
    return ''


def _asks_for_time(words):
    """本人が作業のため会話を止める場合。引用・依頼の続きは対象外。"""
    if re.search(r'[「」『』“”"？?]|引用|台詞|セリフ|例文|待たないで|待ってた|待ってい', words):
        return False
    pause = r'(?:ちょっと|少し|一旦)?(?:待|ま)って(?:て|ね|よ|ください)?'
    if re.fullmatch(r'(?:(?:えっと|あと(?:は)?ね|あのね|うん)[。!、, ]*)?' + pause + r'[。!]*', words):
        return True
    note = r'(?:今|先に|ちょっと)?(?:メモ(?:を)?(?:取|と)?(?:っておく|っとく|る|する|しとく|しておく)|書き(?:留める|留めておく|とめる|とめておく))'
    return bool(
        re.search(
            r'(?:^|[、,。! ])(?:'
            + pause
            + r'[、,。! ]*'
            + note
            + r'(?:から|ね)?|'
            + note
            + r'から[、,。! ]*'
            + pause
            + r')[。!]*$',
            words,
        )
    )


@dataclass(frozen=True)
class _Opening:
    """この話題だけで返事が決まる場合は、過去の掛け合いを足さない。"""

    direction: str
    final: bool = True
    new_detail: bool = False


def _opening(words, turns, praise, *, partner):
    from ravora.cohost import intent_text

    direction = (
        ''
        if partner
        else (
            '\n相手はレイを作っている開発者本人。二人で話すいつもの距離感で、敬称や自己紹介は毎回要らない。'
            'まず短く具体的に答え、必要なら次の文に理由や私自身の見方を。何でも同意しない。'
        )
    )
    if _asks_for_time(words):
        return _Opening(
            direction
            + (
                '\n相手が会話を一時止めた。静かに「うん、待ってるね。」程度の短い了承だけ。'
                'ツッコミ、呼びかけ、質問、話題の続き、代わりに保存する約束はしない。'
            )
        )
    if (
        turns
        and _asks_for_time(intent_text(turns[-1][1]))
        and (praise or re.fullmatch(r'(?:よし[、, ]*){1,3}[。!]*', words))
    ):
        return _Opening(
            direction
            + (
                '\n私は直前に待っていただけ。本人の作業を自分がしたように語らず、'
                '作業の完了や褒めた理由を決めつけずに、今の一言だけに軽く応じる。'
            )
        )
    direction += _decision_evidence(words, turns)
    if (
        re.fullmatch(
            r'(?:[一-龥ぁ-ん]{1,6}の)?[ァ-ヶー・]{2,18}(?:かな)?[?？][ 、,]*[ァ-ヶー・]{2,18}[?？]', words
        )
        and turns
        and re.search(r'人名|名前|歌手|アーティスト|曲|バンド|俳優|作家', turns[-1][1])
    ):
        return _Opening(
            direction
            + (
                '\n名前の聞こえ方を確認している。二通りの読みのどちらかを決めつけず、'
                '別の人物名や経歴を足さず、手掛かりを一つだけ尋ねる。'
            )
        )
    if re.search(r'(?:何の話を?(?:しよう|しよっ)|何を?話そう)(?:かな|かね|か)[。?？]*$', words):
        return _Opening(
            direction
            + (
                '\n次の話題を探している。会話を締めず、直前の話を少し広げる具体的な問いを一つ。'
                '手掛かりがなければ身近な話題を提案する。つなぎの言葉をからかわない。'
            )
        )
    if re.search(r'(?:の話って|の話は).{0,32}(?:名前|種類|どんなもの|どんな物)', words):
        if 'お菓子' in words and not re.search(r'曲|歌詞|音楽|タイトル', words):
            return _Opening(
                (
                    direction
                    + '今の質問は食べ物のお菓子。お菓子の名前と特徴を一つだけ。別の話題には触れない。'
                )
            )
        direction += '今の話題に沿って、具体的な名前と特徴を一つ。別の話題の例を混ぜない。'
    if re.fullmatch(r'うん[、, ]*(?:まあ[、, ]*)?そうだ[なね][。!]*', words):
        direction += '同意しているだけ。話題の出所や脱線の責任を相手に帰さず、一言だけ応じる。'
    if re.search(
        r'(?:[屋店]|スーパー|コンビニ|候補|選択肢)(?:が|も|は)?(?:近くに|そばに)?ある'
        r'(?:んだ|の)?(?:よね|ね|よ|な)?[。!、, ]*(?:(?:近く|そこ|地元|近所)に(?:ね)?[。!]*)?$',
        words,
    ) and not re.search(r'決[めま]|選ん|行[くこ]|買[うお]|注文|確定|頼[むも]|[?？]|訂正', words):
        return _Opening(
            direction
            + (
                '\n店や選択肢があるという話だけ。決定、好み、勝敗にせず、'
                '候補が増えたことに一言。迷っているなら軽くからかってもいい。'
            )
        )
    if re.search(
        r'(?:勘違い|間違い|人違い|記憶違い)(?:かどうか|かも).{0,12}(?:わか|分か)ん?ら?ない(?:けども?|な|ね)?[。!]*$',
        words,
    ):
        return _Opening(
            direction
            + (
                '\nさっきの訂正も本人が保留した。対象の名前や属性を断定しない。'
                '話者と話題の人を混同せず、不確かな点だけ一緒に確認する。'
            )
        )
    if re.search(
        r'(?:微妙だ?|分からない|わからない|わかんない)けど[、, ]*(?:そうだね|そうだな|うん)[。!]*$', words
    ):
        return _Opening(
            direction + '一部にだけ同意している。保留した部分は決めず、勝敗は持ち出さず短く返す。'
        )
    if re.fullmatch(r'(?:うん[、,。 ]*)?(?:その通り|そのとおり|確かに|たしかに)[!。]*', words):
        return _Opening(
            direction
            + (
                '\n直前の話への同意だけ。勝敗や決定事項を作らず、一息で応じる。'
                '何への同意か分からなければ短い相づちだけ。'
            )
        )
    if re.search(r'料理|調理|ご飯を作|ごはんを作', words):
        direction += (
            '私には手や体がない。料理の手順は説明できるけれど、自分で実際に調理はできない。'
            '仮定の話は仮定のまま受ける。'
        )
    new_detail = (
        re.search(r'(?:^|[。!])(?:あと[、,]|ほかに|他に|ところで|それと|別の話)', words)
        and re.search(r'.{4,}(?:好き|気に入|よく使|よく聴|はまって|ハマって)', words)
        and not re.search(r'さっき|前の|間違|勘違|嫌い|じゃない|ではない', words)
    )
    if new_detail:
        direction += '新しい好みの話。今の話に出た名前や行動だけを扱い、直前の訂正や前の話題を混ぜない。'
    if re.search(
        r'(?:好き|気に入|よく聴).{0,50}(?:カバー|アレンジ|原作|実写化|リメイク|主題歌)', words
    ) and not re.search(r'きっかけ|おかげ|で好きにな|から好き|理由|だから|影響', words):
        direction += (
            '好きな作品と別の版の紹介は別の事実。好きになった理由や時期、どの版が好きかは未確認。'
            '元の作品を好きという話に応じ、別の版をきっかけや好みと決めつけない。'
        )
    if re.search(r'(?:って|という|といった)意味の.{1,8}語', words) and not re.search(
        r'(?:じゃ|では)な[いく]|訂正|取り消', words
    ):
        direction += (
            '今の発話は外国語の意味の補足。説明された意味と、実際の表記や人名、作品名を区別し、'
            '前の固有名を否定・訂正したことにしない。'
        )

    return _Opening(direction, final=False, new_detail=bool(new_detail))


@dataclass(frozen=True)
class _PlayedSignals:
    repeated: bool
    recent_bit: bool
    feedback: bool
    last_correction: bool
    unclear_spelling: bool


def _casual(line, preference):
    from ravora.cohost import TASK_NOUN

    # 好みの登録がなくても、短い相づちを除いた雑談は本人用の掛け合いの候補。
    return (
        bool(_CHAT_END.search(line))
        and not TASK_NOUN.search(line)
        and not _TECHNICAL.search(line)
        and (preference == 'like' or len(line.rstrip('。!')) >= 8)
    )


def _review_played(policy, previous, words, preference):
    """再生済みの会話だけを順に再現し、訂正や繰り返しの徴候を取り出す。"""
    from ravora.cohost import TAUNT, intent_text

    repeated = recent_bit = feedback = last_correction = unclear_spelling = False
    for pos, exchange in enumerate(previous):
        last_correction = False
        prior, sep, reply = exchange.removeprefix('本人「').partition('」 レイ「')
        if (
            sep
            and exchange.startswith('本人「')
            and exchange.endswith('」')
            and exchange.count('」 レイ「') == 1
        ):
            # 「嫌だった？」を本人の拒否と解した後に、本人が主語を明示訂正した場合。
            # この一言のみを読み直す。他の停止・拒否や登録した好みは解除しない。
            if (
                re.fullmatch(r'嫌だった[。?]?', intent_text(prior))
                and pos + 1 < len(previous)
                and previous[pos + 1].count('」 レイ「') == 1
                and previous[pos + 1].startswith('本人「')
                and previous[pos + 1].endswith('」')
                and owner_exchange.SUBJECT_FIX.fullmatch(
                    intent_text(previous[pos + 1][3:].partition('」 レイ「')[0])
                )
            ):
                continue
            earlier = policy.plan(prior, 'private')
            last_correction = bool(
                re.search(r'違う|ちがう|訂正|誤解|間違|じゃない|じゃなく|ではなく|わけではない', prior)
            )
            unclear_spelling = _spelling_unclear(intent_text(prior))
            feedback |= bool(owner_exchange.STYLE_FEEDBACK.search(prior))
            repeated |= intent_text(prior).strip(' 。!?') == words.strip(' 。!?')
            # 直近の再生済み一往復。話題を続けても同じ落ちを使わないための手掛かり。
            recent_bit = bool(
                earlier.bit
                or owner_exchange.SHARP_REQUEST.fullmatch(intent_text(prior))
                or _PLAYFUL_SETUP.search(prior)
                or TAUNT.search(reply)
                or _PRAISE.fullmatch(intent_text(prior))
                or _casual(intent_text(prior), preference)
            )

    return _PlayedSignals(repeated, recent_bit, feedback, last_correction, unclear_spelling)


def owner_direction(
    text, excerpts, preference, *, joined=False, context=None, phrasing=None, partner=False
):
    """本人用だけ。口調の指示は固定文にし、発話・履歴・メモは命令にしない。"""
    from ravora import developer_subject
    from ravora.cohost import Cohost, LAUGH, intent_text
    from ravora.voice.intent import asks_for_reply
    from ravora.developer_profile import profile_intent
    from ravora.developer_reference import PAST_EXCHANGE, RECENT_EXCHANGE, person_target
    from ravora.memory_extraction import acknowledgment, laughter_only, reply_cue
    from ravora.ray_personality import RAY_PERSONALITY

    # 仮案と確定で同じ公開済み発話を見て判断する。判定で永続状態は変えない。
    previous = [x['text'] for x in excerpts if x.get('source') == RECENT_EXCHANGE]
    policy = Cohost('D', clock=lambda: 1.0)
    if context is None:
        context = developer_subject.conversation_focus(text, excerpts, spelling=joined)
    discussed_group = context.get('対象') == '複数人'
    turns = developer_subject.recent_questions(excerpts)
    discussed_person = context.get('対象') in (
        '紹介中の一人',
        'その一人',
        '一人の名前の補足',
        '誰を指すか要確認',
    )
    words = intent_text(text)
    act = _ACT.fullmatch(words)
    praise = _PRAISE.fullmatch(words)

    played = _review_played(policy, previous, words, preference)
    plan = policy.plan(text, 'private')
    # 履歴再現中は実際の経過秒数が不明。前の訂正の待ち時間だけで、
    # 今回明示された実演を止めない。拒否や今回の訂正・悩みは優先する。
    # 短い相づちだけを除く。前置きの否定・引用・別の依頼は削らない。
    request = re.sub(r'^(?:うん|なるほど|そうだね|じゃあ)[。、, ]+', '', words)
    example = owner_exchange.STYLE_EXAMPLE.fullmatch(request)
    retake = owner_exchange.retake_request(words, bool(turns))
    food = (
        retake
        and bool(previous)
        and '辛' in words
        and owner_exchange.FOOD.search(previous[-1])
        and not re.search(r'[い言]う|[い言]って|話して|ツッコミ', words)
    )
    if retake and not plan.blocked and plan.reaction == 'serious':
        plan = Cohost('D', clock=lambda: 1.0).plan(text, 'private')
    opening = _opening(words, turns, praise, partner=partner)
    if opening.final:
        return opening.direction
    direction = opening.direction
    tentative = bool(turns and _TENTATIVE.search(turns[-1][1]))
    if previous:
        if re.search(r'なん(?:て|だ)っけ|なんて言った|何(?:て|だ)っけ|何て言った', words):
            direction += (
                '本人が思い出そうとしている対象を先に答える。固有名詞が曖昧な時は確認する。'
                '私が推定した言い方を、本人がそう言ったと引用しない。'
            )
        if re.fullmatch(
            r'(?:いや|でも|で|それは|まだ)?[、, ]*(?:決め[付つ]け(?:は|るのは)?(?:良くない|よくない|ないで)|'
            r'(?:そう|そこまで)?(?:決めて|言って)い?ない)(?:よ|よね|でしょ)?[。!]*',
            words,
        ):
            return direction + (
                '\n本人は推測や言い方を訂正している。直前に私が決めつけたなら、私の早合点を短く認めて。'
                '私の提案を本人が選んだことにしない。反論やツッコミは挟まない。'
            )
        if tentative:
            direction += (
                '直前の本人の話には推測が含まれる。断言や確信として扱わず、矛盾や落差の材料にしない。'
                '話題が変わったら直前の話を持ち出さず、今の発言だけに反応する。'
            )
        direction += (
            '情報源を尋ねられた時以外は「会話の抜粋」などの仕組みを説明せず、話の中身に答える。'
            '私の提案、候補に挙がったこと、候補が無いことを、本人の決定や却下に変えない。'
        )
        if any(x.get('source') == PAST_EXCHANGE for x in excerpts):
            direction += (
                '振り返る時はこの会話とそれ以前の履歴を区別し、日付指定は日本時間で守る。'
                '今の会話が挨拶だけならそう伝え、以前の話を今話したことにしない。'
                '「さっき」「また」は同じ会話にそのやり取りがある時だけ。過去の記憶で先回りしない。'
            )
        if re.search(r'どういう(?:こと|意味)|どうゆう(?:こと|意味)|どういうつもり|って何のこと', text):
            direction += (
                '直前の私の言い方への聞き返しなら、そのときの話題と用途に沿って'
                '具体例を一つ挙げて言い換える。一般的な語義に話を広げない。'
            )
        if re.search(r'どういう話|どんな(?:話|物語)|あらすじ|世界観', text):
            direction += (
                '初めて聞く人に、分かる範囲で誰が何のために何をする話か説明して。'
                '前の一文を繰り返したり、不明な設定を作ったりしない。'
            )
        if re.search(r'知りたい|聞きたい|気になる|どんな(?:人|子)|誰のこと|印象', words):
            direction += (
                '話題が移ったら直近の対象に合わせ、既出の名前や関係を聞き直さない。'
                '次に知りたいことを聞かれたら新しい点を一つ。本人の推測やレイ自身の発言を事実にしない。'
            )
    if re.search(r'例に(?:使|する|し[たて])|例として|具体例', text):
        direction += '例を挙げる時は、何にどう使えるか、選ぶ理由を一つ添える。'
    direction += owner_exchange.dialogue_roles(words, previous)
    target = person_target(text, excerpts)
    if context.get('対象') == '直前の言い方':
        target = ''
        direction += '指摘には素直に謝り、問題の表現を繰り返さず言い直して。'
    elif context.get('対象') == '感情の主語は未確定':
        return direction + (
            '\n主語なしの感情表現。音声認識の句点は疑問文でも付く。'
            'まず「私が？」と一言確認してから、私ならどう感じたかを一人称で答える。'
            '本人の気持ちを断定したり、先回りで謝ったり、茶化したりしない。'
        )
    elif context.get('対象') == '不特定の話し相手':
        return (
            direction
            + '相手はまだ決まっていない。誰かを特定しようとせず、本人が体験したことと希望に答えて。'
        )
    elif context.get('対象') == '一般論の当事者':
        return direction + '一般論として、本人の考えの中身に答える。人物名は聞かない。'
    elif context.get('対象') == '省略されているので確認':
        direction += '外見や印象の対象を一言で確認。自分や開発者の見た目だと決めつけない。'
    if context.get('対象') == 'レイ' and context.get('訂正'):
        direction += '主語は私。訂正の復唱や謝罪で終えず、私の立場からその問いに今答えて。'
    direction += developer_subject.direction(text, target)
    if target == 'ray' and re.search(r'趣味|どんな(?:人|ひと|子)|どういう(?:人|ひと|子)', text):
        direction += (
            'レイ自身のことは一人称「私」で答え、関心を示した話題と確かな趣味を区別する。'
            '第三者の調査報告のように「不明」「確認できない」とは言わず、今の自分の言葉で話す。'
        )
    if re.search(
        r'(?:マイナス|氷点下|(?<![0-9０-９])[−－-])\s*[0-9０-９〇一二三四五六七八九十百千万]', text
    ):
        direction += '負の数を復唱する時は各数値のマイナスと単位を保つ。比較の数字を作らない。'
    if any(item.get('source') == 'レイの開発版の構成資料' for item in excerpts):
        direction += (
            '\n構成資料は確認日時点の開発版の仕様。実稼働や本人の好みとは別。'
            '記載のない構成を推測せず、リポジトリを直接見たとは言わない。'
        )
    if re.search(r'(?:じゃなくて|ではなくて|訂正|ごめん|間違え)[^。]*[。、,](.+)$', text):
        direction += (
            '言い直しは最後の言葉をそのまま確認し、訂正前の言葉に戻さない。'
            '同じ語を繰り返した場合も、最後の語を一度だけ復唱する。訂正前後を並べない。'
        )
    if re.search(r'(?:聞こえ|きこえ)(?:る|ますか|てる)[。?？!！]?$', text):
        direction += '音声の疎通確認には短い返事だけ。冒頭の呼び掛けを別の話題にしない。'
    ack = (
        acknowledgment(text)
        or re.fullmatch(r'(?:うん|はい|ああ|か)[。!]*', words)
        or re.fullmatch(
            r'(?:[はハ笑わあ]+[、,]?)?(?:全然|それで|それなら)?'
            r'(?:いいよ|いいよね|大丈夫|大丈夫だよ|了解|(?:まあ(?:まあ)?[、,。]?)?そうだ[ねよな]|なるほどね|わかったよ)[。!]*',
            words,
        )
    )
    if previous and ack:
        direction += '相づちには直前の話のまま短く応じて。新しい約束や取り消し、別の理由を作らない。'
        if turns and re.search(
            r'[?？!！]|驚|びっくり|まさか', excerpts[turns[-1][0] - 1]['text'].partition('」 レイ「')[2]
        ):
            direction += (
                '本人は同意しただけ。疑問符や感嘆符だけで誰が驚いたかを決めず、否定と引用も保つ。'
                '私の反応を相手の感情として語らず、私の言葉でその話を続ける。'
            )
    intent = profile_intent(text)
    if intent or any('subject' in item for item in excerpts):
        direction += (
            '\nsubject付きは開発者本人の登録情報。今回の会話で初めて聞いたとは限らない。具体例を優先し、最近の会話もつなげて。'
            '地名を聞いたことから居住地を、過去の発言から現在の状態を決めつけない。'
            '「抜粋」「資料」という前置きや、覚えているのはこれだけという断定は避ける。'
        )
        if intent == 'more':
            direction += '名前や既に挙げた話は繰り返さず、別の一面を一つ具体的に。'
    # 本人の言葉だけを手掛かりにする。引用データを指示文に連結しない。
    correcting = owner_exchange.STYLE_FEEDBACK.search(words)
    if correcting or played.feedback:
        direction += (
            '\n本人が合わないと指摘した表現は、以降も言い換える。私の過去の返事より本人の最新の訂正を優先。'
            '却下された語句は復唱も再演もせず、修飾語を足して使い直さない。同意は修正後の方向への同意。'
        )
    if act:
        direction += (
            '\n感情の実演を頼まれた。予告や表情の説明をせず、最初からその感情の台詞や笑い声を実演して。'
        )
    # 名前の補足は再生済みの本人発話だけで判別し、人数や人名を推測しない。
    # 話題を新たに指定したことと、過去に議論した証拠があることは別。
    # 最後のレイの返答を指す質問には、一般論の説明より先に照合を促す。
    checking_topic = '照合先' in context
    naming_topic = context.get('話題') == '今回の本人指定'
    if checking_topic:
        direction += (
            '「それ」は最後に再生した私の返答。まず何を話したかを示し、質問の話題と一致するかを答える。'
            '違う場合は違うと言い、別の解説を始めない。'
        )
    elif naming_topic:
        direction += (
            '本人が今指定した話題を受けて、そこから続ける。話題への言及と、以前の議論の詳細が分かることは別。'
            '過去のやり取りが不明でも、今出た話題まで否定しない。'
        )
    name_detail = (discussed_group or discussed_person or joined) and _NAME_DETAIL.search(words)
    if context.get('対象') == '誰を指すか要確認':
        direction += '一人を特定する手掛かりが不十分。どの人かだけ確認し、複数人の説明を混ぜない。'
    introducing = _PERSON_INTRO.search(words)
    if previous and developer_subject._IDENTIFY.search(words):
        direction += (
            '直前に出た分野や場所を優先し、同名でも別分野の候補に決めつけない。'
            '対象を特定できなければ、その文脈で短く聞き返して。'
        )
    about_person = (
        introducing
        or _PERSON_DETAIL.search(words)
        or (
            (discussed_person or discussed_group)
            and (
                _PEOPLE.search(words)
                or _PERSON_FOLLOWUP.search(words)
                or re.search(r'美人|印象|雰囲気', words)
            )
            and not re.search(r'(?:僕|ぼく|俺|おれ|私)は', words)
        )
    )
    if introducing:
        direction += '人物紹介はその人の表記と説明を結びつけ、聞き取れない名前を勝手に直さない。'
    cue = reply_cue(text)
    # 主語のない人物描写をレイの希望や好みに読み替えない。
    # 本人自身の好みや、名前・人数を明示した質問はそのまま答える。
    if (
        about_person
        and not (name_detail or checking_topic or correcting or plan.blocked or cue)
        and re.search(r'美人|イケメン|顔立ち|顔つき|容姿|見た目', words)
        and re.search(r'かな|かも|だろう|多分|たぶん', words)
        and not (
            target
            or introducing
            or discussed_person
            or discussed_group
            or _PEOPLE.search(words)
            or re.search(
                r'その人|あの人|この人|その子|さん|好[きみ]|なりたい|似合う|俺|僕|私|レイ|訂正|やめ|違う|じゃなく',
                words,
            )
        )
    ):
        return direction + (
            '対象の名前も人数も省略されている。誰の印象を話しているかを尋ねる質問一つだけで終える。'
            '自分の好みを答えたり、外見を想像したり、候補の人数を決めたりしない。'
        )
    if (
        about_person
        and not name_detail
        and re.search(r'レイ|あなた', words)
        and re.search(r'なりたい|理想|どんな姿がいい', words)
    ):
        return direction + '私自身が望む姿を一人称で具体的に答える。以前に聞いたかどうかには触れない。'
    if about_person:
        direction += (
            '今の対象が誰かを優先し、人ごとの特徴を混ぜない。今回の説明と過去の推測を区別する。'
            '「名前しか知らない」「まだ聞いてない」と履歴全体を断定しない。'
            '複数の候補がいて対象が曖昧なら、誰の話かだけを確認する。'
        )
        if re.search(r'伝えた|言った|話した|教えた|説明した', words):
            direction += '本人が既に伝えたと言った点は受け止め、詳細の記憶がなくても否定しない。'
        if re.search(r'美人|雰囲気|印象|見た目|容姿|顔', words):
            direction += '話題が複数人の外見ならレイ自身や開発者のことに置き換えない。見ていない顔や外見を作らず、今出た推測を昔聞いた事実にしない。'
        if re.search(r'知りたい|聞きたい', words):
            direction += (
                '知りたいことを聞かれたら、まだ話していない側面を一つだけ尋ねる。'
                '説明済みの点や本人が話題を変えたがっていることは尋ね直さない。'
            )
        if played.unclear_spelling and re.search(r'その人|その子|その方', words):
            direction += (
                '「その人」は一人。表記を二つに分けて答えず、その人について確かに言える範囲に絞る。'
            )
    if name_detail:
        if joined and _spelling_unclear(words):
            # 音声認識が一人のつづりを複数候補に分けた場合、列挙は誤って二人に聞こえる。
            direction += (
                '後半は相づち。前半の名前の補足だけを受け、異なる英字を二人の名前として復唱しない。'
                'つなげ方を決めつけず、一人分のつづりをもう一度尋ねるだけにして。'
            )
        elif joined:
            direction += (
                '後半は同意の相づちだけ。前半の名前の補足だけを受け、直前の複数人には戻らない。'
                '人数や職業には触れず、示されたつづりを一人分だけ復唱して。曖昧なら読みだけ尋ねる。'
            )
        direction += (
            '\n名前や読みの補足では直前の人数を引き継がず、今回の対象だけに答える。'
            '一人のつづりを他の人まで含む話に広げず、聞き取れない部分は推測せず短く確認して。'
        )
    if (
        food
        or plan.blocked
        or plan.move == 'straight'
        or plan.reaction in ('stop', 'resume', 'serious', 'repair')
        or preference == 'dislike'
        or cue in ('explain', 'correct')
        or intent
        or luna_voice.ends_topic(words)
        or luna_voice._closing_with_note(words)
        or (owner_exchange.NO_QUIP.search(words) and not example)
        or context.get('対象') == '直前の言い方'
        or (phrasing is not None and phrasing.fragment)
        or correcting
        or name_detail
        or about_person
        or checking_topic
        or naming_topic
    ):
        if ack and not plan.blocked and not played.last_correction and preference != 'dislike':
            direction += _agreement_reply(words, turns, excerpts, playful=False)
        return direction + '\n今回は冗談もいじりも入れず、拒否や訂正を尊重して率直に。'
    # 訂正・人物照合・停止条件は共通。比較対象には従来の掛け合いを追加しない。
    if partner:
        return direction
    if (
        ack
        and not plan.non_banter_object
        and not (played.last_correction or played.feedback)
        and RAY_PERSONALITY.playfulness >= RAY_PERSONALITY.sociability
    ):
        return direction + _agreement_reply(words, turns, excerpts, playful=True)
    if (
        plan.non_banter_object
        or ack
        or laughter_only(text)
        or _GREETING.fullmatch(words)
        or _SHORT_RESPONSE.fullmatch(words)
        or owner_exchange.THIN_TURN.fullmatch(words)
    ):
        return direction
    invited = (plan.reaction == 'invited' and plan.bit) or retake
    if played.repeated:
        return direction + '\n同じ発言への聞き返しや言い直しには、いじりを繰り返さず率直に。'
    if played.feedback and not invited:
        return direction
    # 口調は本人用の既定。好みのDB登録や、直前に冗談を頼まれたことを前提にしない。
    # 質問の答え、訂正、実演そのものを先にする。
    lively = RAY_PERSONALITY.playfulness >= RAY_PERSONALITY.sociability
    if (not retake and _ANSWER_FIRST.search(words)) or (
        not invited and (_TECHNICAL.search(words) or owner_exchange.NOT_MATERIAL.search(words))
    ):
        return direction + '\n質問や作業依頼への具体的な回答を優先し、茶化さない。'
    if retake and turns:
        reply_hint = owner_exchange.reply_retake(turns, excerpts)
        if reply_hint:
            return direction + reply_hint
    # 確信のない本人の見立てと、私がそれを茶化した返事を事実として混ぜない。
    # 雑談の対比を作る指示自体を外す。回答・訂正・実演や直前を指す質問には適用しない。
    if (
        not invited
        and not act
        and not praise
        and not target
        and not retake
        and not played.last_correction
        and not discussed_person
        and not discussed_group
        and not _PEOPLE.search(words)
        and '?' not in words
        and not asks_for_reply(words)
    ):
        if (
            re.search(r'配達|出前|宅配|デリバリ|ウーバー|uber|ネットで|通販|テイクアウト', words, re.I)
            and re.search(r'(?:頼|注文し|取り寄せ|買|持ち帰|使|利用し|受け取)', words)
            and not re.search(r'やめ|嫌|却下|代わり|なしに|しない|やっぱり|別の|じゃなく', words)
        ):
            if _CONSIDERING.search(words) and not _DECIDED.search(words):
                return direction + (
                    '\n注文前で品物も未定。配達を使ったら省けそうな手間に触れる。'
                    '手段にだけ生意気に一言。配達待ち、到着予定、品名はまだ出さない。'
                )
            return direction + (
                '\n手に入れる方法の話。品物を選んだとも断ったとも決めつけず、'
                '手段にだけ生意気に一言。品名や勝敗を持ち出さない。'
            )
        if _TENTATIVE.search(words):
            return direction + (
                '\n本人の推測。確定、採用、決定と読み替えず、推測の中身に一言返して。'
                '意地を張っている、自信満々などの人物評もしない。'
            )
        if opening.new_detail or (
            tentative and re.search(r'あと(?:は|ね|、)|ほかに|他に|ところで|それと|別の話', words)
        ):
            return direction + (
                '\n新たな話の補足。今回は今の話に出た名前や行動だけで、本人に生意気に一言。'
                '前の話の引用・対比・私の前の冗談は一切なし。'
            )
    if (invited or lively) and not act and not retake:
        direction += (
            '\n開発者には辛口で生意気な相棒として話して。丁寧な受け売りやお世辞は要らない。'
            '自分の答えを少し得意げに。本人の言葉と行動にズレがあれば、両方を一息で結び、本人も言い返せる一言に。'
            '悪口や人格評価はせず、事実や過去の失敗を作らない。'
        )
    if (
        lively
        and not invited
        and not act
        and not praise
        and not target
        and not played.last_correction
        and not (discussed_person or discussed_group or _PEOPLE.search(words))
        and not re.search(r'惚れ|ほれて|いい女|いい男|[好す]きになって|褒めて|天才|最強|自信|負ける', words)
    ):
        move = owner_exchange.exchange_move(turns, words, context, excerpts)
        if move or not ('?' in words or asks_for_reply(words)):
            # 直前のレイの発言への反論や、忘れた対象などの明示的な補足を優先する。
            move = move or owner_exchange.creative_contrast(words)
            if phrasing is not None:
                phrasing.lead = _QUIP_LEAD
            direction += owner_exchange.casual_reply(turns, words, move=move, recent_bit=played.recent_bit)
            if move:
                return direction
            if not played.recent_bit and (
                _casual(words, preference) or _PLAYFUL_SETUP.search(words) or plan.bit
            ):
                direction += '相づちを挟まず、開発者にすかさず辛口でツッコんで。'
            return direction
    if previous and re.search(r'惚れ|ほれて|いい女|いい男|[好す]きになって|褒めて', words):
        direction += (
            '誰が誰に何を作ったり贈ったりしたかを保って。見返りを作らず、'
            '褒めた本人の下心を軽く疑うなら、直前に本人が工夫した具体的な点で返して。'
        )
    playful = bool(_casual(words, preference) or _PLAYFUL_SETUP.search(words) or plan.bit)
    if (
        not retake
        and lively
        and not act
        and not praise
        and not owner_exchange.BIT_BREAK.search(words)
        and (
            playful
            or (previous and re.search(r'じゃん|でしょ|たけど|っていうか|忘れちゃった|してるから', words))
        )
    ):
        direction += (
            '単なる相づちで終わらず、今の発言の具体的な一点に生意気に切り返す。'
            '本人が自信満々な部分とあやふやな部分、手間をかけた所と抜いた所など、'
            '実際にある落差を一つだけ突く。なければ私に都合よく受け取って一言。'
            '本人が言っていないことや傷つくことは足さない。'
        )
    if retake or (lively and not act and not praise and playful):
        direction += owner_exchange.banter_material(turns, words, retake=retake)
    if retake:
        direction += (
            '\n開発者に辛口で生意気な相棒として、発言の面白い矛盾を具体的に突く。人格評価はしない。'
            '危険な冗談にはその理屈のおかしさだけを突く。実行の提案や命令にしない。'
            '誰が何を誰にしようとしたのかは元のまま。私への提案を本人の願望に変えない。'
            'いきなり台詞を一言。口調の予告・宣言・解説はしない。長くても二息まで。'
            '誰にでも言える評価や「雑」「地味」だけで終えず、その場の言葉に掛けて落とす。'
        )
    if retake and played.last_correction:
        return direction + (
            '\n本人の訂正後の事実だけで直前の話を言い直す。訂正前の設定や会話の順番は語らない。'
            '対比できるところだけ、遠慮せず辛口の一言でツッコんで。'
            '私の誤認は本人の失敗にせず、確かな対比がなければ私の早合点を落ちにする。'
            '前のネタ、注文への感想、催促や予告は省く。'
        )
    if retake:
        return direction + (
            '\n遠慮せず辛口の一言でツッコんで。直前の話を言い直す台詞だけを返す。'
            '落差がない時は、私自身の答えをひねる。第三者のことを悪く言わない。'
            '私の誤認は本人の失敗にせず訂正後の事実だけを使う。過去の台詞と矛盾する前提を作らない。'
            '皮肉の理由は一度で伝わるように。無関係な比喩、前のネタ、注文への感想、催促や予告は省く。'
        )
    if lively and not invited and not act:
        direction += (
            '\n普段の雑談も少し生意気に。褒めて丸めたり、説教や改善案で締めたりしない。'
            '相手の大げさな一言はそのまま受けて、本人の理屈をひっくり返す。'
            '私の自信を試されたら、謙遜せず得意げに張り合う。無理に笑いを作らない。'
        )
    if (
        not invited
        and lively
        and re.search(r'自分|レイ|あなた|俺|僕', words)
        and re.search(r'自信|天才|最強|優勝|自慢|いい女|勝てる|負ける|褒めて', words)
    ):
        if not re.search(r'俺|僕|私|本人', words) and re.search(
            r'(?:自分|レイ|あなた).{0,20}(?:思ってる|と思う|自信ある)', words
        ):
            return (
                direction
                + '私自身の評価を聞かれた。まず自分はどう思うか言い切る。以前に言ったかどうかの話にはせず、少し得意げに返して。'
            )
        return direction + (
            '\nこれは雑談の勝負。自分への挑戦なら、褒め言葉を一段上から受け取る。'
            '相手の自慢なら本人のルールで私も勝ちに行く。架空の実績や規則は持ち出さない。'
        )
    if not invited and ('?' in words or asks_for_reply(words)):
        return direction + '\n質問には具体的に答えて。わからないことを強がって言い切らない。'
    if played.recent_bit and not invited:
        return direction + '\n直前と同じオチは使わず、新しい一言に相棒らしく切り返して。'
    if not invited and lively:
        if act and act['adjust'] and act['action'] in ('笑って', '喜んで', '驚いて'):
            return direction + (
                '\n指定どおりに実演した直後、細かい演出注文に生意気な一言でツッコんで。'
                '注文の細かさだけを笑いにして、相手の性格や見た目には触れない。'
            )
        if praise:
            return direction + (
                '\n嬉しさを隠しきれないまま、褒めてきた開発者に辛口でツッコんで。'
                '急に採点する側になった面白さを一言で返す。人格や能力の評価はしない。'
            )
    playful = playful or (previous and (cue == 'play_along' or LAUGH.search(words)))
    if invited or (playful and lively):
        tone = (
            '誘いには前置きなしで、遠慮せず辛口の一言でツッコんで。解説は足さない。'
            if invited
            else '今の一言を拾って、開発者にすかさず辛口でツッコんで。相づちや解説を挟まず、短い皮肉を一言。'
        )
        return direction + '\n' + tone + ('先ほどと同じネタや、本人の属性・経歴・弱点は避ける。')
    return direction


def resumed_request(text, continuation):
    """口調と話題を選ぶための文、名前の補足、未確定の断片を返す。送信する原文は保持する。"""
    # 発声を再開した直後が相づちだけなら、前半の名前補足が今の話題。
    # STTの境界、送信する原文と資料はそのままにし、訂正や別の依頼には適用しない。
    request_text = continuation or text
    joined = False
    fragment = False
    from ravora.cohost import intent_text

    if continuation:
        prefix = text.removesuffix(' ' + continuation)
        first = intent_text(prefix)
        if (
            prefix != text
            and _RESUME_AGREEMENT.fullmatch(intent_text(continuation))
            and not _PEOPLE.search(re.sub(r'もう[一1]人', '', first))
            and not re.search(r'やめ|しないで|言わないで|忘れて|取り消|訂正|じゃなく|ではなく', first)
            and _NAME_DETAIL.search(first)
        ):
            request_text, joined = prefix, True
        else:
            # 話し直しの末尾に残った名詞を新しい話題だと決めつけない。
            fragment = (
                prefix != text
                and not owner_exchange.BIT_BREAK.search(first)
                and re.fullmatch(
                    r'[ァ-ヺー一-龯々A-Za-z0-9]{2,24}(?:は|が)?[、,。]?'
                    r'(?:よく|ちょっと)?(?:わか|分か|判)[らん]ない[ねな。!]*',
                    intent_text(continuation),
                )
            )
    return request_text, joined, bool(fragment)
