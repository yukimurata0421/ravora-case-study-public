"""レイ本人の発話にだけ使う、生活歴と同じ発話内の言い直しの検査。"""
import re
import unicodedata


LIFE = re.compile(
    r'我が家|わが家|うちの(?:家|部屋|台所|冷蔵庫|親|子)|'
    r'私(?:の|んちの?)(?:家|部屋|実家|母|父|祖父|祖母|子ども|財布|鞄|かばん|冷蔵庫|愛用品)|'
    r'我が実家|(?:家族|実家|自宅)(?:と|で|の).{0,28}(?:数え|計算し|使っ|買っ|暮らし|食べ|置い)た|'
    r'家族で使う(?:頻度|量|枚数).{0,12}(?:計算し直し|数えてみ)|'
    r'(?:子供|子ども|小さい|学生)の頃|昔の私|実際に.{0,16}(?:やって|試して|使って|買って|食べて)みた|'
    r'(?:思い出|記憶)が(?:ある|よみがえ|蘇)|(?:感触|感覚|香り|匂い|味|焦り|足取り)を思い出|'
    r'(?:前にも?|昔|以前|この前|こないだ|昨日|先週|去年).{0,15}(?:買っ|使っ|行っ|住んで|食べ|持ってい)た(?:よ|ね|んだ|こと|気が)|'
    r'(?:買っ|使っ|食べ|行っ|持ってい|持って|飲ん)た(?:ことがある|記憶|覚え|気がする)|'
    r'(?:持って|使って|買って)(?:た|いた)(?:っけ|気が|はず)|'
    r'(?:今回|結局|私も?).{0,12}(?:勢い|安さ|値引き|誘惑)に負け(?:ちゃっ|てしまっ)た|'
    r'(?:買っ|着てみ|掛け|使っ|使ってみ|食べ|乗っ)た(?:とき|時).{0,28}(?:笑っちゃった|驚いた|びっくりした|思った|後悔した)|'
    r'(?:買っ|食べ|使っ|注文し|かごに入れ|カゴに入れ)(?:ちゃった|た|てしまった)(?:[、。!]|$|けど|から|の(?:[。よね]|$)|んだ|よ|わ|ばかり)|'
    r'(?:日々|当時|姿|寒さ|暑さ|手触り|光景|経験|暮らし|あの日)(?:を|まで)(?:少し|ふと)?思い出す|'
    r'私(?:自身|個人)?(?:も|が|は|の場合は?|、)?[^。!?]{0,32}(?:(?:普段|ふだん)(?!使い)|日頃|毎朝|毎晩|愛用|常備|'
    r'通勤|通学|持ってる|持ってい[るた]|使ってる|食べてる|買ってる|(?<!想像|連想|予想)しがち|がマスト|が日課|のが習慣|ばかり使|'
    r'我慢するだけでも大変|お腹がすくと)|'
    r'(?:普段|ふだん|いつも|毎朝|毎日|毎晩)(?:の)?私(?:は|も|が)|'
    r'私(?:も|は|が|、).{0,10}久しぶりに|(?:ばかり|いつも).{0,12}(?:てる|ている|がち[なの])私(?:は|も|に)|'
    r'(?:家|部屋|手元|机|自宅)に(?:も|は)?(?:もう|すでに)?(?:同じのが)?(?:置いてある|あるんだ|持ってる)')
HYPOTHESIS = re.compile(r'(?<!か)もし(?:も)?(?!かし)|私(?:だったら|なら|だとしたら)|たら|ならば|とすれば|仮に|想像する')


def invented_life(text):
    """好みと仮定は残す。前文の仮定で、次の文の購入・所有を正当化しない。"""
    text = unicodedata.normalize('NFKC', text).replace('わたし', '私')
    for sentence in re.split('[。!?]', text):
        for m in LIFE.finditer(sentence):
            # 「私なら買ったけど」も仮定。一方「私なら、普段使ってる〜」は所有を前提にしている。
            if HYPOTHESIS.search(sentence[:m.start()]) and re.match('買っ|食べ|使っ|注文し|(?:カゴ|かご)に入れ', m[0]):
                continue
            return True
    return False


