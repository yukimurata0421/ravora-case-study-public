"""句読点がない日本語の途中認識。切り出すのは検索・応答用の手掛かりに限る。"""
from contextlib import contextmanager
from contextvars import ContextVar
import re


# 使うのは該当した短い注釈だけ。方言の設定、年齢、地名、本人の例文は送らない。
# 訂正前の語は再利用せず、辞書で認識文やDBへの照会を置き換えない。
_SPEAKER = ContextVar('voice_dialects', default=())

# 現在の一入力だけ。全文が改訂されたら差し替え、以前の仮説を連結しない。
_FOCUS = ContextVar('voice_request_focus', default=None)
# 本人用の一回答分。30秒のPCM上限には、英数字の読みや間の分も余裕を取る。
# 音声の秒数は別途、仮合成と送出の両方で検査する。
OWNER_SPEECH_CHARS = 96
_COUNT = re.compile(
    r'(?:[0-9０-９一二三四五六七八九十]{1,3}(?:作品|つ|個|件|点|本|枚|案|曲|冊|種類|人|候補)|'
    r'(?:ひと|ふた|みっ|よっ|いつ|むっ|なな|やっ|ここの)つ)(?!目)')
_TASK = re.compile(r'選[ぶんびべぼ]|えら[ぶんびべぼ]|挙げ|あげて|出して|紹介|決め|候補|考えて|比べ|並べ|教えて')
_REPLACE = re.compile(r'(?:じゃなく(?:て)?|ではなく(?:て)?|訂正(?:して|する)?|言い直すと|やっぱり|(?:^|[。！？、,])いや[、,]?)')
_SCOPE = re.compile(r'だけ|に限|を除|なしで|別々|それぞれ|ずつ|先に|まず|後から|あとから|最後に|かぶっ|被っ|重なっ|場合|順番|順[とはで]|分けて')
_WITHDRAW = re.compile(r'(?:やめ(?:よう|て|とこ)|取り(?:消し|消す)|ここまでにし|要らない|いらない|答えなくていい)')


def partner_b2_enabled():
    state = _FOCUS.get()
    return bool(state and state.get('partner_b2') and state.get('short_lead'))


def owner_clause_enabled():
    state = _FOCUS.get()
    return bool(state and state.get('owner_clause') and state.get('short_lead'))


@contextmanager
def request_focus(enabled, *, short_lead=False, owner_trial=None):
    token = _FOCUS.set({'short_lead': short_lead, 'partner_b2': owner_trial in ('B2', 'B3'),
                        'owner_clause': owner_trial == 'B3'} if enabled else None)
    try:
        yield
    finally:
        _FOCUS.reset(token)


def short_lead_enabled():
    """本人用マイクの一入力だけで、下書きと確定に同じ区切りを使う。"""
    state = _FOCUS.get()
    return bool(state and state.get('short_lead'))


def _instructions(text):
    """発話からの短い引用だけを抽出。却下された数量を下書きに復活させない。"""
    if not 28 <= len(text) <= 1000 or re.search(r'[「」『』“”"]', text):
        return {}
    changes = list(_REPLACE.finditer(text))
    correction = changes[-1].end() if changes else 0
    tail = text[correction:].lstrip('、,。 ')
    if not tail or _WITHDRAW.search(tail) or not _TASK.search(text):
        return {}
    counts = list(_COUNT.finditer(tail))
    data = {}
    if counts:
        data['個数の指定'] = list(dict.fromkeys(m.group() for m in counts[-3:]))
    if correction:
        data['言い直した箇所'] = tail[:70]
    ranges = []
    for hit in _SCOPE.finditer(tail):
        lo, hi = max(0, hit.start()-14), min(len(tail), hit.end()+18)
        if ranges and lo <= ranges[-1][1]:
            lo = ranges.pop()[0]
        ranges.append((lo,hi))
    if ranges:
        # 離れた二つの基準と、最後に加えた例外の両方を残す。
        keep = ranges if len(ranges) <= 3 else [ranges[0], *ranges[-2:]]
        data['順序・範囲の指定'] = [tail[lo:hi] if hi-lo <= 96
                                else tail[lo:lo+42] + '…' + tail[hi-53:hi] for lo,hi in keep]
    return data


def update_focus(text):
    """短窓からは呼ばない。途中と確定で同じ文なら同じ解釈を使う。"""
    state = _FOCUS.get()
    if state is None:
        return {}
    if state.get('text') != text:
        state.update(text=text, cues=_instructions(text))
    return state['cues']
