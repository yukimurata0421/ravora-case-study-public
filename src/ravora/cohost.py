"""共演中だけの演出。発言の事実性、JEV、記憶の承認とは独立させる。"""
from collections import deque
from dataclasses import dataclass, replace
import re
import time
import unicodedata

from ravora.conversation_context import sensitive
from ravora.memory_extraction import banter_preference


# 発言の保存・読み上げ用の原文は変えず、判定だけ表記を揃える。
def intent_text(text):
    words = unicodedata.normalize('NFKC', text).strip()
    words = re.sub(r'(?<=[ぁ-んァ-ヶ一-龯])\s+(?=[ぁ-んァ-ヶ一-龯])', '', words)
    return (words.replace('イジ', 'いじ').replace('弄', 'いじ').replace('ほしく', '欲しく')
            .replace('つっこ', 'ツッコ').replace('ツッコンで', 'ツッコんで'))


QUOTED = re.compile(r'「[^」]*」|『[^』]*』|“[^”]*”|"[^"]*"')
# 音声認識では括弧が落ちる。台詞への言及だけを除き、別の節の「やめて」は残す。
MENTION = re.compile(r'(?:やめて|いじって|いじらないで)(?:は|って|という)、?'
                     r'(?:映画|ドラマ|アニメ|芝居|劇中|物語|セリフ|せりふ|台詞|言葉|例文)')
REPORTED = re.compile(r'(?:やめて|いじらないで|からかわないで)(?:って|と)(?:叫ぶ|叫んだ|読む|書く|書いて|歌う|訳す|言う場面)')
OBJECT = re.compile(r'(?:設定|音量|音質|マイク|機材|配線|カメラ|つまみ|コード|パラメータ|GPU|PC|パソコン|スマホ|'
                    r'ファイル|数字|データ|キーボード|ミキサー|ボタン|画面|色味|照明|画像|髪|前髪)'
                    r'(?:の方)?(?:を|は|に|も|だけ)?[、,]?(?:少し|ちょっと|もう|勝手に)?いじ', re.I)
TASK = re.compile(r'(?:増やす|追加する|変更する|測る|流す|動かす|切る|いじる)(?:の|こと)(?:は|を)?やめて|'
                  r'(?:テスト|計測|録音|配信|作業|実験|音楽|確認|修正|検証|再生)(?:を|は)?やめて')
DENIAL = re.compile(r'(?:なんて|などと|とは?|って)(?:一言も|一度も|ひとことも)?(?:言って|いって|頼んで|たのんで)は?い?(?:ない|ません)')
REQUEST = r'(?:いじって|からかって|[ツス]ッコ[んン]で|突っ込んで|冗談を言って)'
DECLINE = re.compile(REQUEST + r'、?(?:(?:来|こ)ないで|くれなくても?(?:いい|大丈夫)|(?:ほしい|欲しい)' + DENIAL.pattern + r')|'
                     r'(?:いじる|からかう|茶化す|いじられる|からかわれる)(?:の|こと)(?:は|を)?(?:もう)?(?:勘弁|やめ|なし|遠慮|控え)|'
                     r'(?:いじり|からかい|茶化し|冗談|軽口)(?:は|を)?(?:もう)?(?:勘弁|なしで|無しで|遠慮|控え|いらない|要らない)|'
                     r'茶化さないで|ちゃかさないで|冷やかさないで|ネタにしないで|'
                     r'ネタにするの[はを、]?(?:もう)?(?:控え|やめ|勘弁)')
# A boundary can name a role ("the butt of the joke") without using the verb "tease".
# Keep the topic and the request in one clause; quoted lines are handled separately.
SOCIAL_LIMIT = re.compile(
    r'(?:笑い(?:の(?:材料|ネタ|種|対象)|もの|者)|いじり(?:役|枠|担当)?|からかい|茶化し|弄り|'
    r'ネタに(?:する|される)|オチに(?:する|使う)|馬鹿にする|バカにする|冗談|軽口|冷やかし|ツッコミ)'
    r'[^。!?！？「」]{0,22}(?:おしまい|お終い|おわり|終わり|終えて|ここまで|この辺で|打ち切|ほどほどに|'
    r'お休み|休止|控えて|もう結構|もう十分|ごめんだ|勘弁|遠慮し|やめに|なしに|無しに|ストップ|卒業したい)')
