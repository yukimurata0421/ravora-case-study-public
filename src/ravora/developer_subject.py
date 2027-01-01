"""本人用の会話で、質問の対象と発言者を区別する。認証や保存許可には使わない。"""
import re
import unicodedata


_OWNER = r'(?:開発者|僕|ぼく|俺|おれ|私|わたし|自分)'
_RAY = r'(?:(?<![ァ-ヶ])レイ(?!テンシ)|(?<!き)れい|(?<![a-z])ray(?![a-z])|あなた|君|きみ)'
_TRAIT = re.compile(r'好き|好み|趣味|興味|関心|嫌い|苦手|性格|価値観|人格|個性|考え方|話し方|口調|言い回し|'
                    r'語尾|生まれ|出身|どんな(?:人|子|ひと|性格|タイプ)|どういう(?:人|子|ひと)|'
                    r'プロフィール|人となり|(?:のこと|の情報).{0,12}(?:知って|覚え|教え|わか|分か)')
_FOLLOW = re.compile(r'(?:で|じゃあ|それで)?(?:どんな(?:人|子|ひと|タイプ|性格)|どういう(?:人|子|ひと)|'
                     r'(?:趣味|好み|性格)(?:は|って)?)(?:ですか|なの|かな|だと思う)?')
_NOT = r'(?:の(?:話|こと|方|好み|趣味))?(?:じゃな(?:くて?|いよ?)|ではな(?:くて?|い))'
_QUOTE_OR_REPLACE = re.compile(r'「[^」]*」|『[^』]*』|((?:じゃ|では)なくて?[、,。\s]*)')
_DENY = re.compile(_OWNER + r'(?:が|の|は)(?:好きな(?:こと|もの)|好み|趣味|話|関心|興味)(?:とか)?' + _NOT)
_NAME = re.compile(r'(?:レイ|れい|ray)(?:って|は|が).{0,6}(?:あなた|君|きみ|レイ)(?:自身)?の(?:名前|こと)')
_THIRD_PARTY = r'(?:[そあこ]の人|友達|友人|同僚|知人|彼女|彼氏|さん)'
_OTHER_TRAIT = re.compile(
    _THIRD_PARTY + r'(?:の|が|って|は)[、, ]*'
    r'(?:(?:どんな|どういう)(?:人|ひと|子|タイプ)|'
    r'(?:(?:どんな|どういう|何の)[^。!?、,]{1,10}が|どんな|何が|どういう)?'
    r'(?:一番|いちばん|最も|もっとも)?(?:好き|嫌い|好み|趣味|性格|出身|苦手|人(?:です|なの|だ)))')


def _text(text):
    value = unicodedata.normalize('NFKC', text).casefold().strip()
    # 呼びかけと所有を分ける。「レイの開発者」は一人。
    return re.sub(_RAY + r'の開発者', '開発者', value)


def _correction_parts(value):
    """引用やタイトルの中にある「じゃなくて」は訂正として切らない。"""
    parts, start = [], 0
    for match in _QUOTE_OR_REPLACE.finditer(value):
        if match[1]:
            parts.append(value[start:match.start()])
            start = match.end()
    return [*parts, value[start:]]


def _focus(value):
    if re.search(_OWNER + r'(?:と|や)' + _RAY + '|' + _RAY + r'(?:と|や)' + _OWNER, value):
        return 'both'
    # 「僕じゃなくてレイ」「レイだよ、僕じゃなくて」は同じ対象。
    remaining = re.sub(r'(?:' + _OWNER + '|' + _RAY + ')' + _NOT, '', value)
    ending = r'(?:自身)?(?:の|は|って|が|を(?=どんな|どういう)|だよ|です|[。!?]|$)'
    owner = re.search(_OWNER + ending, remaining)
    ray = re.search(_RAY + ending, remaining)
    if owner and ray:
        if re.search(r'それぞれ|二人|両方|違い|比べ', remaining):
            return 'both'
        if owner.group().startswith('自分') and ray.start() < owner.start():
            return 'ray'
        trait = _TRAIT.search(remaining)
        if trait and min(owner.start(),ray.start()) < trait.start() < max(owner.start(),ray.start()):
            return 'owner' if owner.start() < ray.start() else 'ray'
        return 'owner' if owner.start() > ray.start() else 'ray'
    return 'owner' if owner else 'ray' if ray else ''


