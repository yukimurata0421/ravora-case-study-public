"""本人用の百科事典回答。応答に渡した一件の抜粋と、読み上げる主張を照合する。"""
import re
import unicodedata

from ravora import wiki_subject


def _words(value):
    return re.sub(r'[\s,]', '', unicodedata.normalize('NFKC', value)).replace('メートル', 'm')


# 単なる見出しの数字や「一つ」「一緒」では判定しない。
_QUANTITY = re.compile(
    r'(?<![0-9.])(?:[0-9]+(?:\.[0-9]+)?|[〇零一二三四五六七八九十百千万億]+)'
    r'(?:万|億|千)?(?:年|月|日|位|人|票|部|歳|%|km|m|円|巻|話|回|倍)')
_UNCERTAIN = re.compile(r'わから|分から|不明|確認できな|判断できな|断定できな|根拠がな|載っていな|見つから')
_SEARCHED = re.compile(r'調べ(?:たら|てみた|たところ)|(?:検索|確認)(?:した|できた)|'
                       r'(?:記事|資料|ウィキ|[Ww]iki).{0,10}(?:によると|載って|書い|ある|では)')
_POPULAR = re.compile(r'順位|人気投票|ランキング|一番人気|人気(?:が高|があ|は高|だ|で|の|者|よ|ね|キャラ)|大人気|上位|[0-9一二三四五六七八九十]位')
_POLL = re.compile(r'投票|調査|ランキング|[0-9一二三四五六七八九十]位|票を獲得')
_CLAUSE = re.compile(r'[。!?…]|(?:けども?|だが|ですが|ものの|とはいえ)[、]?')
_ORDER = re.compile(r'(?:事件|災害|事故|転移)(?:が起きた|があった|よりも?|の)?(?:すぐ)?(前|後|あと|まえ|時|とき)'
                    r'[^。!?…]{0,24}(?:教[師え]|師匠|雇わ|出会)')
_ROLE = re.compile(r'(?:師匠|家庭教師|教え始め|出会い|雇われ)[^。!?…]{0,9}(?:事件|災害|事故|転移)(?:が起きる|の|よりも?)?(前|後|あと|まえ|時|とき)')
_TEACHING = re.compile(r'([ァ-ヴー・]{3,24})の(前|後|あと|まえ)[、]?([ァ-ヴー・]{3,24})に[^。!?…]{0,12}教え')
_CHANGE = re.compile(r'訂正|言い直|取り消|撤回|間違|私の誤り|勘違い|正しくは|ごめん|誤って|逆だった|逆ね')


def _order(value):
    if m := _ORDER.search(value) or _ROLE.search(value):
        if m[1] in ('とき', '時'):
            return '時'
        return '前' if m[1] in ('前', 'まえ') else '後'
    return ''


_EVENT_WORD = re.compile('事件|災害|事故|転移')
_PART = re.compile('家庭教師|師匠|教師|教え始め|教わ')
_RELATIVE = re.compile(r'(家庭教師|教師|師匠|事件|事故|災害|転移)(?:の(?:ほう|方))?(?:が|は)(先|後|あと)')


def _unsupported_order(value, proof, question=''):
    """時期と関係が同じ文で確認できるか。抜粋内の文の並びは根拠にしない。"""
    passages = re.split('[。…!?]', proof)
    event_in_question = _EVENT_WORD.search(question) if _PART.search(question) else None
    for claim in _CLAUSE.split(value):
        if _UNCERTAIN.search(claim):
            continue
        # 「家庭教師が先」のような短答は、質問にある事件との関係に直して照合する。
        if event_in_question:
            if m := _RELATIVE.search(claim):
                role_first = m[2] == '先' if _PART.fullmatch(m[1]) else m[2] != '先'
                direction = '前' if role_first else '後'
            elif re.search(r'教わった(?:後|あと)[^。]{0,20}(?:事件|事故|災害|転移)', claim):
                direction = '前'
            else:
                direction = ''
            if direction and not any(event_in_question[0] in p and _PART.search(p) and _order(p) == direction
                                     for p in passages):
                return True
        if m := _TEACHING.search(claim):
            if not any(x.groups() == m.groups() for p in passages for x in _TEACHING.finditer(p)):
                return True
        if stated := _order(claim):
            event = re.search('事件|災害|事故|転移', claim)[0]
            if not any(event in part and _order(part) == stated for part in passages):
                return True
    # 「災害には遭わなかった。後に教師に」のように文をまたぐ主張も分けて検査する。
    if re.search(r'(?:事件|災害|事故|転移)[^。]{0,30}。(?:その)?後[に、][^。]{0,20}(?:家庭教師|師匠|教え始め)', value):
        return not any(_order(part) == '後' for part in passages)
    return False


