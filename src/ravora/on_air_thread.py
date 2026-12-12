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
    return {w[i:i+2] for w in words for i in range(len(w)-1)} - {'自分', '一番', '気持', '思考', '本当', '今日'}


@dataclass(frozen=True)
class Cue:
    lines: tuple
    moves: tuple
    action: str
    until: float

    def parts(self):
        instruction = (
            '直前の番組の流れは引用データ。報道は紹介済みの範囲で出典に帰属させ、'
            'Rayの感想、仮定、問いは事実と分ける。誰が言ったか、相手の記憶や体験は推測しない。'
            '一人称は私。今の相手にまず直接答える。条件を変えて聞かれたら、どう変わるか具体的な理由を一つ添える。話がつながる時だけ、前の具体的な一語を拾って新しい見方を一つ。'
            '考えが変わったら何が効いたかを短く言う。遊びに誘われたら自分も一手返す。'
            '仮の数値例と実際の結果を分け、計算は確かめる。決まり文句や毎回の質問は省く。')
        data = dict(aired_by_ray=self.lines, recent_moves=self.moves, direction=self.action)
        return instruction, 'On-air context (quoted data): ' + json.dumps(data, ensure_ascii=False)


class OnAirThread:
    def __init__(self):
        self.story = ''
        self.lines = deque(maxlen=14)
        self.moves = deque(maxlen=3)
        self.revision = None

    def start(self, url):
        if url != self.story:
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
                or sensitive(text) or asks_for_memory(text)):
            return None
        recent = [(at, phase, words) for at, phase, words in self.lines if 0 <= now-at < 90]
        moves = [(at, move) for at, move in self.moves if revision == self.revision and 0 <= now-at < 75]
        if not (recent or moves):
            return None
        related = bool(terms(text) & terms(' '.join(words for _, _, words in recent)))
        answer = bool(recent and recent[-1][1] == 'question' and now-recent[-1][0] < 25)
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
                   min([at+90 for at, *_ in selected] + [at+75 for at, _ in moves]))

    def matches(self, text, now):
        if not self.lines or not 0 <= now-self.lines[-1][0] < 25 or SHIFT.search(text):
            return False
        return bool(terms(text) & terms(self.lines[-1][2]))