_SPONTANEOUS = r'(?:(?:押|お)ささ|(?:送|おく)らさ|(?:書|か)かさ|触らさ|見ささ|入らさ|開かさ)'
_HOKKAIDO = (
    (_SPONTANEOUS + r'(?:った|る|って)', '「〜ささる／らさる」は意図せず起きた場合もある'),
    (_SPONTANEOUS + r'ら(?:ない|んない|なかった|なくて)', '「〜さらない」は状況的にできないことも指す'),
    # 「いっしょ」と読めるときは、形容詞・否定などの語尾が見える場合に絞る。
    (r'(?:(?<!い)っ|(?<!みん)ないっ?|[いした良無悪早速遅寒暑冷多少高安近遠長短白強弱]いっ?|行く|する|てる)'
     r'しょ(?:や|ね)?(?:[。？！!?、,]|$)',
     '「っしょ」は推量、または相手に確認や同意を求めることがある'),
    (r'(?:^|[。？！!?、,])(?:したっけ(?![？?])|したらね)', '「したっけ」などはつなぎか別れの挨拶。続きを優先'),
    (r'(?:^|[。？！!?、,])なんも(?:[、,]?なんも|だよ|さ|(?=[。！!]?$))(?:[。！!、,]|$)',
     '「なんも」は大丈夫、気にしないでの意味もある'),
    (r'なん?まら', '「なまら」はとても'),
    (r'[しひ]ゃっこ[いくか]', '「しゃっこい」は冷たい'),
    (r'(?<!ご)めんこ[いくか]', '「めんこい」はかわいい'),
    (r'(?<!く)いず(?:い|くて)', '「いずい」は違和感があること'),
    (r'なんぼ|何ぼ', '「なんぼ」は値段や数量をたずねることがある'),
    (r'手袋(?:を)?(?:は|履)[くいか]', '「手袋をはく」は手袋をつけること'),
    (r'ごみ(?:を)?(?:投|な)げ', '「ゴミを投げる」は捨てることも指す'),
    (r'ばくりっこ|(?<!さ)ばく(?:る(?:か|べ|[。？！!?]|$)|っ[てた])', '「ばくる」は交換のこともある'),
    (r'あおたん|青たん', '「青たん」はあざを指すことがある'),
    (r'こちょば[いし]|こそば[いゆ]', '「こちょばい」などはくすぐったいこと'),
)
_EXTRA = (
    (r'だべ(?:さ|か|や)?(?:[。？！!?、,]|$)', '「だべさ」などは推量や同意の場合もある。依頼と決めつけない'),
    (r'(?:行く|いく|する|やる|帰る|いい)べ(?:か|や)?(?:[。？！!?、,]|$)',
     '「〜べ」は誘いや推量、確認の場合がある'),
    (r'しばれ[るたて]', '「しばれる」はひどく冷え込むこと'),
    (r'(?:もう|ほんと|本当|なまら|すごい|で|が|は|^)、?わや(?:だ|に|で|な|[。！？!?]|$)', '「わや」はひどい状態を表すことがある'),
)
_HINTS = {key: tuple((re.compile(term), meaning) for term, meaning in entries)
          for key, entries in (('hokkaido', _HOKKAIDO), ('hokkaido_extra', _EXTRA))}
_KANA = {k: k - 0x60 for k in range(ord('ァ'), ord('ヶ') + 1)}


@contextmanager
def speaker_dialects(groups):
    """同時に開いた会話や配信に設定を混ぜない。"""
    token = _SPEAKER.set(groups)
    try:
        yield
    finally:
        _SPEAKER.reset(token)


def dialect_hint(text):
    groups = _SPEAKER.get()
    if not groups:
        return ''
    # STTによるカタカナ表記も注釈の照合時だけまとめる。
    compact = re.sub(r'\s+', '', text).translate(_KANA)
    hints = [meaning for key, entries in _HINTS.items() if key in groups
             for pattern, meaning in entries if pattern.search(compact)]
    if not hints:
        return ''
    return '\n聞き取りの参考。文脈優先、口調はまねない。' + '。'.join(hints[:3]) + '。'


def dialect_question(tail, groups):
    """方言の語尾だけでは発話権を移さない。明確な疑問詞と結びを組み合わせる。"""
    if not groups:
        return False
    tail = tail.translate(_KANA)
    return bool(('hokkaido' in groups and re.search(
                    r'(?:いま|今|合計|値段|料金|これ|それ)(?:は|って|で)?(?:なんぼ|何ぼ)(?:なの|になるの)?$', tail))
                or ('hokkaido_extra' in groups and re.search(
                    r'(?:どれ|どこ|どっち|いつ|どんな|いくら|なんぼ|何ぼ|何時|何円|誰|どう)'
                    r'[^、,]{0,14}(?:だべか|したらいいべか)$', tail)))


