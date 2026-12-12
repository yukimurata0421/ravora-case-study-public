"""Verbalize an explicit relationship from the manuscript when a fresh draft is unavailable.

No host, trend, subject, date or publisher selects a line. Each reading needs two
source-bound details. If the relationship cannot be parsed, leave it to the writer.
"""
import re
from difflib import SequenceMatcher


def editorial_angle(chapter):
    text = chapter['text']
    compact = re.sub(r'\s+', '', text)
    # All evidence spans below are retained verbatim, including the spacing of a quotation.
    def angle(match, point, reason):
        premise = match.group().strip('、。')
        if premise not in text:
            spaced = r'\s*'.join(re.escape(c) for c in premise)
            source = re.search(spaced,text)
            if not source:
                return None
            premise = source.group()
        return premise, point+'|'+reason

    # A personal observation can contrast the two roles, conditions or media that the
    # source actually identifies. Never infer how a product tasted or an event felt.
    m = re.search(r'([A-Za-z][\w.-]{1,25})が開発し[、,]?([A-Za-z][\w.-]{1,25})が提供',compact)
    if m:
        viewpoint = '遊ぶ側からは一つの作品' if 'ゲーム' in compact else '使う側からは一つ'
        return angle(m,f'私は、{m[1]}が開発して、{m[2]}が提供するという分担にひかれます。',
                     f'{viewpoint}に見えるのに、作る人と届ける人という二つの仕事が、短い紹介から見えてくるんだよね。')
    m = re.search(r'(漫画|小説|絵本)[^。]{1,45}?を(舞台|映像|映画|アニメ)化した([^。『「（]{2,14})',compact)
    if m:
        return angle(m,f'私がひかれるのは、{m[1]}を{m[2]}に移すという選択です。',
                     f'{m[1]}なら次に進む速さは読む人が決めるよね。{m[2]}では、同じ場面でもどこで間を取るかを表現する側が決める。その違いを思い浮かべると面白い。')
    m = re.search(r'(?:見た|聞いた)([^、。]{2,20}?)にヒントを得て([^。]{1,16})',compact)
    if m and '参加' in compact:
        return angle(m,f'{m[1]}から始まったっていうところが、私は好きです。',
                     '参加する人が楽しんでいる姿を先に見て、今度はほかの人が参加できる形を考えた。その順番に目を向けると、企画の始まり方がぐっと具体的に見えるんだ。')
    m = re.search(r'([^、。]{2,28}?)に[^。]{0,6}可動式を採用し、([^。]{2,70}?)を([^、。]{2,12}?)に変更できる',compact)
    if m:
        return angle(m,'私の目がいくのは、使い道に合わせて実際に動かせるという設計です。',
                     f'「多目的」という言葉だけでは形まで想像しなかったな。{m[3]}に変えられると聞くと、同じ場所を違う人が使うために何を動かすのかが見えてくる。' if '多目的' in compact
                     else f'{m[3]}に変えられるなら、完成した形そのものに、次の使い道を選べる余地が残っているよね。')
    m = re.search(r'(?:一度|いったん)([^、。]{2,20}?)を辞めて([^、。]{1,30}?)を受け直す',compact)
    if m:
        return angle(m,f'{m[2]}を「受け直す」という一語に私は引っかかりました。',
                     f'次に進むために、先に{m[1]}を辞める。受かったあとで移るのと、結果がわかる前に今の場所を離れるのとでは、同じ挑戦でも私にはずいぶん違って見えます。')
    m = re.search(r'([^、。に]{2,22}?)や([^、。]{2,20}?)を抑える([^、。が]{2,32})が',compact)
    if m:
        return angle(m,f'私が面白いと思ったのは、{m[3]}の「二つ」が指す中身です。' if 'ダブル' in m[3]
                     else f'{m[3]}が引き受けている二つの役目にひかれます。',
                     f'{m[1]}と{m[2]}は同じ困りごとに見えて、着目している箇所が違うよね。二つを並べて聞いて初めて、仕組みの名前の意味が私にも見えてきます。')
    m = re.search(r'([^、。「」]{2,22})を逃した([^、。]{1,22})で編成される「([^」]{2,20})」',compact)
    if m:
        return angle(m,f'私は「{m[3]}」がどんな条件で集まるのかにひかれます。',
                     f'{m[1]}を逃すところで話が終わると思いきや、今度は別の組み合わせで同じ目標に向かう。チーム名よりも、その成り立ちを知ると見え方が変わるんだ。')
    m = re.search(r'(?:優勝[者馬チーム]*|勝者)に([^、。]{2,30}?)への([^、。]{0,5}出[場走]権)が与え',compact)
    if m:
        return angle(m,f'私は、勝った後に{m[2]}がついてくるところが面白いと思います。',
                     f'ここでの勝利には、いまの順位が決まる意味と、次の{m[1]}に進む選択肢が開く意味があるんだよね。同じ一着を二通りに見られるのが好きです。' if '競走' in compact
                     else f'いまの勝敗が決まる瞬間に、次の{m[1]}へ向かう選択肢も生まれる。結果が次の始まりでもあるところにひかれます。')
    m = re.search(r'([^、。]{1,15}値)が([0-9０-９]+)になると([^、。]{2,25})により([^、。]{2,30})',compact)
    if m:
        return angle(m,f'私は{m[1]}が{m[2]}になる境目に注目しました。',
                     f'数字が一つ減るだけに見えても、そこを越えると{m[3]}が起きる。残りをいくつと数えるかより、次の一歩をどう決めるかに関わる数字なんだね。')
    m = re.search(r'([^、。のはが]{2,16})で実際に使用している([^、。を]{2,20})を([^、。]{1,18})して混ぜ込',compact)
    if m:
        return angle(m,f'私がひかれたのは、{m[1]}の名前だけでなく、実際の{m[2]}を使うところです。',
                     f'味を似せるという話なら想像しやすいけれど、{m[2]}そのものが形を変えて入るんだね。元のものとのつながりを、材料の段階までたどれるのが面白い。')
    m = re.search(r'([^、。]{2,24})という意味の([A-Za-z]+)というダブルミーニング',compact)
    if m:
        spelling = re.search(r'\s*'.join(map(re.escape,m[2])),text).group()
        return angle(m,f'私は、同じ響きに「{m[1]}」という読み方を重ねたところが好きです。',
                     f'最初に聞いた名前はそのままなのに、{spelling}というつづりを思い浮かべた瞬間に別の意味が現れる。一度覚えた名前をもう一度聞きたくなります。')
    m = re.search(r'(?:従来の)?([^、。は」]{2,20})から([^、。]{2,12})へと(?:製法|方式|分類)を変更',compact)
    if m:
        return angle(m,f'私が注目したのは、{m[1]}から{m[2]}へ、作り方を変えたところです。',
                     f'名前を覚えていると、前に知っていたものの続きだと思うよね。でも、どの種類に入るかまで変わる。私には「同じもの」と呼ぶ境目を考えるきっかけになります。')
    m = re.search(r'([^、。「」]{2,30})をフォローし、(#[^、。を]{2,30})を付けて返信',compact)
    if m:
        return angle(m,f'私は、返信に「{m[2]}」を付けるという条件が面白いと思いました。',
                     'ただ返事をするだけなら一対一のやりとりにも見えるけれど、同じ目印を付けると、別々の返事を同じ話題として読める。短い言葉に二つの役目があるんだね。')
    m = re.search(r'([^、。と]{2,30})と(?!なる)([^、。と]{2,22})を(組み合わせ|掛け合わせ)',compact)
    if m:
        first=re.split(r'という|では|からは|によると|には|または|また',m[1])[-1]
        first=re.split(r'なる|使った|使用した',first)[-1]
        second=m[2]
        if 2<=len(first)<=20 and not re.search(r'[はを]|なく|です|した',first+second):
            match=SequenceMatcher(None,first,second,autojunk=False).find_longest_match()
            common=first[match.a:match.a+match.size].strip('の')
            if (common not in (first,second) and re.fullmatch(r'[一-龯]+|[ァ-ヶー]{2,}',common)):
                return angle(m,f'私が面白いと思ったのは、{first}にも{second}にも「{common}」が入ることです。',
                             f'違うものを足して目立たせる選び方もあるのに、ここでは同じ{common}を二つの形で使うんだね。何を足したかより、同じものをどう変えたかに目がいきます。')
            return angle(m,f'私は、{first}と{second}を組み合わせる選択にひかれます。',
                         f'{first}だけでも話は通じそうなのに、そこに{second}を足すんだね。二つ目がどこで違いを出すのか、そこを意識して見る余地が生まれるから。')
    m = re.search(r'([^、。やの]{2,12}(?:クイズ|投票|投稿))や、[^、。]{1,24}を対象とした(抽選|投票|募集)',compact)
    if m:
        return angle(m,f'私は、{m[1]}と{m[2]}が一つの企画に並んでいるところにひかれます。',
                     f'{m[1]}のほうは自分で考えて答えるよね。一方、{m[2]}の結果は自分で決められない。同じ企画でも、何を待つ楽しみなのかが違って見えます。' if m[2]=='抽選'
                     else f'{m[1]}と{m[2]}では、参加する側が決めることも違う。一つの企画を参加者の側から二通りに見られるところが面白い。')
    # Recurring releases and anniversary exhibitions are different ways of relating
    # a current announcement to its past. Do not invent the content of an earlier edition.
    m = re.search(r'([0-9０-９]+)周年を記念した(?:大規模)?(展覧会|記念公演|企画展|上映会|展示会)',compact)
    if m:
        return angle(m,f'私がひかれるのは、{m[1]}周年を{m[2]}という形で振り返ることです。',
                     f'年数だけ数えると一つの区切りに見える。でも{m[2]}として見せるには、何を残して、どう並べるかを選ぶことになる。同じ時間を別の順に眺められるのが面白い。')
    m = re.search(r'([ァ-ヶー・]{3,28})の第([2-9２-９]|[1-9][0-9]+)弾(モデル|製品|商品)',compact)
    if m:
        return angle(m,f'{m[1]}で第{m[2]}弾まで続くというところに、私は目がいきます。',
                     f'単独の新作だと思って聞くのと、同じものを続けて出してきた中の一つとして聞くのとでは、見たいところが変わるよね。私ならまず、何を引き継いだのか比べたくなります。')
    return None
