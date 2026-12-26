"""日本語枠で、放送済みの話題を受け渡す。永続化せず、視聴者別の記憶と分ける。"""
from collections import deque
from dataclasses import dataclass
import json
import re
import unicodedata

from ravora.conversation_context import sensitive
from ravora.gemini_memory import INSTRUCTION_LIKE
from ravora.twitch_recall import asks_for_memory


SHIFT = re.compile(r'別[のな]話|話を変え|ところで|関係ない|初見|自己紹介|おはよう|こんばん[はわ]|こんにちは|おやすみ|BGM|内緒|ないしょ|秘密|ここだけの話|言わないで', re.I)
PICKUP = re.compile(r'それ|その|あれ|さっき|今の|じゃあ|だったら|だとしたら|もう一|もう1|派です|なら私|僕なら|レイなら|例えば|たとえば|どうして|どう思')
# Only these fixed descriptions of Ray's delivery can cross a speaker boundary.
# Never share chat text, quoted co-host dialogue, viewer identities or recall notes.
MOVES = (
    ('解き直す', r'解き直|もう一問|もう1問|もう一回|もう1回|やり直'),
    ('ひっかけに反応', r'ひっか|引っか|一本取ら|やられた'),
    ('クイズを考える', r'クイズ|なぞなぞ|正解|不正解|合計点|反例'),
    ('見方を変える', r'考え直|見方が変|言われてみ|そういう手|盲点'),
)


def terms(text):
    words = re.findall(r'[一-龯々]+|[ァ-ヶー]+|[a-z0-9]+', unicodedata.normalize('NFKC', text).lower())
    keys = {w[i:i+2] for w in words for i in range(len(w)-1)} - {'自分', '一番', '気持', '思考', '本当', '今日'}
    for group, pattern in SUBJECTS:
        if pattern.search(unicodedata.normalize('NFKC', text)):
            keys.add(group)
    return keys


SUBJECTS = (
    ('@security', re.compile(r'(?<![a-z0-9])(?:0|zero)[ -]?day(?![a-z0-9])|ゼロデイ|脆弱性|ハッカー|サイバー|セキュリティ', re.I)),
    ('@score', re.compile(r'得点|点数|スコア|何対何|何点差|\d+\s*対\s*\d+|第\d+ゲーム')),
    ('@table', re.compile(r'卓球|\bWTT|WTTファイナルズ', re.I)),
    ('@football', re.compile(r'サッカー|SOCCER|Jリーグ', re.I)),
)


def subject_terms(text):
    # Two katakana such as ット or ード often link entirely different subjects.
    keys = {k for k in terms(text) if k.startswith('@') or re.fullmatch('[一-龯々]{2}', k)}
    keys -= {'選手','試合','話題','記事','時間','最近','名前','理由','結果','関係','自分','意味','質問','問題'}
    keys.update(re.findall('[ァ-ヶー]{3,}|[a-z0-9]{3,}', normalized(text).lower()))
    return keys


FACT_ASK = re.compile(r'点数|得点|スコア|何対何|何点差|何人|何位|何円|いくら|フルネーム|誰だっけ|名前は|試合結果')
PAIR = re.compile(r'(?<![\d-])(\d{1,3})\s*(?:ゲーム|セット|点)?\s*(?:対|[-−])\s*(\d{1,3})(?![\d-])')
AMOUNT = re.compile(r'(?<![\d.])\d+(?:\.\d+)?(?:万|億)?(?:人|円|位|件|倍|点目)')
PERSON = re.compile(r'([一-龯々]{2,6})(?:選手|投手|監督|騎手|氏|さん)')


def normalized(value):
    return re.sub(r'(?<=\d),(?=\d{3}(?!\d))', '', unicodedata.normalize('NFKC', value))