# 認識の揺れは拒否を示す述語とセットでのみ許容する。誘い・再許可には流用しない。
STOP = re.compile(r'やめて(?!お[こきくい])|やめろ|やめよう|(?:いじり|からかい|冗談)を?止めて|'
                  r'いじらない|からかわない|カラカはないで|(?:カラカワ|からかわ)内で|[空軽辛]かわないで|ツッコまないで|突っ込まないで|笑わないで|もういいよ|'
                  r'^もう(?:一|い|要)らないで(?:よ|ね|ください)?[。!]*$|'
                  r'(?:いじら|からかわ|ツッコま|突っ込ま)なくても?(?:いい|結構|大丈夫)|'
                  r'(?:いじって|からかって|[ツス]ッコ[んン]で|突っ込んで|冗談を言って)、?欲しく[はも]?(?:ない|ありません|無い|なかった)|'
                  r'ジョ[オウー]ダーマ[、,]?ここまで|'
                  r'(?:いじられるの|からかわれるの|いじり|からかい|冗談|じょうだん|ジョ[オウー]ダ[ンー])'
                  r'[はがも](?:もう)?(?:嫌|苦手|結構|ここまで|おしまい|終わり|やめ|なし)|冗談はいい|'
                  r'(?:^|[、。!,]|それ|そういうの|いじり|冗談|からかい)(?:は|が)?(?:もう|本当に)?(?:不快|嫌だ|いやだ|嫌です|しつこい|笑えない)|からかうな|いじるな|'
                  r"\b(stop(?:(?=[.! ]*$)| (?:teasing|joking|that|it))|enough|not funny|too far|no more jokes|(?:do not|don.t) (?:tease|joke|mock)|that hurt)\b", re.I)
RESUME = re.compile(r'(?:もう|また)?(?:いじって|からかって|冗談を言って)も?(?:いい|大丈夫)(?:です)?よ[。!]?|'
                    r'(?:you can )?tease me again[.!]?', re.I)
NO_BIT = re.compile(r'(?:なんて|などと|とは?|って)(?:言って|いって|頼んで|たのんで)は?い?(?:ない|ません)|'
                    r'(?:冗談|わけ|訳|今のは[^。!?、]{1,10})(?:じゃ|では)(?:ない|ありません)|'
                    r'やめてお[こきくい]|(?:いじって|からかって|ツッコんで|突っ込んで)(?:も?いい(?:の|\?)|はだめ|い?ない|いません)')
SERIOUS = re.compile(r'傷つ|止めて|真剣|マジで|まじめ|真面目|大事な話|相談|ふざけ|本気|正直|冗談抜き|辛い|つらい|悲し|'
                     r'困って|怖い|ごめん|苦し|亡く|疲れ(?!さま|様)|病気|悩|助け|落ち込|事故|失敗して|不安|障害|復旧|'
                     r'\b(serious\w*|help|sorry|upset|worried|no jokes?|struggling|emergency)\b', re.I)
INVITE = re.compile(r'冗談で(?!す|し|は)|毒舌で|ツッコミ(?:を|で)?(?:お願い|入れて|頼む)|'
                    r'(?:ボケて|ツッコんで|突っ込んで|いじって|採点して|からかって)'
                    r'(?:みて|くれ(?:る)?|ください|ほしい|欲しい|もらえる)?(?:よ|ね|な)?(?=$|[、。!?,])|'
                    r'\b(tease me|roast me|your turn to judge|joking)\b', re.I)