def _unique_height(article):
    # 例示、範囲、旧記録、関連施設の高さを本文から取り出さない。
    title = _words(article['title'])
    pattern = re.compile(re.escape(title) + r'の(?P<label>高さ|標高|全高)(?:は|が)(?P<height>約?[0-9]{1,5}(?:[.][0-9]{1,3})?m)(?:。|です。|である。|$)')
    values = set()
    for line in (article['lead'], article.get('detail', '')):
        for sentence in _words(line).split('。'):
            if found := pattern.fullmatch(sentence):
                values.add(found.group('height'))
    if len(values) == 1:
        return values.pop().removesuffix('m') + 'メートル'
    return ''


def verify(text, speech, key, article):
    """本文の転記はしない。断定できない場合には範囲を示して保留する。"""
    value = _words(speech)
    recheck = wiki_subject.challenge(text) or bool(wiki_subject.disputed_role(text))
    if not article:
        if recheck:
            return 'さっきの断定は取り消すわ。今の資料では確かめられなかったの。'
        if _SEARCHED.search(value) or re.search(r'調べて|探して|検索して|ウィキペディア|wikipedia', text, re.I):
            return '保存した日本語版では記事を特定できなかったわ。正式な表記を教えてくれる？'
        return ''
    if article.get('ambiguous') and not re.search(r'[?？]|候補|同名|のことなら', value):
        return '同じ名前の候補があるわ。どの分野の話か教えてくれる？'
    term, cues = key
    pair = wiki_subject.compound(term)
    detail = article.get('detail', '')
    # 作品の発行部数や刊行年は、登場人物の人気や作中の年代の証拠にならない。
    proof = _words(article['lead'] + '。' + detail)
    if pair and _words(article['title']) != _words(term):
        # 検索用には人物の前後の文も取るが、別人の投票結果や作品の数字は借りない。
        name = _words(pair[1])
        proof = '。'.join(part for part in re.split('[。…！？!?]', proof) if name in part)
        if '性格' in cues:
            if (not any(wiki_subject.describes_personality(s, name) for s in proof.split('。'))
                    or (value.count(name) > 1 and re.search(r'師匠(?:の|だった)' + re.escape(name), value))):
                return 'この抜粋だけでは、本人の性格までは確かめられないわ。'
    # 「人気は高い。ただし順位は不明」の後半は、前半の断定を取り消していない。
    if not _POLL.search(proof) and any(_POPULAR.search(part) and not _UNCERTAIN.search(part)
                                      for part in _CLAUSE.split(value)):
        return '人気の度合いまでは、この記事に裏付けがないわ。'
    if set(_QUANTITY.findall(value)) - set(_QUANTITY.findall(proof)):
        if (not pair and '高さ' in cues and not article.get('ambiguous')
                and (height := _unique_height(article))):
            return ('さっきの数字を訂正するわ。' if recheck else '') + f'記事では高さは{height}よ。'
        return 'その数字は記事の抜粋で確認できなかったわ。' if not recheck else 'さっきの数字は撤回するわ。根拠を確認できなかったの。'
    corrected = _order(_words(text))
    if _unsupported_order(value, proof, _words(text)):
        if recheck or (corrected and corrected != _order(value)):
            return '順番を断定したのは取り消すわ。この記事の抜粋だけでは前後まで確かめられないの。'
        return 'その出来事と役割の順番は、この記事の抜粋だけでは断定できないわ。'
    if recheck and not _CHANGE.search(value) and _UNCERTAIN.search(value):
        return 'さっきの断定は取り消すわ。記事で裏付けられなかったの。'
    return ''
