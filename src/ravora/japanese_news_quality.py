"""日本語ニュースの最終稿を検査する。未審査の見出しや不採用文は補わない。"""
from collections import Counter
from dataclasses import replace
import re
import unicodedata

from ravora.article_reading import EditionHeld, safe_text


DIGITS = str.maketrans('〇零一二三四五六七八九０１２３４５６７８９', '001234567890123456789')
SERIAL = re.compile(r'(?<![十百千万億\d〇零一二三四五六七八九])[〇零一二三四五六七八九\d]{2,}'
                    r'(?=年度?|月|日|分|歳|勝|点目|回|万件|億円|万円|円|人|名|件|倍|キロ|[%％])')
AMOUNT = re.compile(r'(?<![十百千万億\d.])\d+(?:\.\d+)?(?:億円|万円|円|万件|名|キロ|回|倍(?!率)|点目|勝|月|年前)')
SCORE = re.compile(r'(?<!\d)(\d+)点目')
MILESTONE = re.compile(r'通算\s*([\d,]+)\s*(勝|本塁打|得点|ゴール|安打)')
DECIMAL_ERROR = re.compile(r'([〇零一二三四五六七八九\d]+)端([〇零一二三四五六七八九\d]+)倍')
QUOTED = re.compile(r'「[^」]*」|『[^』]*』|“[^”]*”')


def exchange_line(line):
    """単独で外すと問いか答えだけが残る、日本語記事末の参加部分。"""
    return line.check.startswith(('ja-news/question/', 'ja-news/view/answer-', 'ja-news/view/choice-'))


def without_exchange(chapters):
    for chapter in chapters:
        if chapter is None:
            yield None
        elif kept := tuple(line for line in chapter if not exchange_line(line)):
            yield kept


def incomplete_exchange(lines):
    """短報は問いと答えが別段落のこともある。特集の単独の問いは対象外。"""
    question = answer = False
    for line in lines:
        if re.fullmatch(r'ja-news/question/(?:hook-.+|choice-.+|[0-9]+)', line.check):
            question = True
        if line.check.startswith('ja-news/view/answer-') or (question and line.check.startswith('ja-news/view/choice-')):
            answer = True
    return question != answer


SEAT = r'最前列|最後列|[前後]方席|窓側|通路側|特等席|指定席|自由席|一般席|普通の席|通常席|[一二三四\d]階(?:席)?'
SEAT_PRICE = re.compile(r'(' + SEAT + r')[」』]?(?:の料金|の値段)?[はがの、で]?\s*'
                        r'([〇零一二三四五六七八九十百千\d,万]{1,16})円')


def seat_prices(text):
    """席ごとの明示された価格だけを比較する。一万六千円と16,000円は同額。"""
    for seat, price in SEAT_PRICE.findall(text):
        high, _, low = price.rpartition('万')
        value = 0
        for amount, multiplier in ((high,10000), (low,1)):
            if amount:
                n = numbers(amount+'円')[:-1]
                if not n.isdecimal():
                    break
                value += int(n) * multiplier
        else:
            yield seat, value


def unsupported_premise(text, reference):
    """好みや仮定の中でも、座席からの見え方や付帯サービスは報道内で関係を確認する。"""
    # かぎ括弧で囲った席名、特典名も判断に使う。
    text = unicodedata.normalize('NFKC', text)
    # 価格や席名が一致しても、その場所から何が見えるかは別の事実。
    sight = r'見(?:え|られ|ることができ)|眺められ|観られ|見学でき|一望でき'
    detail = r'手さばき|手捌き|手元|実演|職人|調理|厨房|ステージ|舞台|景色|夜景'
    benefit = r'無料|割引|優先入場|乗り放題|食べ放題|飲み放題|送迎付き|お土産付き'
    features = set(re.findall(benefit, text))
    location = set(re.findall(SEAT, text))
    if location and '円' in text:
        # 価格が両方とも実在していても、席との組み合わせを逆にはできない。
        prices = set(seat_prices(unicodedata.normalize('NFKC', reference)))
        if any(pair not in prices for pair in seat_prices(text)):
            return True
    if location and '特典' in text and not features:
        features.add('特典')
    view = re.search(sight, text) and (location or '目の前' in text or '間近' in text or re.search(detail, text))
    if view:
        features.update(re.findall(detail, text))
    if not features and not (view and location):
        return False
    negative = (r'(?:' + sight + r')(?:ない|ません|ず|なく|なかっ)' if view else
                r'対象外|ではない|じゃない|付かない|なし|ありません')
    for sentence in re.split(r'[。!?\n]|(?:けれど|だが|一方で|ではなく)', unicodedata.normalize('NFKC', reference)):
        if re.search(r'未定|不明|とは限ら|かどうか', sentence) or (view and not re.search(sight, sentence)):
            continue
        if bool(re.search(negative, sentence)) != bool(re.search(negative, text)):
            continue
        if all(k in sentence for k in features | location):
            return False
    return True


