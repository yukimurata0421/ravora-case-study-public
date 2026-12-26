"""レイが実際に話した文末から、次の発話用に既定の話し方を一つ選ぶ。"""
import re


# 直前の発話をモデルのプロンプトに連結しない。見本の台詞も固定しない。
STYLES = (
    ('の', '小さな発見を打ち明ける。動詞に「の」を添える。'),
    ('わね', '相手と一瞬だけ気持ちを重ねる。「わね」を一度。'),
    ('なの', '答えやお気に入りの名詞に「なの」を添え、理由は別の言い方で。'),
    ('のよ', '動作や意外なところを少し弾んだ「のよ」で伝える。'),
    ('かしら', '答えは明確に。自分の小さな迷いや想像に「かしら」を一度。'),
    ('なのね', '気づいたことを受け止める「なのね」。相手の事情は決めつけない。'),
    ('わ', '自分ならどうするか。動作のあとに短く「わ」。'),
    ('のよね', '理由をひとりごとのように「のよね」で結ぶ。'),
    ('わよ', '少しおどけたひとことを「わよ」で軽く。断言や指図はしない。'),
    ('のね', '目に浮かぶものにそっと気づく。動詞のあとに「のね」。'),
)
_END = re.compile('(' + '|'.join(sorted((s for s, _ in STYLES), key=len, reverse=True)) +
                  r')(?=[…〜～ー」』”）]*[。！？!?\n]|$)')
WINDOW = 12


def smooth(text):
    """文末指定の重なりと、文頭に取り残された助詞だけを整える。"""
    text = re.sub(r'(ね|よ|わ)、(?:わね|のね|なのね|わよ)(?=[。！]|$)', r'\1', text)
    text = re.sub(r'だからわ(?=[。！]|$)', 'だから', text)
    text = re.sub(r'(やすい|にくい|らしい|うれしい|楽しい|頼もしい|おいしい|少ない|強い|弱い)なの(?=[。！]|$)',
                  r'\1の', text)
    text = re.sub(r'(^|[。！])かしら、(?=でも|けれど|ただ)', r'\1', text)
    text = re.sub(r'(です|ます)わね(?=[。！]|$)', r'\1ね', text)
    return re.sub(r'だわよ(?=[。！]|$)', 'だわ', text)


def marks(text):
    """DBに残してよい既知の語尾だけを返す。"""
    return list(dict.fromkeys(_END.findall(text)))


def choose(recent, *, offset=0):
    return choose_marks([marks(line) for line in recent[-WINDOW:]], offset=offset)


def choose_marks(used, *, offset=0):
    """古い順の発言。使っていない文末、使う頻度が低く間が空いた文末を優先。"""
    start = (offset + len(used)) % len(STYLES)

    def penalty(index):
        ending = STYLES[index][0]
        turns = [i for i, marks in enumerate(used) if ending in marks]
        return (len(turns), turns[-1] if turns else -1, (index-start) % len(STYLES))
    return min(range(len(STYLES)), key=penalty)


def direction(index):
    if type(index) is not int or not 0 <= index < len(STYLES):
        raise ValueError('LUNA_STYLE')
    return STYLES[index][1]


def played_replies(db, session):
    # 完了・送出の両方を確認。受信文、識別子、未再生の下書きを取り出さない。
    rows = db.execute("""SELECT t.reply FROM studio_inputs i
        JOIN conversation_turns t ON t.turn_id=i.turn_id
        WHERE i.session=? AND i.source='twitch' AND i.test=0 AND i.reply_kind='individual'
          AND i.status='played' AND i.first_written IS NOT NULL
          AND t.played=1 AND t.status='completed' AND t.reply<>''
        ORDER BY i.first_written DESC LIMIT ?""", (session, WINDOW)).fetchall()
    return [text for text, in reversed(rows)]


def for_viewer(db, session):
    return choose(played_replies(db, session))