def _core(text):
    text = unicodedata.normalize('NFKC', text)
    text = re.sub(r'^(?:ちなみに|それに|それと|あと|やっぱり|もしも?|私なら|私だったら|私は|[、….\s])+', '', text)
    text = re.sub(r'(?:という記録がある|だと答える人が多い|みたい|んだって|そうだ|らしい|んだ|だね|と思う|かも|かな|な|よ|ね|[。!])++$', '', text)
    text = re.sub('必要|欲しい|ほしい', '必要', text)
    text = re.sub(r'(?<=[一-龥ァ-ヶー])[はもの](?=[一-龥ァ-ヶー])', '', text)
    return re.sub(r'[、\s]', '', text)


def _condition(text):
    match = re.match(r'(.{1,32}?)(?:ったら|たら|なら|れば|場合は?)[、,]?(.*)', text)
    if not match:
        return '', ''
    stem, choice = match.groups()
    return stem, re.sub(r'^(?:私なら|私は|私だったら|[、,])+', '', choice)


def repeats(text, previous):
    """語尾だけの違いと、同じ条件で同じ行動を再提示する文を検出する。"""
    if not text or re.search('[？?「『]', text):
        return False
    key = _core(text)
    if len(key) < 6:
        return False
    cond, choice = _condition(key)
    numeral = r'\d+(?:\.\d+)?|[一二三四五六七八九十百千万]+(?=[日月年人個本回円時分枚])'
    numbers = re.findall(numeral, key)
    negative = r'ない|なく|なかっ|ません|できず|ぬ$'
    for old in previous:
        if re.search('[？?「『]', old):
            continue
        other = _core(old)
        if key == other:
            return True
        if (numbers != re.findall(numeral, other)
                or len(re.findall(negative, key)) != len(re.findall(negative, other))):
            continue
        if cond:
            prior, action = _condition(other)
            # 省略のある言い直しだけを除く。晴れと雨、違う結論や後から加えた理由は残す。
            if prior and not (prior.startswith(cond) or cond.startswith(prior)):
                continue
            if prior and len(choice) >= 7 and action.endswith(choice):
                return True
        if min(len(key), len(other)) < 13 or len(key) > len(other) + 3:
            continue
        pairs = {key[i:i+2] for i in range(len(key)-1)}
        if len(pairs) >= 10 and sum(p in other for p in pairs) >= .81 * len(pairs):
            return True
    return False


def style_marks(text):
    """原稿を持ち越さず、繰り返しやすい言い回しだけを取り出す。"""
    return tuple(re.findall(r'かも(?=[。！]|$)|かな(?=[あぁ]?(?:[。！]|$))|(?<!か)もし(?!かし)|見通し|……', text))


def vary_aside(text, recent):
    """意味と推量を保てる口語の形だけ調整する。引用と報道は呼び出し側でも除外する。"""
    if re.search(r'[「」『』]', text):
        return text
    if 'もし' in recent and re.match(r'^もし(?!かし|もし)も?[^。！？]+(?:なら|たら|れば|としたら)', text):
        text = re.sub('^もしも?、?', '', text)
    if 'かも' in recent:
        text = re.sub(r'([ちじ]ゃ)うかも。$', r'\1いそうだな。', text)
        text = re.sub(r'(迷|使|買)うかも。$', r'\1いそうだな。', text)
        text = re.sub('悩むかも。$', '悩みそうだな。', text)
        text = re.sub('かも。$', 'かもしれないね。', text)
    if 'かな' in recent and re.search('私(?:なら|だったら|は)', text):
        text = re.sub('選ぶかな。$', '選びたいな。', text)
        text = re.sub('にするかな。$', 'にしたいな。', text)
    return text