# 接続中の「ですけど」「と思いますが」や引用の中で話題を分けない。
_END = re.compile(
    r'(?:でした|ました|ません|です|ます|だった)(?:よね|ね|よ|なあ|な)?'
    r'|だ(?:よね|ね|よ|なあ|な)'
    r'|(?:た|る|ない|いい|しい|てる|ちゃう|いたい)(?:よね|よ|ね|かなあ|かな|なあ)'
    r'|(?:しよう|みよう|こう|そう)か|じゃないかなあ?|かもしれないな|だろうな')
_LINK = re.compile(r'(?:けど|けれど|から|が|のに|ので|なら|もん|し|って|とか|と(?:思|言|い|聞)|ら|よ|ね|か|う)')
_SHIFT = re.compile(r'(?:ところで|話は変わ|それより|それはさておき|話を戻|別の話|じゃあ|では次|悪いけど|'
                    r'ごめん(?:ね)?[、,]?|(?<![ァ-ヺ])(?:で)?レイ(?:はどう|なら|的に|今|その))')
_QUOTE = re.compile(r'[「」『』“”"]')
_QUESTION = re.compile(r'(?:どこ|どう|どれ|どんな|どっち|いくつ|いくら|誰|何|いつ|そんなに?|こんなに?)'
                       r'[^。！？!?]{0,18}(?:ってる|してる|た|なの|ない|する|る|いい)の[？?]?$')


def spoken_parts(text):
    """長い口述の区切り候補。辞書で原文を書き換えず、必ず連続した部分列を返す。"""
    if len(text) < 48 or re.search(r'[。!?！？]', text.rstrip('。!?！？')) or _QUOTE.search(text):
        return [text]
    cuts = {0, len(text)}
    for m in _END.finditer(text):
        if not _LINK.match(text, m.end()):
            cuts.add(m.end())
    cuts.update(m.start() for m in _SHIFT.finditer(text))
    offsets = sorted(cuts)
    return [text[a:b] for a, b in zip(offsets, offsets[1:])]


# 「そうだったかな」は独り言にもなる。相手への依頼や問いと分かる形に限定。
_INVITATION = re.compile(
    r'(?:[てで](?:くれる|もらえる)(?:かな|かしら|でしょうか)'
    r'|(?:何|なに|どう|どこ|誰|いつ|どの|どんな|いくら|どっち|どれ)'
    r'[^。！？!?]{0,19}(?:した|だった|た|なの|てる|る)っけ'
    r'|(?:について|の話(?:を)?|のこと(?:を)?|って)(?:何か)?(?:覚えて|知って)(?:る|いる|ますか)'
    r'|(?:今|今日|きょう|最近|そっち|あなた|君|レイ)[^。！？!?]{0,9}どんな(?:気分|調子|感じ))$')
_EXAMPLE = re.compile(r'待って|待つ|くれないで|引用|例文|台詞|セリフ|独り言|心の中|口癖|例えば|それとも')


def local_invitation(text):
    """区切りで「考え中」と取り違えやすい口語の依頼。待機や引用を優先する。"""
    tail = re.sub(r'\s+', '', text[-80:]).rstrip('。？！!?')
    return bool(not _QUOTE.search(tail) and not _EXAMPLE.search(tail) and _INVITATION.search(tail))


def statement_preview(text):
    """短い言い切りでの下書き候補。単独では聞き取りの終了に使わない。"""
    text = re.sub(r'\s+', '', text).rstrip('。！!')
    if not 7 <= len(text) <= 48 or _QUOTE.search(text) or _EXAMPLE.search(text):
        return False
    return bool(re.search(r'(?:[たいけせれ]るよ|[っといれしけ]たよ|(?:行か|し|れ|ら|わ|さ|たく)ない(?:よ)?|'
                          r'(?:完了|終了|解決)した|できました|終わったよ|はここで終わり)$', text))


def local_question(text, *, snapshot=False):
    """疑問符を補わず、終止形の口語の問いかけだけを拾う。"""
    tail = re.sub(r'\s+', '', text[-48:])
    return bool(not _QUOTE.search(tail) and (_QUESTION.search(tail)
                or (snapshot and re.search(r'覚えて(?:る|いる|いますか)[？?]$', tail))))


def local_withdrawal(text):
    """中止の依頼に補足まで付いたときの下書き用。集音の終了判定には使わない。"""
    from ravora.luna_voice import _closing_with_note
    return (not re.search(r'引用|例文|台詞|セリフ|発言例|「|」|『|』|["“”]', text[-120:])
            and _closing_with_note(text))