def sequence_exchange(rows, chosen, pair, why):
    from ravora.japanese_news_edit import compact, information
    question, answer = sorted(pair)
    body = [i for i in chosen if i not in pair]
    if re.search(r'どうやって|どうすれば|何が必要|手順|何番', rows[question]['speech']):
        return body
    reply = QUOTED.sub('', rows[answer]['speech'])
    choice = information(reply)
    # 既に選択を述べた所感を二重に流さない。審査で必須とされた理由は残す。
    overlap = set()
    for i in body:
        line = rows[i]
        if line['kind'] != 'view':
            continue
        text = QUOTED.sub('', line['speech'])
        if (re.search(r'私(?:だったら|なら|がもし|はまず|だとしたら)', text)
                or (compact(text) and compact(text) == compact(reply))
                or len(information(text) & choice) >= 3):
            overlap.add(i)
    if why in overlap:
        return body
    return [i for i in body if i not in overlap] + [question, answer]


def _integer(match):
    digits = match[0].translate(DIGITS)
    if digits.isdecimal():
        return digits
    parts = re.fullmatch(r'(?:(\d?)千)?(?:(\d?)百)?(?:(\d?)十)?(\d)?', digits)
    if not parts:
        return match[0]
    return str(sum(int(d or '1') * unit for d, unit in zip(parts.groups(), (1000, 100, 10, 1))
                   if d is not None))


def numbers(text):
    text = unicodedata.normalize('NFKC', text)
    text = re.sub(r'(?<=\d),(?=\d{3}(?!\d))', '', text)
    # 比較だけに利用。十、百などを含む日本語の数は桁ごとに変換しない。
    return re.sub(r'[〇零一二三四五六七八九十百千\d]+(?=割|%|パーセント|点目|回|名|キロ|倍|勝|月|年前|円|億円|万円|万件|本塁打|得点|安打|ゴール)',
                  _integer, text)


def numeric_text(text, body):
    text = re.sub(r'(?<=[ぁ-んァ-ヶ一-龥])\.$', '。', text)
    text = re.sub(r'勝負の行(?=を|が|は)', '勝負の行方', text)
    # 日本語の一般語のみ。引用や海外の固有名詞は一括で文字変換しない。
    text = re.sub(r'「[^」]*」|『[^』]*』|家计|计画|会计|合计|统计|时間|场合',
                  lambda m: m[0] if m[0][0] in '「『' else
                  m[0].translate(str.maketrans('计统时场', '計統時場')), text)
    for match in DECIMAL_ERROR.finditer(text):
        value = (match[1]+'.'+match[2]+'倍').translate(DIGITS)
        if value not in AMOUNT.findall(numbers(body)):
            return None
        text = text.replace(match[0], value)
    text = SERIAL.sub(lambda m: m[0].translate(DIGITS), text)
    return re.sub(r'すごいて(?=大きな|話題|評判|反響)', 'すごいって', text.replace('慣り親し', '慣れ親し'))