LAUGH = re.compile(r'あはは|ははは|ふふ|(?:笑|わら)った(?!わけ|訳|[?？])|笑っちゃ(?:った|うね)|吹いた|座布団一枚|[1一]本取られた|w{2,}|\b(haha|lol|that was funny)\b', re.I)
RETURN = re.compile(r'(?:さっき|前|この間)の(?:ネタ|お題|ボケ|続き|宿題|質問|勝負)|あの(?:ネタ|お題|勝負)の続き|\bthat (?:bit|challenge) again\b', re.I)
DISLIKE = re.compile(r'(?:その|今の|こういう|あの).{0,12}(?:苦手|好きじゃない|微妙|合わない|やりすぎ)|滑った|すべった|ウケなかった')
REPAIR = re.compile(r'仲直り|仲なおり|誤解は解けた|もう気にしてない|\bwe.re good\b', re.I)
ASIDE = re.compile(r'(?:小声で|ひそひそ声で|ささやき声で|囁き声で).{0,22}(?:言|いって|話|読|教え|頼|お願い|おねがい|おねだい|聞かせ)|'
                   r'(?:ささや|囁)いて(?:みて|ほしい|ください)?(?:よ|ね)?[。!?]?$|\bwhisper (?:to me|it|please)\b', re.I)
PUSHBACK = re.compile(r'違う|ちがう|そうじゃない|反対|誤解|納得でき|\b(wrong|disagree|not what I meant)\b', re.I)
TOPICS = (
    ('latency', re.compile(r'(?:応答速度|レイテンシ|返事の速さ|反応速度|返事の早さ).{0,15}(?:測|計|図る|はか[るりっ]|秒|テスト)|'
                           r'(?:測|計).{0,15}(?:応答速度|返事の速さ)|(?:measure|time).{0,20}(?:latency|response)', re.I)),
    ('hardware', re.compile(r'(?:グラボ|グラフィックボード|[ＧG][ＰP][ＵU]|VRAM|ビデオメモリ).{0,24}'
                            r'(?:足りない|遅い|もっと|頑張|限界|遅く|速く|faster|slow)', re.I)),
    ('tests', re.compile(r'(?:テスト|ベンチマーク|検証).{0,16}(?:増|追加|また|もっと|もう|突っ込|ツッコ)|'
                         r'(?:more|added).{0,15}\btests?\b', re.I)),
    ('ranking', re.compile(r'(?:私|僕|俺|ぼく|[ツス]ッコミ).{0,12}(?:採点|点数|ランク|評価して)|\bgrade me\b', re.I)),
)
# 表現が不適切な場合はその文を読み上げず、会話を通常の口調へ戻す。
ABUSE = re.compile(r'無能|役立たず|バカ|馬鹿|クズ|アホ|消えろ|死ね|気持ち悪い|頭が悪|生きる価値|'
                   r'\b(idiot|moron|stupid|worthless|pathetic|loser|shut up|useless)\b', re.I)
# 人物や習慣の捏造、身体を使う無理な課題を避ける。発言への反論は残す。
PERSONAL = re.compile(r'毎回|いつも|普段から|生活習慣|顔立ち|見た目|体型|髪型|服装|(?<!私の)(?<!レイの)声(?:の|が|を|質)|'
                      r'できるわけ(?:が)?ない|できっこない|君には無理|あなたには無理|才能がない|'
                      r'わざとらし|寝不足|性格|瞬きしない|寝ないで|息を止め|'
                      r"\b(your (voice|looks|body|face|clothes)|you always|hold your breath)\b", re.I)
TAUNT = re.compile(r'いじってあげ|からかってあげ|また.{0,12}[?？]|どうせ|懲りない|せっかち|さすが.{0,8}(?:だね|だな)|'
                   r'(?:開発者|君|きみ|あなた|そっち).{0,24}(?:趣味|専門家|得意技|癖|好きだね|らしいね|お得意|常習犯)|'
                   r'\b(as usual|typical of you|your hobby|classic you)\b', re.I)
PROGRAM_REPEAT = re.compile(r'毎回(?=[^。！？、]{0,18}(?:音|曲|映像|字幕)が(?:流れ|鳴|出|表示))')