@dataclass(frozen=True)
class Cue:
    lines: tuple
    moves: tuple
    action: str
    until: float
    previous: bool = False
    verify: bool = False

    def parts(self):
        instruction = (
            '直前の番組の流れは引用データ。報道は紹介済みの範囲で出典に帰属させ、'
            'Rayの感想、仮定、問いは事実と分ける。誰が言ったか、相手の記憶や体験は推測しない。'
            '一人称は私。今の相手にまず直接答える。条件を変えて聞かれたら、どう変わるか具体的な理由を一つ添える。話がつながる時だけ、前の具体的な一語を拾って新しい見方を一つ。'
            '考えが変わったら何が効いたかを短く言う。遊びに誘われたら自分も一手返す。'
            '仮の数値例と実際の結果を分け、計算は確かめる。決まり文句や毎回の質問は省く。')
        if self.previous:
            instruction += '話題が移った直後のコメント。直前の記事との関連を優先し、不確かなら短く確認。関連語だけで原因は断定しない。'
        if self.verify:
            instruction += ('直前の問いへの投票扱いにしない。報道から人名、対戦、単位、結果を照合し、'
                            '試合全体と個別ゲームを区別して同じ人の側から順に答える。別ラウンドを混ぜず、不明なら聞き返す。')
        data = dict(aired_by_ray=self.lines, recent_moves=self.moves, direction=self.action)
        return instruction, 'On-air context (quoted data): ' + json.dumps(data, ensure_ascii=False)

    def checked(self, speech, prior=''):
        """見解や一般論は拘束せず、記事についての事実回答に限り検査する。"""
        if not self.verify:
            return speech
        reports = normalized('\n'.join(words for role, words in self.lines if role == 'report'))
        if not reports:
            return speech
        answer = normalized(speech)
        pairs = set(PAIR.findall(reports))
        stated = set(PAIR.findall(answer))
        old = set(PAIR.findall(normalized(prior)))
        conflict = (bool(pairs and stated - pairs) or
                    any(a != b and (b,a) in stated | old for a,b in stated) or
                    bool(set(AMOUNT.findall(answer)) - set(AMOUNT.findall(reports))) or
                    any(name not in reports for name in PERSON.findall(answer)))
        score = next((p for line in reports.splitlines() if re.search('敗れ|敗退|勝利|勝った', line)
                      for p in PAIR.findall(line)), None)
        last = re.search(r'最終の?第(\d+)ゲーム[^。]{0,35}?(\d{1,2})[-対](\d{1,2})', reports)
        if score and last and sum(map(int,score)) == int(last[1]):
            conflict |= bool(re.search('フル(?:セット|ゲーム)', answer)
                             and abs(int(score[0])-int(score[1])) > 1)
            if conflict and not prior and stated:
                return (f'試合全体のゲーム数は{score[0]}対{score[1]}だよ。'
                        f'最後の第{last[1]}ゲームの点数が{last[2]}対{last[3]}だったんだ。')
        if conflict:
            return '' if prior else '取り違えたくないから、どの場面のことかもう少し教えてくれる？'
        return speech


class NewsPause:
    """日本語ニュースの再開だけを遅らせる。時刻は送出済みの番組秒。"""

    def __init__(self):
        self.until = 0
        self.last_viewer = None
        self.last_at = 0

    def after_reply(self, viewer, intent, asked_back, now):
        continuing = viewer and viewer == self.last_viewer and 0 <= now - self.last_at <= 45
        if intent == 'goodbye':
            seconds = 2
        elif asked_back:
            seconds = 15
        elif continuing:
            seconds = 12
        else:
            seconds = 6 if intent == 'question' else 4
        self.last_viewer = None if intent == 'goodbye' else viewer
        self.last_at = now
        self.until = now + seconds
        return seconds

    @staticmethod
    def classify(comment):
        from ravora.twitch_banter import saying_goodbye
        text = comment.get('comment', '')
        if saying_goodbye(text):
            return 'goodbye'
        if re.search(r'[?？]|(?:ですか|なの|教えて)[。！!]*$|^(?:why|how|what|when|where|who)\b', text, re.I):
            return 'question'
        return 'comment'


