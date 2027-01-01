"""本人の明示した百科事典の主題と、短い追問を結び付ける。"""
import re
import unicodedata

# 「作品名の登場人物」「作品名 登場人物」のうち、二つを明確に区別できる形だけ。
# 見出し全体が存在する時は索引側でそちらを優先する。
_PAIR = re.compile(r'([一-龥々ァ-ヴーa-z0-9]{2,35})の([ァ-ヴー・]{3,24})'
                   r'|([一-龥々]{2,24})([ァ-ヴー・]{3,24})')
_PREFIX = re.compile(r'^(?:そしたら|じゃあ|うん|ああ|でも|いや|えっと|なるほど|それじゃあ|なら)[、,。 ]*')
_SEARCH = re.compile(
    r'(?:(?:その(?:人|作品|キャラ|記事|話)|それ|そこ|その件)(?:を|は|も|について)?[、,. ]*)?'
    r'(?:もう一度|もう一回|改めて|ちゃんと|ちょっと)?[、, ]*'
    r'(?:(?:日本語版)?(?:wikipedia|wiki|ウィキ(?:ペディア)?)(?:を|で|から)[、, ]*)?'
    r'(?:調べ(?:直し)?て|検索して|探して|確認して|教えて)(?:みて)?(?:よ|ね|ください|くれる|ほしい)?', re.I)
_CHALLENGE = re.compile(
    r'(?:(?:それ|そこ|さっきの(?:説明|回答|答え)?|その(?:説明|答え|情報)|今の)(?:は|って|、)?)?'
    r'(?:本当|ほんと|確か|合ってる|間違ってる|間違い|違う|逆|根拠は|出典は|ソースは|訂正して)'
    r'(?:なの|かな|よね|でしょ|だよ|よ|ね|ですか|じゃない|んじゃない)?')
_FACET = re.compile(
    r'(?:(?:その(?:人|作品|キャラ)|それ|彼女|彼|そこ)(?:は|って|の)?[、, ]*)?'
    r'(?:どれくらい|どのくらい|そんなに|もっと|いつ|どこで)?'
    r'(?:経歴|由来|歴史|出身|開業|設立|デビュー|生まれ|代表作|人口|高さ|人気(?:の度合い)?|人気投票|順位|'
    r'詳細|詳しく|その後|あらすじ|何年|いつ|どこ|登場人物|時系列|順番|性格|設定)'
    r'(?:を|は|が|って|について|したのは)?(?:教えて|知りたい|いつ|何年|何位|どう|どのくらい|どれくらい|どこ|なの|ある)?'
    r'(?:くれる|ほしい|だった|だっけ|ですか|かな|なの|なのかな|の|ね|よ)?')
# 補足を同じ作品の出来事と見なせるのは、時系列を問う明示的な表現に限る。
_ORDER = re.compile(r'(?:[一-龥々]{2,10}|[ァ-ヴー・]{3,18})(?:の|は|が|と|って)'
                    r'.{0,24}(?:より先|より後|の前|の後|どっちが先|時系列|前後が逆|順番が逆|前に|後に)')
_SWITCH = re.compile(r'ところで|別の|変わる|話題|話を変|やめ|ほかの|他の|じゃなく|ではなく|中止|取り消し|忘れて')


def compound(term):
    if found := _PAIR.fullmatch(term):
        return found.group(1, 2) if found[1] else found.group(3, 4)
    return None


def describes_personality(sentence, name):
    """師匠や友人の性格が同じ文に出ても、質問された本人の性格とは限らない。"""
    target = re.escape(name) + r'(?:・[ァ-ヴー]{2,16})?'
    return bool(re.search(target + r'(?:の性格|(?:は|が|という人物は)[^。！？…]{0,32}(?:性格|人柄|気質))',
                          sentence) or re.search(r'(?:性格|人柄|気質)の' + target, sentence))


def hiragana(term):
    if re.fullmatch(r'[ァ-ヴー]{3,24}', term):
        return ''.join(chr(ord(c) - 96) if c != 'ー' else c for c in term)
    return ''


def cleaned(text):
    return _PREFIX.sub('', unicodedata.normalize('NFKC', text).strip(' 、,。!?'), count=1)


def challenge(text):
    return bool(_CHALLENGE.fullmatch(cleaned(text)))