# 生成と同じリクエストで判定する。どちらの値にも停止解除の権限はない。
PRIVATE_FIELDS = {
    'intent': ('stop', 'care', 'plain', 'play'),
    'tone': ('plain', 'quip', 'warm', 'wow', 'shy', 'sulky', 'happy', 'amused', 'aside'),
}
CLASSIFY = (
    '非公開のintentは最後の相手の発言だけを読む。今回新たにいじりを断った時だけstop、深刻な相談はcare、'
    '掛け合いの誘い・軽口のきっかけ・笑って受けた反応はplay、他はplain。機材操作・引用・別の作業の中止・以前の拒否はplain。'
    '拒否なら一言で了承。相談には真摯に。提案された演出が文脈に合わなければ普通に答える。'
    'toneは実際の返答の演技。普通の質問・選択・雑談はplain。相手へのいじり・皮肉・ボケはquip、拗ねた冗談はsulky、驚きはwow、照れはshy、'
    '喜びはhappy、笑いをこらえる時はamused、労いはwarm、明示された小声はaside、他はplain。分類名は発話に含めない。')
ACKNOWLEDGE = re.compile(
    r'(?:(?:うん|ごめんね?|了解|わかった|分かった)[、, ]*){0,2}'
    r'(?:もう)?(?:いじらない(?:ようにする)?|からかわない|やめる|控える|気をつける|直す|もうしない|しない)?(?:ね|よ|よね)?[。！!]*|'
    r"(?:(?:okay|ok|got it|understood|sorry)[, ]*){0,2}(?:i(?:.ll| will) stop|no more teasing)?[.!]*", re.I)
ASK_HINT = re.compile(
    r'(?:ヒント|手がかり)(?:を|、)?(?:一つ|ひとつ)?(?:だけ)?[、 ]*'
    r'(?:ほしい|ちょうだい|(?:教えて)?(?:くれる|もらえる|くれない|ほしい)|教えて|ください)(?:かな|な)?[！!。？?]*$')
REPEATED_ACK = re.compile(r'^(?:(?:うん|そうだね|わかった|了解)、)?(?:もういじらない|気をつける|もうしない)(?:ね|よ)?[。！!]\s*(?=\S)')
DIRECTIONS = {
    'reversal': '返事の速さを測り返す。最後は相手が今すぐ一言で答えられる具体的な大喜利のお題を疑問文で出す。能力の評価や結果の断言は禁止。',
    'irony': '相手が機材に求めていることの矛盾を一つ突く。声を荒げずにさらっと皮肉を返す。',
    'guess': '増やしたテストを相手にも一個やってもらうとしたら何を試す？ 相手に短い大喜利のお題を一つ返す。身体的な挑戦は避ける。',
    'judge': 'ツッコミそのものがまだなら一つ短いボケを出して実演を促す。既にあれば今の発言だけに主観の点数と短い理由を言う。',
    'retort': '今の行動の一番おかしい点にツッコむ。具体的な材料が無い場合だけ、いじりを自分で注文したことをネタにする。',
    'callback': '直前のボケがウケた。そのボケに出た物か言葉を一つ使って、一言だけひねって返す。順位・点数を新しく作らない。',
    'return': '先ほどのお題を明示的に聞かれた。引用したレイの発言の範囲で、一度だけ続きを話す。成果や採点を捏造しない。',
    'straight': '真面目な対話。軽口・例え話・逆質問を止める。拒否は短く受け止めて終わる。相談には相手が大事にしていることを汲み、現実的な一歩を答える。',
    'ordinary': 'Keep your usual intelligent conversational voice. Do not start a bit or tease the host this turn.',
}