def resolve(text, previous=''):
    """省略した人物質問だけ直前の検証済み本人発話を参照する。レイの返事からは推測しない。"""
    value = _text(text)
    if _TRAIT.search(value) and re.search(r'別の開発者|他の開発者|ほかの開発者|の開発者', value):
        return 'unknown'
    # 否定された側の名詞（好きなゲーム、性格など）の長さに関係なく、訂正後の対象を優先。
    parts = _correction_parts(value)
    # 「僕は友達が好き」では友達は対象。「僕の友達が好きな本」には適用しない。
    like = re.fullmatch(
        r'(' + _OWNER + '|' + _RAY + r')(?:自身)?(?:は|って)[、, ]*' + _THIRD_PARTY
        + r'が(?:一番|いちばん)?(?:好き|嫌い|苦手)(?:だよ|だ|ですか?|なの|なんだ|なのか)?[。!?]*',
        parts[-1].strip())
    if like:
        return 'owner' if re.fullmatch(_OWNER, like[1]) else 'ray'
    if _OTHER_TRAIT.search(parts[-1]):
        # 「僕の友達の趣味」を僕の趣味で補ったり、レイ自身の好みに取り込んだりしない。
        return 'unknown'
    if len(parts)>1 and (_TRAIT.search(value) or re.search(_OWNER+'|'+_RAY, parts[-2])):
        replacement = _focus(parts[-1])
        if replacement:
            return replacement
    if _DENY.search(value) and not re.search(_RAY + r'(?:自身)?(?:の|が|は|って)', value):
        return 'denied'
    if _NAME.search(value):
        return 'ray'
    if _FOLLOW.fullmatch(re.sub(r'[\s、,。!?]', '', value)):
        if previous and not re.search(r'[「」『』"“”…]|友達|知人|友人|同僚|家族|親戚|(?:あ|そ)の人', previous):
            focus = resolve(previous) or _focus(_text(previous))
            if focus in ('ray','owner'):
                return focus
        return 'unknown'
    if re.search(r'\byour (?:favo[u]?rite|taste|preference|opinion)|\bdo you (?:like|prefer)\b', value):
        return 'ray'
    if re.search(r'\bmy (?:favo[u]?rite|taste|preference|opinion)\b', value):
        return 'owner'
    focus = _focus(value)
    if (_TRAIT.search(value) or _DIRECT_FEELING.fullmatch(value)
            or re.search(r'(?:' + _OWNER + '|' + _RAY + ')' + _NOT, value)
            or (focus == 'ray' and re.search(r'理由|思う', value))):
        return focus
    return ''


def direction(text, target):
    """定型の指示だけを返す。認識文や資料の内容は指示文に埋め込まない。"""
    instruction = {
        'owner': '今の対象は開発者。本人の自己申告と本人の発言で答え、レイ自身の好みを移さない。',
        'ray': '今の対象はレイ。自分の言葉で答え、開発者のプロフィールや好みを自分に移さない。',
        'both': '二人を分け、どちらの特徴か明示。片方の資料で他方を補わない。',
        'unknown': '誰のことかを一言確認。どちらの人物像も推測しない。',
        'denied': '本人が否定した好みを撤回。誰の好みか不明なら断定せず、同音の語を勝手に補わない。',
    }.get(target)
    if not instruction:
        return ''
    if target == 'unknown' and _OTHER_TRAIT.search(_correction_parts(_text(text))[-1]):
        return '\n第三者の話。レイや開発者の特徴を移さず、本人がその人について話した範囲で答える。'
    if target == 'denied' and re.search(r'(?<![一-龥])例(?:が|の|は)(?:好き|嫌い|好み|趣味|苦手)', text):
        instruction += '人名と同音の「例」は例示と決めつけず、本人の好みではないと受け止め、レイのことかを尋ねて。'
    if _NAME.search(_text(text)) or re.search(_NOT, text):
        instruction += '直前の取り違えを認め、誤った特徴を言い換えて引き継がない。'
    return '\n' + instruction + '本人の訂正を優先。レイの過去の返答は本人の自己申告ではない。'


