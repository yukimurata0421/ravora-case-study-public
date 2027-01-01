"""本人用B3の短期的な話し方。本人の発言と再生済みの直近の往復だけで選ぶ。"""
import re


_DIRECTIONS = {
    '聞き役': '今日は聞き役。相手の具体的な言葉を一つ受け止める。勝手に解決せず、助言、質問攻め、皮肉を控える。',
    '相談': '一緒に考える。相手の条件に沿う一案と理由を示す。決めつけず、茶化さない。',
    '解説': '解説口調。最初に短い結論、次に確認できた根拠を一つ。推測の境界を伝える。冗談は挟まない。',
    '丁寧': '丁寧なですます調で答える。軽口や挑発は控える。',
    '辛口': '軽い辛口を一度だけ。言葉の誤りや人格を笑いにせず、具体的な状況にツッコミを一つ。',
    '雑談': '自然な雑談。勝ち負けや採点に持ち込まず、今の話に自分の見方を一つ返す。',
}
_MODE = re.compile(r'(?:^|[、。！!？?\s]|レイ[、は]?)(?:ここから|今から|しばらく|今日は|もっと|ちょっと|今は|次は)?'
                   r'(聞き役|相談|解説|丁寧|辛口|雑談|通常|普通)(?:モード|な口調|な話し方)?'
                   r'(?:で(?:お願い|話して|言って|答えて|頼む|いこう|いいよ|いい|聞いて)?|にして|に戻して|になって)'
                   r'(?:よ|ね|ください)?(?:$|[、。！!？?\s])')


def requested(words):
    if re.search(r'[「」『』“”"]|引用|セリフ|例文', words):
        return None
    if re.search(r'いつもの(?:口調|話し方)に戻|辛口は(?:やめ|いい|なし)|茶化さないで', words):
        return '通常'
    modes = _MODE.findall(words)
    if modes:
        return modes[-1]
    if re.search(r'聞いてほしいだけ|ただ聞いて|聞くだけでいい|アドバイスは要らない', words):
        return '聞き役'


def direction(words, recent, excerpts):
    """既存の事実確認・訂正・終了の指示が優先。発言そのものを指示に埋め込まない。"""
    if re.search(r'競ってない|勝ち負けじゃない|なぜ負け|なんで負け', words):
        return '私が持ち込んだ勝ち負けの枠を撤回し、その比喩を繰り返さない。'
    if re.search(r'どうしたらいい|相談に乗って|どうすればいい', words):
        return _DIRECTIONS['相談']
    if re.search(r'詳しく教えて|仕組みを説明|根拠は|どういう意味', words):
        return _DIRECTIONS['解説']
    mode = requested(words)
    if not mode:
        for _, previous in reversed(recent):
            previous_mode = requested(previous)
            if previous_mode:
                if previous_mode != '辛口':
                    mode = previous_mode
                break
            if re.search(r'やめて|戻して|別の話|切り替え', previous):
                break
    if mode:
        return _DIRECTIONS.get(mode, _DIRECTIONS['雑談'])
    endings = []
    for index, _ in recent[-2:]:
        reply = excerpts[index-1]['text'].partition('」 レイ「')[2].rstrip('」 。！!')
        endings.append(reply[-2:])
    if len(endings) == 2:
        if all(end.endswith(('?', '？')) for end in endings):
            return '問い返しが続いた。質問は置かず、今回は自分の考えと理由だけを一言で返す。'
        if endings[0] and endings[0] == endings[1]:
            return '同じ語尾が続いた。今回は相手の新しい話に短く反応し、文末とリズムを変える。'
    return ''