class OnAirThread:
    def __init__(self):
        self.story = ''
        self.lines = deque(maxlen=48)
        self.previous = ()
        self.question = None
        self.moves = deque(maxlen=3)
        self.revision = None
        self.news_pause = NewsPause()

    def start(self, url):
        if url != self.story:
            self.previous = tuple(self.lines)
            self.story = url
            self.lines.clear()
            self.moves.clear()

    def article(self, beat, now):
        self.start(beat.article_url)
        check = (beat.article_citation or {}).get('check', '')
        if check.startswith(('ja-news/', 'ja-trend/')):
            phase = check.split('/')[1]
        elif check.startswith('record/'):
            phase = 'report'
        else:
            return
        words = ''.join(getattr(beat, 'aired_prefix', ()) + beat.lines).strip()
        if (phase in ('report', 'view', 'question') and 0 < len(words) <= 240
                and not INSTRUCTION_LIKE.search(words) and not sensitive(words)):
            self.lines.append((now, phase, words))
            if phase == 'question':
                self.question = (now, phase, words)

    def replied(self, ray_caption, now, revision):
        if revision != self.revision:
            self.moves.clear()
            self.revision = revision
        if not ray_caption or sensitive(ray_caption):
            return
        text = unicodedata.normalize('NFKC', ray_caption)
        for move, pattern in MOVES:
            if re.search(pattern, text):
                self.moves.append((now, move))
                break

    def cue(self, text, now, revision, *, host=False):
        if (not text or len(text) > 600 or SHIFT.search(text) or INSTRUCTION_LIKE.search(text)
                or re.match(r'^\s*開発者コメント[：:]', text)
                or sensitive(text) or asks_for_memory(text)):
            return None
        query = subject_terms(text)
        factual = bool(FACT_ASK.search(text))
        recent = [row for row in self.lines if 0 <= now-row[0] < 90]
        # Keep the subject/result of a long article while it is still in progress.
        # The previous topic requires a concrete match; pronouns alone never cross.
        def context(rows):
            if not rows or not 0 <= now-rows[-1][0] < 90:
                return [], set()
            items = [row for row in rows if 0 <= now-row[0] < 480]
            return items, query & subject_terms(' '.join(r[2] for r in items))
        current, here = context(self.lines)
        # Cross-story answers to polls have their own shorter window below.
        before, there = context([r for r in self.previous if r[1] != 'question'])
        previous = bool(there and (not here or len(there) > len(here)
                        or re.search('さっきの|前の話|ひとつ前', text)))
        rows = before if previous else current
        verify = factual and (previous or here or PICKUP.search(text)
                              or re.search('フルネーム|点数|スコア', text))
        question_match = self.question in recent and subject_terms(self.question[2]) & query
        earlier = here and not question_match and not any(subject_terms(r[2]) & query for r in recent[-4:])
        if rows and (previous or verify or earlier):
            reports = [r for r in rows if r[1]=='report']
            matches = [r for r in rows if subject_terms(r[2]) & query]
            chosen = list(dict.fromkeys(reports[:1] + matches[-2:] + reports[-2:] + rows[-1:]))
            chosen.sort(key=lambda r:r[0])
            return Cue(tuple(r[1:] for r in chosen), (),
                       '記事の人名と数字を確認して答える' if factual else
                       '一つ前の記事との関連を確かめる' if previous else '今の記事の前半の話を拾う',
                       rows[-1][0]+90, previous, factual)
        moves = [(at, move) for at, move in self.moves if revision == self.revision and 0 <= now-at < 75]
        question = self.question
        if (question and 0 <= now-question[0] < 60 and question not in recent
                and not host and len(text) <= 40 and terms(text) & terms(question[2])):
            return Cue((question[1:],), (), '先ほどの二択への返答なら、その選択に一言返す', question[0]+60)
        if not (recent or moves):
            return None
        related = bool(terms(text) & terms(' '.join(words for _, _, words in recent)))
        answer = bool(question in recent and now-question[0] < 60 and len(text) <= 40 and
                      (terms(text) & terms(question[2]) or re.search('前者|後者|一つ目|二つ目|どっちも|両方|どちらも|かな$|派$', text)
                       or (recent[-1] == question and now-question[0] < 10 and re.search('[ぁ-龥]', text))))
        playing = bool(re.search('クイズ|なぞなぞ|ひっかけ|引っかけ|問題です|もう[一1１]問|[何合]計点', text))
        if not (related or PICKUP.search(text) or (playing and moves) or (answer and len(text) <= 40)
                or (playing and recent and re.search('点|対|勝|試合|クイズ', ''.join(row[2] for row in recent)))):
            return None
        if host:
            action = '相方の条件に答え、自分の考えを試し直す'
        elif playing:
            action = '遊びに乗り、根拠や具体例で返す'
        elif answer:
            action = '問いへの答えなら、その選び方を受け止めて話を進める'
        else:
            action = '直前の話とつながるなら、一歩掘り下げる'
        # Keep an opening question in reach until Ray has given her own answer.
        selected = recent[-4:]
        for row in reversed(recent[:-4]):
            if row[1] == 'question' and all(item[1] != 'question' for item in selected):
                selected = [row, *selected[-3:]]
                break
        return Cue(tuple((phase, words) for _, phase, words in selected),
                   tuple(move for _, move in moves), action,
                   min([at+(60 if phase == 'question' and answer else 90) for at, phase, _ in selected] + [at+75 for at, _ in moves]))

    def matches(self, text, now):
        if SHIFT.search(text):
            return False
        return any(rows and 0 <= now-rows[-1][0] < 25
                   and subject_terms(text) & subject_terms(' '.join(r[2] for r in list(rows)[-8:]))
                   for rows in (self.lines, self.previous))