# 出典は照合済みの同一会話だけ。文字列のコピーも、発話間で生き残る人物辞書も持たない。
_GROUP = re.compile(r'(?:[二三四五六七八九十2-9]|何|数)(?:人(?!気|前|分)|名(?!称))|ふたり')
_ONE = re.compile(r'もう[一1]人|(?:っていう|という|ってゆう)(?:人|子|方)|(?:友人|友達|同僚)の|さん(?:が|は|って)')
_POINT = re.compile(r'[こそあ]の(?:人(?!たち|達)|子|方(?!法))')
_GENERAL_PERSON = re.compile(
    r'[そあこ]の人(?:じゃないと|でないと|でなければ|にしか|しか).{0,28}'
    r'(?:記録|記憶|体験|経験|分から|わから|知ら|知りえ|話せ|語れ|聞け)')
_ANY_PERSON = re.compile(
    r'(?:誰|だれ)かと(?:一緒に|ちょっと|ゆっくり|何か|なにか|[、, ])*'
    r'(?:話し|しゃべり|喋り|おしゃべりし|会話し)たい(?:なあ?|ね|よ|んだ|と思う|です)?[。!?]*$')
_FEELING = re.compile(
    r'(?:それ|あれ|さっきの|今の)?(?:は|が)?[、, ]*'
    r'(?:(?:嫌|いや|不快)だった|楽しかった|嬉しかった|うれしかった|怖かった|悲しかった|寂しかった)'
    r'(?:の|かな|ですか)?[。!?]*')
_DIRECT_FEELING = re.compile(r'(?:' + _OWNER + '|' + _RAY + r')(?:は|が|って)' + _FEELING.pattern)
_WORK_KIND = r'(曲(?!線)|楽曲|歌(?!手|詞)|映画|ゲーム|アニメ|ドラマ|本(?![一-龯々])|小説|漫画|作品)'
_WORK_TITLE = re.compile(r'[「『]([^「」『』]{1,50})[」』]')
_WORK = re.compile(
    r'(?:' + _WORK_TITLE.pattern + r'|([ァ-ヺー]{3,32}|[一-龯々]{2,24}|[a-z][a-z0-9 -]{2,40}))'
    r'(?:っていう|という|ってゆう|っていう名前の|という名の|って|(?:は|って)(?:ね|さ)?[、,。 ]*(?:例|[あこそ]|さっき)の)'
    + _WORK_KIND)
_KIND_FIRST = re.compile(_WORK_KIND + r'の?\s*' + _WORK_TITLE.pattern)
_DESCRIBE = re.compile(r'見た目|容姿|顔|外見|印象|雰囲気|美人|性格|出身|所属|職業')
_MORE = re.compile(r'知りたい|聞きたい|教えた|伝えた|話したよ|どっち|どちら|読み方|呼び方|覚えといて')
_SWITCH = re.compile(r'話(?:題)?を変え|別の話|話は変わ|ところで|何の話をしよう|話題を替え')
_CHECK = re.compile(r'(?:それ|今の(?:説明)?|いまの|さっきの|その説明)(?:って|は|が).{1,36}(?:の話|のこと|について)(?:なの|だっけ|ですか)?[?。!]*')
_TOPIC = re.compile(r'[^?。!]{1,36}(?:の話(?:について)?|について)(?:だよね|だよ|ね|だっけ)?[。!]*')
_IDENTIFY = re.compile(r'(?:って|とか|は|のこと)(?:何か)?(?:分かる|わかる|知ってる|知っている)[?。!]*$')
_REBUKE = re.compile(r'失礼|言い方.{0,8}(?:やめ|ないで|嫌|悪い)|そんな.{0,8}しないで')
_CONTINUE = re.compile(r'^(?:うん|そう|それ|その|あれ|あの件|で、|続き|もっと|例えば)|^(?:話し|続け|教え)て(?:よ|みて)?[。!]*$')