def _approximate_yen(amount, body):
    """「約700億円」は億・万円を合わせ、明示した桁に丸めて比較する。"""
    match = re.fullmatch(r'([1-9]\d*)億円', amount)
    if not match:
        return False
    value = match[1]
    step = 10000 * 10 ** (len(value) - len(value.rstrip('0')))
    for major, minor in re.findall(r'(?<![\d.])(\d+)億(?:(\d{1,4})万)?円', body):
        yen_10k = int(major)*10000 + int(minor or 0)
        if (yen_10k + step//2)//step * step == int(value)*10000:
            return True
    return False


def check_reports(article, lines):
    """音声の尺で章が削られた後にも、報道の主体と数字が残っているかを見る。"""
    reports = [l for l in lines if l.check.startswith('ja-news/report/')
               and not l.check.endswith(('/trend', '-recap'))]
    if not reports:
        raise EditionHeld(article)
    if article.planned_minutes and not any('/what-' in l.check for l in reports):
        raise EditionHeld(article)
    headline = numbers(article.edition.title)
    lead = numbers(''.join(l.text for l in reports[:4]))
    # 見出しの先頭に明示された主体が本文にもあるのに、編集で消えた場合。
    milestone = MILESTONE.search(headline)
    subject = re.match(r'^(?:【[^】]+】)*([一-龥々ァ-ヶーA-Za-z]{2,12})(?:、|が|は)', headline)
    if subject:
        name = re.sub(r'(?<=..)(?:氏|選手|投手|騎手)$', '', subject[1])
        if name not in lead:
            body = unicodedata.normalize('NFKC', '\n'.join(section[1] for section in article.source_sections))
            aliases = re.findall(r'([一-龥々ァ-ヶー]{2,})\('+re.escape(name)+r'(?=[/)])', body)
            if '全日本空輸' in aliases:
                aliases.append('全日空')
            if (milestone or name in body) and not any(alias in lead for alias in aliases):
                raise EditionHeld(article)
    if milestone:
        # 「前回の4600勝から今回の節目」だけでは人物も今回の記録も分からない。
        result = ''.join(milestone.groups())
        if not re.search(r'(?<!\d)'+result, lead):
            raise EditionHeld(article)
    # 出典や途中の「今回の節目」だけが残る場合に、見出しで推測して補完しない。
    if article.planned_minutes and re.search(r'今回の節目|この記録|この数字|この大台', reports[0].text):
        if not re.search(r'(?:達成|更新|突破|獲得|樹立)', lead):
            raise EditionHeld(article)
    sources = {url: numbers(body) for _, body, url, _ in article.source_sections}
    evidence = {url: set(AMOUNT.findall(body)) for url, body in sources.items()}
    last_goal = None
    for line in reports:
        text = numbers(line.text)
        for match in AMOUNT.finditer(text):
            amount = match[0]
            if (amount.endswith(('点目', '倍', '億円', '万件', '万円')) and
                    amount not in evidence.get(line.source, ())):
                if text[:match.start()].endswith('約') and _approximate_yen(amount, sources.get(line.source, '')):
                    continue
                raise EditionHeld(article)
        # 同じゴールを「これで…」と説明し直した際の食い違い。別の得点は許す。
        for goal in SCORE.findall(text):
            if (last_goal and goal != last_goal and re.match(r'これで|この(?:ゴール|一撃|得点)で', text)
                    and not re.search(r'今季|通算|自身|個人', text)):
                raise EditionHeld(article)
            last_goal = goal


# 終止形だけを置換する。引用、疑問、伝聞や推量の区別は残す。
ENDINGS = (
    ('だわ', 'だね'), ('わね', 'ね'), ('意味がある', '意味があると思うよ'),
    ('と思える', 'と思えるんだ'), ('伝わってくる', '伝わってくるね'),
    ('分かる', '分かるよ'), ('見えてくる', '見えてくるよ'),
    ('からだ', 'からなんだ'), ('についてです', 'の話だよ'),
    ('に入っていました', 'に入っていたよ'), ('でしたよ', 'だったよ'),
    ('のさ', 'んだ'), ('のよ', 'んだよ'),
    ('資料の範囲外だ', '今の情報だけじゃ分からないね'),
    ('興味深い', '気になるな'), ('思い知らされる', '思い知らされるよ'),
    ('見えてこない', '見えてこないね'), ('と感じたからだ', 'と感じたからなんだ'),
    ('だろう', 'だろうね'), ('が見えてきた', 'が見えてきたよ'),
    ('に注目したい', 'に注目したいな'), ('となる', 'になるんだ'),
    ('を確かめてみたい', 'を確かめてみたいな'), ('でしたね', 'だったね'),
    ('と伝えています', 'と伝えているよ'), ('ています', 'ているよ'), ('ていました', 'ていたんだ'),
    ('になりました', 'になったんだ'), ('しました', 'したよ'), ('しまいました', 'しまったよ'),
    ('あります', 'あるよ'), ('思います', '思うよ'), ('感じます', '感じるよ'),
    ('浮かびます', '浮かぶよ'), ('選びます', '選ぶよ'), ('なります', 'なるよ'),
    ('そうです', 'そうだよ'), ('からです', 'からだよ'), ('たいです', 'たいな'),
    ('ないです', 'ないよ'), ('んです', 'んだ'), ('でした', 'だったよ'),
    ('だった', 'だったんだ'), ('ていた', 'ていたんだ'), ('ている', 'ているよ'),
    ('になった', 'になったんだ'), ('にとどまった', 'にとどまったんだ'),
    ('ところだ', 'ところだね'),
)


def conversational(text):
    if (not text.endswith('。') or text.count('「') != text.count('」')
            or text.count('『') != text.count('』')):
        return text
    for suffix, spoken in ENDINGS:
        if text.endswith(suffix+'。'):
            return text.removesuffix(suffix+'。') + spoken + '。'
    return re.sub(r'([一-龥々ァ-ヶー」』])です。$', r'\1だよ。', text)


def opinion_key(text):
    """意見の中心を比較。条件や理由、否定と数字は削らない。"""
    text = unicodedata.normalize('NFKC', text)
    if QUOTED.search(text) or re.search(r'[?？]', text):
        return ''
    core = re.split(r'私(?:なら|としては|は|も)', text)[-1]
    if re.search(r'もし|だったら|のとき|場合|ならば|のに|なければ', text):
        core = text
    core = re.sub(r'^(?:やっぱり|やはり|どうしても|まずは|一番は)', '', core)
    core = re.sub(r'(?:悩んで|迷って)(?:しまう|しまいそう|ちゃう)', '迷う', core)
    core = re.sub(r'どう(?:やって)?(?:点を|得点を)?(?:もぎ取|奪|取)る', 'どう点を取る', core)
    core = re.sub(r'^(?:この[^、。]{2,10}で|[^、。]{1,8}の数点を)(?=どう点を取る)', '', core)
    core = re.sub(r'かで迷う', 'か迷う', core)
    core = re.sub(r'(?:と思う|と思ってる|かな|かも|んだ|よね|な|よ|ね|。)+$', '', core)
    return re.sub(r'[、\s]', '', core)


def redundant_view(line, text, seen):
    if '/view/' not in line.check and '私なら' not in text:
        return False
    core = opinion_key(text)
    if len(core) < 7:
        return False
    duplicate = core in seen
    seen.add(core)
    # Never break question/answer pairs or remove a factual report.
    return duplicate and '/view/' in line.check and not re.search('/(?:answer|choice|hook)-', line.check)


def finish_script(article, chapters):
    """保存済みの原稿も同じ処理を通す。元の審査済みキャッシュは変更しない。"""
    from ravora.japanese_news_radio import persona_ok, restates, unsupported_blame
    from ravora.ray_register import register
    sources = {url: body for _, body, url, _ in article.source_sections}
    used = Counter()
    opinions = set()
    reports = []
    result = []
    for chapter in chapters:
        # ラジオ用の校正済み原稿がない短報・特集でも、根拠のない責任追及は読まない。
        def unsafe(line):
            source = sources.get(line.source, '')
            return (not persona_ok(line.text) or unsupported_blame(line.text, source)
                    or unsupported_premise(line.text, source))

        if any(exchange_line(l) and unsafe(l) for l in chapter):
            chapter = tuple(l for l in chapter if not exchange_line(l))
        if any(('/view/' in l.check or '/question/' in l.check) and unsafe(l) for l in chapter):
            if any('/report/' in l.check for l in chapter):
                raise EditionHeld(article)
            continue
        revised = []
        for index, line in enumerate(chapter):
            text = numeric_text(line.text, sources.get(line.source, ''))
            if not text:
                raise EditionHeld(article)
            if (line.check.startswith(('ja-news/view/', 'ja-news/question/'))
                    and re.search(r'俺(?:は|が|なら|を|の|だ)', QUOTED.sub('', text))):
                # 引用の一人称は残す。誰の言葉か曖昧な場合に「私」へ書き換えない。
                raise EditionHeld(article)
            if '/report/' in line.check:
                reports.append(text)
            if (redundant_view(line, text, opinions)
                    or ('/view/' in line.check and not re.search('/(?:answer|choice|hook)-', line.check)
                        and not any('/question/' in row.check for row in chapter) and restates(text, reports))):
                following = chapter[index+1:index+2]
                if not following or not re.match(r'だから|それ|そう|この|その|つまり|でも', following[0].text):
                    continue
            # 口調を選択済みの特集は、審査した「わね」「のよ」や敬体をここで崩さない。
            preserve = (getattr(article, 'speech_plan', '') and
                        register(text) in ('feminine', 'polite'))
            if not preserve and (article.planned_minutes or line.check.endswith('/trend')):
                text = conversational(text)
            if article.planned_minutes:
                amounts = set(AMOUNT.findall(numbers(QUOTED.sub('', text))))
                role = line.check.rsplit('/', 1)[-1]
                # 振り返りと感想で同じ金額・人数などを三度読み上げない。
                # 二択や理由の組、別の数値を加える説明は分断しない。
                if (amounts and all(used[a] >= 2 for a in amounts)
                        and re.fullmatch(r'(?:views|ray|detail|compare)-\d+', role)
                        and '/question/' not in line.check and len(chapter) > 1):
                    continue
                used.update(amounts)
            if text != line.text:
                if not safe_text(text):
                    raise EditionHeld(article)
                line = replace(line, text=text, desk_note='')
            revised.append(line)
        if revised:
            result.append(tuple(revised))
    if incomplete_exchange(l for ch in result for l in ch):
        result = list(without_exchange(result))
    check_reports(article, [l for ch in result for l in ch])
    return result
