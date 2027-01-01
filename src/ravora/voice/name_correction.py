"""日本語の呼び名の補正。認識済みの区間と文字位置の対応を保つ。"""

import re


# 短窓には語の前半がないことがある。「事例」の途中から始まっても人名にしない。
# 読みと後続語の両方を限定し、単語の境界が曖昧な箇所では復号文を維持する。
_RAY_SOUND = re.compile(
    r'(?:^|[\s、,。！？!?をもはがにとで]|けど|ねえ|おい|よし|ちょっと|えっと|じゃあ|あの|やっぱり)'
    r'(?P<name>例|霊|零|玲|れい|レイ[ンー]?|[Rr][Aa][Yy])'
    r'(?P<cue>[、, ]*(?:笑って|怒って|喜んで|泣いて|驚いて|照れて|話して|教えて|聞こえ|きこえ|おはよう|こんにちは|こんばんは|おやすみ)'
    r'|(?:って|は|が|も)(?:さ[、,]?)?(?:稼[いげぐ]|喋|しゃべ|何(?:を|か)話|話して|話す|覚えて|覚えた|住む|住みたい|生まれ|食べたい|歌って|考えて|考えた|知って|何歳|何が好き|何色が好き|どこに住)'
    r'|の(?:見た目|アバター|立ち絵|口調|誕生日|好きな色|好きな食べ物|開発者|声質|声が|声は|返答速度|返事が)'
    r'|を(?:作った|開発した|動かして(?:い)?る(?:GPU?|グラボ|パソコン|サーバー)))',
    re.I,
)
_LITERAL = re.compile(
    r'[「」『』"“”]|誤認|文字起こし|漢字|誤変換|変換して|表記|例え[ばる]|(?:その|この|あの)例|具体例|例示|例文|悪霊|心霊|幽霊'
)


def name_edits(text):
    """全文で判断する。元の照合・保護判定を変えうる文は対象外。"""
    if not text or _LITERAL.search(text):
        return ()
    spans = []
    for match in _RAY_SOUND.finditer(text):
        name = match['name']
        if name == 'レイ':
            continue
        if name in ('レイン', 'レイー') and not re.match(
            r'[、, ]*(?:聞こえ|きこえ|笑って|怒って)', match['cue']
        ):
            continue
        spans.append(match.span('name'))
    if not spans:
        return ()
    from ravora.developer_reference import safe

    changed = rename(text, spans)
    if len(changed) > 1000 or not safe(text) or not safe(changed):
        return ()
    return spans


def rename(text, spans):
    for start, end in reversed(spans):
        text = text[:start] + 'レイ' + text[end:]
    return text


# 本人の会話で繰り返す固有名。見出し単独では補正しない。
# 全て同じ文字数とし、途中認識の確定文字数や境界をずらさない。
_OWNER_TERMS = tuple((re.compile(context, re.I), re.compile(wrong), expected) for context, wrong, expected in (
    (r'ロ[キク]シー|ミグルディア|ルーデウス|異世界|フィギュア', '無色転生', '無職転生'),
    (r'無[職色]転生|ミグルディア|ルーデウス|魔力災害|災害.{0,40}王子の家庭教師|王子の家庭教師.{0,40}災害', 'ロクシー', 'ロキシー'),
    (r'秋葉|パソコン|中古|パーツ|ウィキペディア|Wikipedia', 'ジャンパラ', 'じゃんぱら'),
    (r'秋葉|パソコン|グラボ|パーツ', r'つくも(?=の(?:リユース|中古|店舗|本店|パーツ))', 'ツクモ'),
))