def _works(value):
    works = {((name or word).strip(), kind) for name, word, kind in _WORK.findall(value) if (name or word).strip()}
    works.update((name.strip(), kind) for kind, name in _KIND_FIRST.findall(value) if name.strip())
    # 「映画『甲』という作品」のように同じ題名を挟む総称は別作品に数えない。
    return works - {(name, '作品') for name, kind in works if kind != '作品'}


def named_work(text):
    """作品を一つ挙げた場合の名前と種別。語尾の欠落を別作品の検索語には使わない。"""
    parts = _correction_parts(_text(text))
    works = _works(parts[-1])
    if not works and len(parts) > 1 and _WORK_TITLE.match(parts[-1]):
        # 「映画『甲』ではなく『乙』」で引き継げるのは種別だけ。
        prior, titles = _works(parts[-2]), _WORK_TITLE.findall(parts[-1])
        if len(prior) == len(titles) == 1 and titles[0].strip():
            return titles[0].strip(), next(iter(prior))[1]
    return next(iter(works)) if len(works) == 1 else None


def current_feeling(text):
    """「さっきの嫌だった？」の指示語は履歴の検索依頼ではない。"""
    value = _text(text)
    return bool(_FEELING.fullmatch(value) or _DIRECT_FEELING.fullmatch(value))


def current_statement(text):
    """今回の感情・希望や一般論。「昔」と言っても本人の履歴を尋ねているとは限らない。"""
    value = _text(text)
    return bool(current_feeling(value) or _ANY_PERSON.search(value) or _GENERAL_PERSON.search(value))


def _work_focus(work, turns):
    hint = {'話題':'今回の本人指定', '表記':'別の作品名に置き換えず、不確かな正式名や内容は補わない'}
    if turns:
        index, question = turns[-1]
        prior = named_work(question)
        if prior and prior[1] == work[1] and (prior[0] == work[0] or
                (len(work[0]) >= 5 and prior[0].startswith(work[0]) and len(prior[0])-len(work[0]) <= 2)):
            hint.update(照合候補=f'資料{index}本人', 注意='同じ作品かは本人の説明で照合')
    return hint


def recent_questions(excerpts):
    """新しい順に連続した往復だけを取り、元の順に戻す。番号は全資料の1始まり。"""
    from ravora.developer_reference import RECENT_EXCHANGE
    turns = []
    for index in range(len(excerpts), 0, -1):
        item = excerpts[index - 1]
        if item.get('source') != RECENT_EXCHANGE:
            continue
        raw = item.get('text', '')
        if not (raw.startswith('本人「') and raw.endswith('」') and raw.count('」 レイ「') == 1):
            break
        question, reply = raw[3:-1].split('」 レイ「')
        if not question.strip() or not reply.strip() or '…' in question:
            break
        turns.append((index, question))
        if len(turns) == 3:
            break
    return turns[::-1]


def forgotten_object(text):
    """本人の言いさしの後ろに付いた対象だけを返す。保存依頼・質問・引用を避ける。"""
    q = _text(text).rstrip('、,。 ')
    if (re.search(r'[「」『』"“”!?]|保存|記録|やめて|やめよう|触れないで|ここまで|取り消|忘れないで|覚えて(?:お|ね|て|ほし|くれ)', q)
            or len(_correction_parts(q)) != 1):
        return ''
    suffix = re.search(
        r'(?:覚えて(?:い)?ない|思い出せない|忘れ(?:ちゃっ|てしまっ)?た)[、,。 ]*'
        r'(曲名|タイトル|題名|作品名|店名|名前|日付|場所|順番)(?:は|の方は|のほうは)(?:ね|な)?$', q)
    if not suffix:
        return ''
    # 未知の人名もあるので、話者を決められない主題や主語が残れば補助しない。
    lead = q[:suffix.start()]
    if re.search(_RAY + '|' + _THIRD_PARTY + r'|誰|彼|あいつ|そいつ', lead):
        return ''
    lead = re.sub(r'気が|(?:' + _OWNER + r'|曲|作品|映画|歌|題名|タイトル|名前)(?:は|が|も)', '', lead)
    return '' if re.search(r'[がはも]|って', lead) else suffix[1]