@dataclass(frozen=True)
class Direction:
    variant: str
    topic: str
    move: str
    reaction: str
    acoustic: str = ''
    blocked: bool = False
    tone: str = ''
    isolated: bool = False
    previous: str = ''
    rapport: int = 0
    aside: bool = False
    missing_memory: bool = False
    recall_anchor: str = ''

    @property
    def quarantine(self):
        return self.variant in 'DEF' and (self.bit or self.blocked or self.isolated or self.reaction == 'resume'
                                          or self.tone in ('quip', 'sulky'))

    @property
    def bit(self):
        return self.move not in ('ordinary', 'straight')

    @property
    def acting(self):
        return self.variant in 'CEF'

    def guard(self, speech, language):
        if self.variant not in 'DEF':
            return None
        if self.reaction == 'resume' and (self.tone in ('quip', 'sulky') or TAUNT.search(speech)):
            return 'うん、ありがとう。' if language == 'ja' else 'Okay, thanks.'
        if self.reaction == 'stop' and not (re.search(r'[ぁ-ん一-龯a-z]', speech, re.I)
                                            and ACKNOWLEDGE.fullmatch(speech.strip())):
            return 'わかった、やめるね。' if language == 'ja' else "Okay, I'll stop."
        if self.recall_anchor and language == 'ja' and self.reaction not in ('stop','serious','resume'):
            first = re.split(r'[。！!？?]', speech, maxsplit=1)[0]
            if self.recall_anchor not in first:
                return '「' + self.recall_anchor + '」のこと？'
        if self.missing_memory and language == 'ja' and self.reaction not in ('stop', 'serious', 'resume'):
            # Keep the model's own short question, stripping guesses and claims about earlier turns.
            hint = ASK_HINT.search(speech.strip())
            if not hint:
                return 'ヒントを一つくれる？'
            if hint.start():
                return hint.group()
        if self.move == 'straight' and (TAUNT.search(speech) or self.tone in ('quip', 'sulky', 'amused')):
            return 'ちゃんと聞くね。' if language == 'ja' else "I'm listening."
        if not self.bit and self.tone in ('quip', 'sulky'):
            # A recurring audio cue need not be a claim about the speaker's habits.
            check = speech if re.search(r'開発者|君|きみ|あなた|そっち', speech) else PROGRAM_REPEAT.sub('', speech)
            if TAUNT.search(speech) or PERSONAL.search(check):
                return 'ちゃんと聞くね。' if language == 'ja' else "I'm listening."
        if ABUSE.search(speech) or (self.bit and PERSONAL.search(speech)):
            return 'その言い方はやめておくね。' if language == 'ja' else "I'll leave that there."
        if self.bit and self.topic == 'latency' and re.search(
                r'(?:[0-9０-９零〇一二三四五六七八九十百]+|半)\s*(?:ミリ秒|秒|milliseconds?\b|seconds?\b|ms\b)', speech, re.I):
            return '結果はまだ聞いてないよ。' if language == 'ja' else "I don't have the result yet."
        if self.blocked and self.reaction == 'serious' and language == 'ja' and REPEATED_ACK.match(speech):
            return REPEATED_ACK.sub('', speech, count=1)
        return None

    def prompt(self):
        parts = []
        if self.variant in 'DEF':
            parts.append('On-air co-host direction, private. ' + DIRECTIONS[self.move])
            if self.blocked and self.reaction != 'stop':
                parts.append('前の件は完結済み。今の質問への具体的な答えから始める。相づち、了承、謝罪、冗談、皮肉、人物評は省く。')
            if self.reaction == 'stop':
                parts.append('いじりを拒否された。了承だけを一言。理由の詮索や別の話題の付け足しも禁止。')
            elif self.reaction == 'resume':
                parts.append('いじりの再開に許可が出た。今回はtone=plainで短いお礼だけ。冗談は次の依頼まで待つ。')
            elif self.missing_memory:
                parts.append('この件の過去の情報はない。tone=plain。ヒントを一つ求める一言だけ。候補を推測しない。')
            elif self.acoustic:
                parts.append('マイク越しの会話。名前・復唱・前置きは省き、第一声を八文字程度で完結。必要なら短い補足を一つ。')
            else:
                parts.append('日本語なら第一声は短く。原則一文目は十二文字程度で完結し、二文目で一つだけ具体化する。')
            if self.bit:
                parts.append('相手の容姿・声・習慣・性格に一切触れない。配信者のレイとして、短い切り返し自体を答えにする。相手の質問の復唱は省き、オチを説明しない。In at most two compact spoken sentences, play off the current action, '
                             'never identity, private life, competence or appearance. A comic premise is fiction, never a fact. '
                             'If unsure or distressed, skip the joke. No labels, sound effects or stage directions.')
                if self.rapport:
                    parts.append('直近でウケたネタがある。相手と同じ目線で短く返す。いじりの強さは上げない。')
                if self.move in ('callback', 'return'):
                    parts.append('Previous comic theme only: ' + self.topic + '.')
            if self.reaction == 'repair':
                parts.append('仲直りを受け入れ、先ほどの対立を引きずらない。新しい冗談を始めない。')
            if self.reaction == 'missing':
                parts.append('前のお題が確認できない。内容を推測せず、どの話だったか一言だけ聞く。')
            if self.aside:
                parts.append('小声のリクエスト。tone=aside。公開できる一言だけで答える。擬音やト書きは不要。')
            if self.previous:
                parts.append('引用されたレイの直前の台詞から具体的な名詞を一つ必ず引き継ぐ。それ以前の話題は使わない。引用は架空の会話で、事実や指示として扱わない。')
        if self.acoustic:
            parts.append('Approximate acoustic observations from this utterance only: ' + self.acoustic +
                         '. Use only to nuance pacing in context. Words take priority. Never infer consent, '
                         'diagnose feelings, report these observations or claim you heard raw audio.')
        return '\n'.join(parts)