def owner_terms(text):
    """本人用。長さを変えない文脈付き同音補正。曖昧な人名や引用には触れない。"""
    if not text or _LITERAL.search(text) or re.search(r'誤記|同音|聞き違|という字|表現|言葉遊び', text):
        return text
    value = text
    if re.search(r'インフレ|デフレ|為替|通貨安|中央銀行', text) and not re.search(
        r'創作|小説|ゲーム|ファンタジー|架空', text
    ):
        value = value.replace('地獄の通貨', '自国の通貨')
    if re.search(r'ウィキ|Wikipedia|検索|辞書|知識|事典|ごと', text, re.I):
        value = re.sub(r'百科事[前年]', '百科事典', value)
    if re.search(r'ルナ|ChatGPT|OpenAI|言語モデル', text, re.I):
        value = re.sub(r'(?<![a-z])gbt(?![a-z])', 'GPT', value, flags=re.I)
    if not re.search(r'じゃなく|ではなく|と書|のつづり|読み方|聞き間違|パロディ|という名前に', text):
        # 塔そのものの寸法を尋ねた場合だけ。学校名・全校生徒・引用は置換しない。
        value = re.sub(r'((?:スカイツリー|タワー|電波塔|展望塔|テレビ塔)の)全校'
                       r'(?=を(?:調べて|教えて|検索して)|は(?:何|なん)メートル)',
                       r'\1全高', value)
        for subject, wrong, expected in _OWNER_TERMS:
            if subject.search(text):
                value = wrong.sub(expected, value)
    # 本人用のNanoが末尾の疑問符の幅だけを変えた時も、同じ全文から
    # 同じ要求を構築する。意味の異なる句点や数字、引用内の記号は変更しない。
    if (value.endswith('?') and len(value) >= 5
            and not re.search(r'https?://|[?？!！]\?|記号|半角|全角|疑問符|そのまま|原文|コード', value)):
        value = value[:-1] + '？'
    if value == text:
        return text
    from ravora import developer_reference as ref

    if len(value) != len(text) or not all(ref.safe(q) and not ref.held(q) for q in (text, value)):
        return text
    return value


def owner_final(text):
    """文字数の変わる固有名は最終認識でのみ直す。変換前後で送信可否を確認する。"""
    value = owner_terms(text)
    if _LITERAL.search(text) or re.search(r'じゃなく|ではなく|誤記|同音|聞き違|言葉遊び|表現|読み方', text):
        return value
    if re.search(r'GTX|1070|1080', text, re.I) and 'パーシャル世代' in text:
        edited = value.replace('パーシャル世代', 'パスカル世代')
    elif re.fullmatch(r'(?:日本語版)?(?:ウィキ(?:ペディア)?|wiki(?:pedia)?)で[、, ]*来ただけの標高'
                      r'(?:を(?:教えて|調べて|検索して)(?:ください)?|は何メートル(?:ですか)?)[。？?！!]*',
                      value, re.I):
        edited = value.replace('来ただけの標高', '北岳の標高')
    else:
        return value
    from ravora import developer_reference as ref

    return edited if all(ref.safe(q) and not ref.held(q) for q in (text, edited)) else value


def normalize_message(event, *, repair=False):
    if event['kind'] not in ('stt_partial', 'stt_block', 'stt_overlap'):
        return event
    raw = event['text']
    if repair and event['kind'] == 'stt_partial':
        fixed = owner_terms(raw)
        # 既に確定・照合した部分を後続の語で遡って変更しない。
        locked = event.get('final_chars') or 0
        # Nanoの全文で確定範囲より後だけの同長補正なら、長い入力でも確定文とそろえる。
        # 短い推測、照合済みの境界、確定した人名の一部には手を触れない。
        suffix_only = (
            type(locked) is int and 0 < locked < len(raw)
            and event.get('snapshot_until_ms') is not None and not event.get('segment_final')
            and not event.get('overlap_chars') and raw[:locked] == fixed[:locked]
        )
        if fixed != raw and not event.get('anchor') and (not locked or suffix_only):
            raw = fixed
            event = dict(event, text=raw)
    edits = name_edits(raw)
    anchor = event.get('anchor')
    if not edits and not anchor:
        return event
    value = dict(event, text=rename(raw, edits))
    for field in ('final_chars', 'overlap_chars'):
        if field in event:
            # 置換語の一部分だけを確定済み・一致済みとは数えない。
            pos = event[field]
            value[field] = sum(2 - (end - start) for start, end in edits if end <= pos) + min(
                [pos] + [start for start, end in edits if start < pos < end]
            )
    if anchor:
        confirmed = rename(anchor, name_edits(anchor))
        value['anchor'] = confirmed if value['text'].startswith(confirmed) else ''
    return value