# 「そうじゃなくて」は通常、話題の切り替え。出来事と役割が揃い、時期だけを
# 問い直している場合に限り、本人が直前に挙げた人物を参照する。
_EVENT = re.compile(r'災害|事件|事故|転移')
_ROLE = re.compile(r'家庭教師|教師|師匠|雇われ|教え始め|出会い')
_ROLE_SUBJECT = re.compile(r'^(?:そうだ(?:よ)?ね[、,。 ]*)?(?:その[、, ]*)?(?:結局[、, ]*)?'
                           r'([ァ-ヴー・]{3,24})(?:は|が|って)')
_CORRECTION = re.compile(r'^そう(?:じゃ|では)なくて[、,。 ]*')


def role_subject(text):
    """役割を問われた本人の明記。教わった人や文中の第三者は拾わない。"""
    if (len(text) <= 100 and _EVENT.search(text) and _ROLE.search(text)
            and not _SWITCH.search(text) and (name := _ROLE_SUBJECT.match(text))
            and re.search(r'(?:よね|のかな|だった|のでは|ですか|してた|なかった)$', text)):
        return name[1]
    return ''


def disputed_role(text):
    """先頭の訂正だけを除いた問い。残りは通常の保護対象と話題変更を再検査する。"""
    value = cleaned(text)
    if len(value) > 100 or not (intro := _CORRECTION.match(value)):
        return ''
    rest = value[intro.end():]
    if (_SWITCH.search(re.sub('別の|他の|ほかの', '', rest))
            or re.search(r'[ァ-ヴー・]{3,24}(?:が|は|って)', rest)
            or not _ROLE.search(rest) or not _EVENT.search(rest)
            or not re.search(r'当時|の(?:とき|時|前|後)|より(?:も)?(?:前|後)|順番|時系列', rest)):
        return ''
    return rest


_HESITATION = re.compile(r'(?:ええ|えっと|えーと|なんだっけ|何だっけ)[、,。 ]+')
_LOOKUP = re.compile(r'(?:日本語版)?(?:ウィキ(?:ペディア)?|wikipedia|wiki)(?:で|を|から)', re.I)


def follow(text):
    value = cleaned(text)
    if len(value) > 80 or _SWITCH.search(value):
        return False
    # 目的語のない明示的な再検索だけ。固有名詞や別の文を消して話題を継がない。
    if _LOOKUP.search(value):
        value = _HESITATION.sub('', value)
    return bool(_SEARCH.fullmatch(value) or _CHALLENGE.fullmatch(value) or _FACET.fullmatch(value)
                or (_ORDER.match(value) and re.search('事件|災害|事故|転移|時系列|順番|前後が逆', value)))


def context_key(text, excerpts, direct, query, details, skip, safe):
    """直近最大3往復の本人欄に限る。別の話、削除・中断・不明の発話は越えない。"""
    from ravora.developer_subject import recent_questions

    value = cleaned(text)
    correction = disputed_role(value)
    asking = follow(value) or (correction and not _SWITCH.search(correction) and not skip.search(correction))
    # 別の人物名に置き換えたり、一般の発言を作品に関連付けたりしない。
    if not asking and not (direct and re.fullmatch('[ァ-ヴー・]{3,24}', direct[0])):
        return direct
    cues = list(details.findall(value))
    pending = direct
    for index, previous in reversed(recent_questions(excerpts)):
        if (excerpts[index - 1].get('interrupted') or len(previous) > 180 or not safe(previous)
                or _SWITCH.search(previous) or (skip.search(previous) and not challenge(previous))):
            break
        if follow(previous):
            if not cues:
                cues = details.findall(previous)
            continue
        key = query(previous)
        name = cleaned(previous)
        if not key and (re.fullmatch(r'[a-zA-Z]{3,24}(?: [a-zA-Z]{2,24})?', name)
                        or compound(name) or re.fullmatch('[一-龥々ァ-ヴー]{2,24}', name)):
            key = query(name, partial=True)
        if not key:
            break
        term, prior = key
        if pending:
            pair = compound(term)
            if term != pending[0] and (not pair or pair[1] != pending[0]):
                break
        pending = term, tuple(dict.fromkeys(cues or prior))[:5]
        # 「作品の人物 → 人物の人気 → それは本当？」で別の同名記事を選ばない。
        if not re.fullmatch('[ァ-ヴー・]{3,24}', term):
            break
        cues = list(pending[1])
    return pending