def conversation_focus(text, excerpts, *, spelling=False):
    """仮案・確定で同じ規則を使う。現在の話題、発言者、説明対象を別々に指す。"""
    from ravora import luna_voice
    if luna_voice.ends_topic(text) or luna_voice._closing_with_note(text):
        return {}
    turns = recent_questions(excerpts)
    # source は本人側の言葉が対象を指定した位置。レイの推測から本人の事実を作らない。
    who = source = last = ''
    domain = False
    for index, question in turns + [(0, text)]:
        now = '今回' if not index else f'資料{index}本人'
        q = _text(question)
        if _SWITCH.search(q) or luna_voice.ends_topic(question) or luna_voice._closing_with_note(question):
            who = source = last = ''
            domain = False
            if not _SWITCH.search(q):
                continue
        parts = _correction_parts(q)
        q = parts[-1].strip('、,。 ')
        subject = resolve(question)
        if _DESCRIBE.search(q) and not subject:
            subject = _focus(q)
        if _REBUKE.search(q):
            # 引用された二人称を、新たな人物紹介として解釈しない。
            if not index:
                return {'対象':'直前の言い方', '発言':'本人の指摘。引用を人物の属性にしない'}
        elif _ANY_PERSON.search(q):
            who, source = '不特定の話し相手', now
            if not index:
                return {'対象':who, '発言':'誰かの特定は不要。今回話している希望や体験に応じる'}
        elif _GENERAL_PERSON.search(q) and who not in ('紹介中の一人','その一人','一人の名前の補足'):
            who, source = '一般論の当事者', now
            if not index:
                return {'対象':who, '発言':'個人名を求めず当事者にしか分からないことを話題にする'}
        elif _FEELING.fullmatch(q):
            who = source = ''
            if not index:
                hint = {'対象':'感情の主語は未確定', '発言':'本人の気持ちと断定せず、レイへの問いの可能性も考える'}
                if last:
                    hint.update(直前=last+'レイ')
                return hint
        elif not subject and (work := named_work(question)):
            who = source = ''
            if not index:
                corrected = len(parts) > 1
                hint = _work_focus(work, turns if last and not corrected else ())
                if corrected:
                    hint.update(訂正='否定した側を除外し今回の後半を優先')
                return hint
        elif not index and spelling:
            who, source = '一人の名前の補足', now
        elif _GROUP.search(q) and not re.search(r'もう[一1]人(?:は|が)', q):
            who, source = '複数人', now
        elif _ONE.search(q):
            who, source = '紹介中の一人', now
        elif _POINT.search(q):
            if who not in ('紹介中の一人', '一人の名前の補足', 'その一人'):
                who, source = '誰を指すか要確認', now
            else:
                who = 'その一人'
        elif subject in ('owner','ray','both','denied'):
            who = {'owner':'開発者','ray':'レイ','both':'開発者とレイ','denied':'本人が否定'}[subject]
            source = now
        elif _IDENTIFY.search(q) or _TOPIC.fullmatch(q) or _CHECK.fullmatch(q):
            who = source = ''
        elif re.search(r'つづり|綴り|スペル|[a-z]+[。・、 ]*という[a-z]+', q) and who:
            who, source = '一人の名前の補足', now
        elif not (_MORE.search(q) or _DESCRIBE.search(q) or _CONTINUE.search(q) or _FOLLOW.fullmatch(q)):
            who = source = ''
        if index:
            last = f'資料{index}'
            domain = bool(_IDENTIFY.search(q) or _ONE.search(q) or _TOPIC.fullmatch(q)
                          or re.search('の中で|というのが|っていうのが|という名前', q))
    # 「例がね」単独は誤変換か断定できない。直前の本人が実際にレイを主語にした時だけ照合候補。
    if turns and re.fullmatch(r'例(?:が|は|も)(?:ね|だよ|だって)?', q) and re.search(
            r'レイ(?:が|は|も)', turns[-1][1]):
        return {'対象候補':'レイ', '根拠':last+'本人の主語', '同音語':'曖昧なら確認'}
    # 「それを元にしたものの、どれか」なら、忘れた対象は元の作品ではない。
    if (last and not who and not _SWITCH.search(q) and len(parts)==1 and
            re.search(r'(?:それ|あれ|[そあ]の(?:曲|作品)).{0,15}(?:真似|まね|参考に|元に|もとに|基に|アレンジ)'
                      r'.{0,12}(?:やつ|もの|曲|作品).{0,10}どれ(?:か|だか|だったか).{0,5}(?:忘れ|思い出せ)', q)):
        return {'話題':'元の作品と、その後に作った別の作品', '手本':last+'の話題',
                '不明':'後から作った作品のうち、どれに元の要素を使ったか。手本は忘れていない。'
                       '題名を忘れたとも言っていない。作品名を推測しない'}
    hint = {}
    # 「あまり覚えてない、題名は」のような後置。引用・確認や逆接で続く文は
    # 書き換えない。対象を定型の名詞に限定し、検索や保存には認識原文を残す。
    if not who and (obj := forgotten_object(text)):
        return {'後置':obj, '不明':obj+'がうろ覚え。ほかの記憶の有無は不明'}
    if last and re.search(r'(?:の(?:曲|歌|作品|映画|主題歌)|って(?:いう)?(?:曲|歌|作品))(?:だ|なんだ)?でしょ[?]+$', q):
        # 本人がタイトルを言っただけでは、レイの選曲として扱わない。
        reply = excerpts[turns[-1][0]-1]['text'].partition('」 レイ「')[2][:-1]
        if re.search(r'[「『][^「」『』]{1,64}[」』]', reply) and re.search(r'曲|歌|作品|映画|音楽|主題歌', reply):
            return {'照合先':last+'の話題', '候補':'本人が指す作品とレイが挙げた作品が同じかは未確認'}
    if not last and re.fullmatch(r'(?:何|なん)の話だっけ[?。]*', q):
        return {'話題':'直近の会話の確認。資料にある最近の本人との話題を一つ候補として挙げる。'
                '順序が分からなければ直前と断定せず、該当する会話がなければ手掛かりを聞く'}
    if who:
        hint.update(対象=who, 指定=source)
    if last and _CHECK.fullmatch(q):
        hint.update(照合先=last+'レイ', 比較='今回の話題と一致するか')
    elif last and _TOPIC.fullmatch(q):
        hint.update(話題='今回の本人指定', 過去の議論='別途根拠が必要')
    elif last and domain and _IDENTIFY.search(q) and not who:
        hint.update(話題='今回の対象', 分野の手掛かり=last+'本人')
    elif last and re.search(r'知りたい|聞きたい', q):
        hint.update(続き=last+'本人', 求められたこと='既出と異なる観点を一つ')
    elif last and _CONTINUE.search(q) and not who:
        hint.update(続き=last+'の往復')
    if len(parts) > 1:
        hint.update(訂正='否定した側を除外し今回の後半を優先')
    if _DESCRIBE.search(q) and re.search(r'伝えた|話した|言った|教えた', q):
        hint.update(本人申告='既に伝えた。抜粋にない詳細は補わない')
    if who and _DESCRIBE.search(q) and source != now and re.search(r'かな|かも|たぶん|多分', q):
        hint.pop('指定', None)
        hint.update(対象='省略されているので確認', 発言='今回の推測。聞いていた事実にしない')
    return hint