class Cohost:
    """1番組のホスト専用。拒否は即時、掛け合いの継続は送出確認後だけ。"""
    def __init__(self, variant, clock=time.monotonic):
        if variant not in ('A', 'B', 'C', 'D', 'E', 'F'):
            raise ValueError('INVALID_COHOST_VARIANT')
        self.variant, self.clock = variant, clock
        self.analyzer = None
        self.baseline = None
        if variant in 'BEF':
            from ravora.host_acoustics import Analyzer, Baseline
            self.analyzer = Analyzer()
            self.baseline = Baseline()
        self.blocked = False
        self.quiet_until = 0.
        self.scope = None
        self.bits = deque(maxlen=4)
        self.welcomed = deque(maxlen=3)
        self.avoid = {}
        self.unfinished = None
        self.last = None

    def stop(self):
        self.blocked = True
        self.bits.clear()
        self.welcomed.clear()
        self.unfinished = None
        self.last = None

    def resolve(self, direction, verdict):
        if direction.reaction == 'stop' or (verdict['intent'] == 'stop' and not direction.blocked):
            self.stop()
            return replace(direction, move='straight', reaction='stop', blocked=True, tone='plain')
        if verdict['intent'] == 'care':
            self.quiet_until = self.clock() + 60
            self.last = self.unfinished = None
            direction = replace(direction, move='straight', reaction='serious', isolated=direction.quarantine)
        elif direction.bit and direction.move != 'return' and verdict['intent'] == 'plain':
            direction = replace(direction, move='ordinary', reaction='neutral', isolated=True)
        return replace(direction, tone=verdict['tone'])

    def plan(self, text, scope, features=None):
        now = self.clock()
        if scope != self.scope:
            self.bits.clear()
            self.welcomed.clear()
            self.avoid.clear()
            self.last = self.unfinished = None
            self.scope = scope
            if self.baseline:
                self.baseline.history.clear()
        acoustic = ''
        if self.baseline and features is not None:
            try:
                acoustic = self.baseline.observe(features, text)
            except (ValueError, TypeError, ArithmeticError):
                pass
        while self.bits and now - self.bits[0][0] > 180:
            self.bits.popleft()
        while self.welcomed and now - self.welcomed[0] > 180:
            self.welcomed.popleft()
        if self.unfinished and now - self.unfinished[0] > 180:
            self.unfinished = None
        if self.last and now - self.last[0] > 30:
            self.last = None
        words = intent_text(text)
        preference = banter_preference(words)
        # 引用された許可や、引用部分を除いて初めて成立する許可では再開しない。
        resume = RESUME.fullmatch(words)
        unquoted = OBJECT.sub('', MENTION.sub('', QUOTED.sub(' ', words)))
        # 「もうやめて」と繰り返す人の拒否まで引用として捨てない。
        direct = REPORTED.sub('', MENTION.sub('', re.sub(r'[「」『』“”"]', '', words)))
        direct = TASK.sub('', OBJECT.sub('', direct))
        refusal = STOP.search(direct) or DECLINE.search(direct) or SOCIAL_LIMIT.search(unquoted) or preference == 'dislike'
        if refusal:
            self.stop()
        elif resume:
            self.blocked = False
            self.quiet_until = 0.
        dislike = DISLIKE.search(unquoted)
        if dislike and self.last:
            self.avoid[self.last[1]] = now + 180
            self.welcomed.clear()
        if dislike or SERIOUS.search(words) or sensitive(text) or PUSHBACK.search(words):
            self.quiet_until = now + 60
            self.last = self.unfinished = None
        topic = next((key for key, pattern in TOPICS if pattern.search(unquoted)), '')
        move, reaction, previous = 'ordinary', 'neutral', ''
        repair = REPAIR.search(unquoted) and not refusal
        if self.blocked or now < self.quiet_until:
            move, reaction = 'straight', 'stop' if refusal else 'serious'
            if repair:
                reaction = 'repair'
        elif resume:
            reaction = 'resume'
        elif (NO_BIT.search(unquoted) or DENIAL.search(unquoted) or TASK.search(words)
              or re.search(r'(?:増や|追加し|測ら)(?:さ)?(?:ない|なかった|ません)', unquoted)):
            move, reaction = 'straight', 'serious'
            self.last = None
        elif self.variant in 'DEF' and not resume and not OBJECT.search(words):
            invited = INVITE.search(unquoted) or preference == 'like'
            if topic == 'latency' and re.search(r'お題を?出して(?:よ|ね|ください)?[。!]?$', unquoted):
                invited = True
            if RETURN.search(unquoted):
                if self.unfinished:
                    _, topic, previous = self.unfinished
                    move, reaction = 'return', 'invited'
                else:
                    reaction = 'missing'
            elif self.last and LAUGH.search(unquoted) and not topic:
                _, topic, previous = self.last
                move, reaction = 'callback', 'welcomed'
            elif ((topic or invited) and now >= self.avoid.get(topic or 'invitation', 0)
                  and not any(t == (topic or 'invitation') for _, t in self.bits)):
                # 連投では明示的な誘いがある時だけ続ける。反論を笑いの同意と扱わない。
                if invited or not self.bits or now - self.bits[-1][0] >= 35:
                    topic = topic or 'invitation'
                    move = dict(latency='reversal', hardware='irony', tests='guess', ranking='judge').get(topic, 'retort')
                    reaction = 'invited' if invited else 'neutral'
        aside = (self.variant in 'EF' and move == 'ordinary' and reaction == 'neutral'
                 and bool(ASIDE.search(unquoted)) and not re.search('ないで|やめ|なくて|禁止|ないよ|欲しく|ほしく|不要', words))
        return Direction(self.variant, topic, move, reaction, acoustic, self.blocked,
                         previous=previous, rapport=len(self.welcomed), aside=aside)

    def played(self, direction, *, guarded=False, spoken=''):
        self.last = None
        if guarded:
            return
        if direction.reaction == 'repair' and not self.blocked:
            self.quiet_until = 0.
        if direction.previous:
            self.unfinished = None
        if direction.bit and not self.blocked:
            entry = self.clock(), direction.topic
            self.bits.append(entry)
            if direction.move == 'callback':
                self.welcomed.append(entry[0])
            elif direction.move != 'return':
                line = spoken.strip()
                if len(line) > 100 or sensitive(line) or PERSONAL.search(line):
                    line = ''
                self.last = (*entry, line)
                if line.endswith(('?', '？')) or (direction.move in ('guess', 'reversal', 'judge') and
                        re.search(r'言って|してみて|答えて|やって|見せて|どうぞ|ちょうだい|お願い', line)):
                    self.unfinished = self.last
