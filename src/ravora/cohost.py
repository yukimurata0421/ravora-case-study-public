"""共演中だけの演出。発言の事実性、JEV、記憶の承認とは独立させる。"""
from collections import deque
from dataclasses import dataclass, field, replace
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
# 引用句に対する翻訳・言及・質問（「『いじらないで』を英語に訳して」等）は本人への拒否と区別する。
QUOTED_META = re.compile(
    r'(?:「[^」]*」|『[^』]*』|“[^”]*”|"[^"]*")\s*(?:を|って|という|と|は)?\s*'
    r'(?:[^。!?！？]{0,12}(?:英語|日本語|訳|意味|セリフ|せりふ|台詞|言葉|例文|言う|いう|言ったら|読む|書く|歌う|教))'
)
# 音声認識では括弧が落ちる。台詞への言及だけを除き、別の節の「やめて」は残す。
MENTION = re.compile(r'(?:やめて|いじって|いじらないで)[、,]?(?:は|って|という|を)[、,]?'
                     r'(?:映画|ドラマ|アニメ|芝居|劇中|物語|セリフ|せりふ|台詞|言葉|例文|英語)')
REPORTED = re.compile(
    r'(?:やめて|いじらないで|からかわないで|冗談はやめて)(?:って|と|を)'
    r'(?:英語に?訳|叫ぶ|叫んだ|読む|書く|書いて|歌う|訳す|訳して|言う場面|言ったら(?:どう|困|嫌|怒)|言われたら|聞かれたら|言ってみたら)'
)
HYPOTHETICAL = re.compile(
    r'(?:もしも?|仮に)?[^。!?！？]{0,14}(?:やめて|いじらないで|からかわないで|冗談はやめて)'
    r'(?:って|と)(?:言ったら|言われたら|聞かれたら|言ってみたら)'
)
OBJECT = re.compile(r'(?:設定|音量|音質|マイク(?:の感度)?|機材|配線|カメラ|つまみ|コード|パラメータ|GPU|PC|パソコン|スマホ|'
                    r'ファイル|数字|データ|キーボード|ミキサー|ボタン|画面|色味|照明|画像|髪|前髪)'
                    r'(?:の方)?(?:を|は|に|も|だけ)?[、,]?(?:少し|ちょっと|もう|勝手に)?(?:いじ|触)', re.I)
TASK = re.compile(r'(?:増やす|追加する|変更する|測る|流す|動かす|切る|いじる)(?:の|こと)(?:は|を|、|,)?\s*(?:もう)?やめて|'
                  r'(?:テスト|計測|録音|配信|作業|実験|音楽|確認|修正|検証|再生)(?:を|は|も|、|,)?\s*(?:もう)?やめて')
TASK_NOUN = re.compile(r'テスト|計測|録音|配信|作業|実験|音楽|確認|修正|検証|再生|設定|機材|ゲーム|ニュース|Tier|GPU|PC', re.I)
CONTEXT_STOP = re.compile(
    r'(?:は|も|、|,)?\s*もう(?:ここまでにしよう|ここまでにして|この辺にしよう|この辺にして|終わりにしよう|終わりにして|おしまいにしよう|おしまいにして)'
)
DENIAL = re.compile(r'(?:なんて|などと|とは?|って)(?:一言も|一度も|ひとことも)?(?:言って|いって|頼んで|たのんで)は?い?(?:ない|ません)')
WITHDRAW = re.compile(r'(?:いじって|からかって|冗談を言って)も?(?:いい|良い|大丈夫).{0,20}(?:'
                      + DENIAL.pattern + r'|取り消|とりけ|撤回|なしにして|やっぱりだめ)')
REQUEST = r'(?:いじって|からかって|[ツス]ッコ[んン]で|突っ込んで|冗談を言って)'
DECLINE = re.compile(REQUEST + r'、?(?:(?:来|こ)ないで|くれなくても?(?:いい|大丈夫)|(?:ほしい|欲しい)' + DENIAL.pattern + r')|'
                     r'(?:いじる|からかう|茶化す|いじられる|からかわれる)(?:の|こと)(?:は|を|も)?(?:もう)?(?:勘弁|やめ|なし|遠慮|控え|よし(?:て|に))|'
                     r'(?:いじり|からかい|茶化し|冗談|軽口)(?:は|を|も)?(?:もう)?(?:勘弁|なしで|無しで|遠慮|控え|いらない|要らない|よし(?:て|に))|'
                     r'茶化さないで|ちゃかさないで|冷やかさないで|ネタにしないで|'
                     r'(?:ネタにする|笑いものに(?:する|される)|オチにする)の(?:は|を|も|、)?(?:もう)?(?:控え|やめ|勘弁|よし(?:て|に))')
# A boundary can name a role ("the butt of the joke") without using the verb "tease".
# Keep the topic and the request in one clause; quoted lines are handled separately.
SOCIAL_LIMIT = re.compile(
    r'(?:笑い(?:の(?:材料|ネタ|種|対象)|もの|者)|いじり(?:役|枠|担当|方)?|からかい(?:方)?|茶化し|弄り|'
    r'(?:いじる|からかう|茶化す|いじられる|からかわれる|ツッコむ|突っ込む)(?:の|こと|のって)|'
    r'ネタに(?:する|される)|オチに(?:する|使う)|馬鹿にする|バカにする|冗談|軽口|冷やかし|ツッコミ)'
    r'[^。!?！？「」]{0,24}(?:おしまい|お終い|おわり|終わり|終えて|ここまで|この辺で|この辺に|打ち切|ほどほどに|'
    r'お休み|休止|控えて|もう結構|もう十分|ごめんだ|勘弁|遠慮し|やめに|やめて|よして|なしに|無しに|ストップ|卒業したい)')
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
# STTの句点は引用の途中にも入る。許可の断片だけで解除せず、発話全体を照合する。
RESUME = re.compile(r'(?:(?:は[ぁあ]、?)?(?:もう)?(?:落ち着いた|大丈夫だ)(?:よ|ね)?[。!、,]\s*)?'
                    r'(?:もう|また)?(?:いじって|からかって|冗談を言って)も?(?:いい|大丈夫)(?:だ|です)?よ[。!]?|'
                    r'(?:you can )?tease me again[.!]?', re.I)
NO_BIT = re.compile(r'(?:なんて|などと|とは?|って)(?:言って|いって|頼んで|たのんで)は?い?(?:ない|ません)|'
                    r'(?:冗談|わけ|訳|今のは[^。!?、]{1,10})(?:じゃ|では)(?:ない|ありません)|'
                    r'やめてお[こきくい]|(?:いじって|からかって|ツッコんで|突っ込んで)(?:も?いい(?:の|\?)|はだめ|い?ない|いません)')
SERIOUS = re.compile(r'傷つ|止めて|真剣|マジで|まじめ|真面目|大事な話|相談|ふざけ|本気(?!で言ってる|なの|かよ|の(?:ふり|フリ|振り))|正直|冗談抜き|辛い|つらい|悲し|'
                     r'困って|怖い|ごめん|苦し|亡く|疲れ(?!さま|様)|病気|悩|助け|落ち込|事故|失敗して|不安|障害|復旧|'
                     r'\b(serious\w*|help|sorry|upset|worried|no jokes?|struggling|emergency)\b', re.I)
INVITE = re.compile(r'冗談で(?!す|し|は)|毒舌で|ツッコミ(?:を|で)?(?:お願い|入れて|頼む)|'
                    r'(?:ボケて|ツッコんで|突っ込んで|いじって|採点して|からかって)'
                    r'(?:みて|くれ(?:る)?|ください|ほしい|欲しい|もらえる)?(?:よ|ね|な)?(?=$|[、。!?,])|'
                    r'\b(tease me|roast me|your turn to judge|joking)\b', re.I)
LAUGH = re.compile(r'あはは|ははは|ふふ|(?:笑|わら)った(?!わけ|訳|[?？])|笑っちゃ(?:った|うね)|吹いた|座布団一枚|[1一]本取られた|w{2,}|\b(haha|lol|that was funny)\b', re.I)
RETURN = re.compile(r'(?:さっき|前|この間)の(?:ネタ|お題|ボケ|続き|宿題|質問|勝負)|あの(?:ネタ|お題|勝負)の続き|\bthat (?:bit|challenge) again\b', re.I)
FOLLOW_REASON = re.compile(r'^(?:で、?|じゃあ、?)?(?:どうして|なんで|なぜ)|(?:その|選んだ|決めた|にした).{0,8}理由')
DISLIKE = re.compile(r'(?:その|今の|こういう|あの).{0,12}(?:苦手|好きじゃない|微妙|合わない|やりすぎ)|滑った|すべった|ウケなかった')
REPAIR = re.compile(r'仲直り|仲なおり|誤解は解けた|もう気にしてない|\bwe.re good\b', re.I)
ASIDE = re.compile(r'(?:小声で|ひそひそ声で|ささやき声で|囁き声で).{0,22}(?:言|いって|話|読|教え|頼|お願い|おねがい|おねだい|聞かせ)|'
                   r'(?:ささや|囁)いて(?:みて|ほしい|ください)?(?:よ|ね)?[。!?]?$|\bwhisper (?:to me|it|please)\b', re.I)
# 演技の依頼と本人へのいじりを区別する。役柄や声の種類はモデルが判断する。
PERFORMANCE = re.compile(r'(?:ふり|フリ|振り|演技|お芝居|役[でねを]|演じ|なりき|冗談で(?!いじ|からか|ツッコ|突っ込|[すは])).{0,42}'
                         r'(?:て|で|てみて|てほしい|て欲しい|てください|お願い)(?:ね|よ)?[。!?]*$')
PUSHBACK = re.compile(r'違う|ちがう|そうじゃない|反対|誤解|納得でき|\b(wrong|disagree|not what I meant)\b', re.I)
COMPARISON = re.compile(
    r'(?:わざ|ワザ|態)と$|'
    r'(?:同じ|別々|お互い|それぞれ|二人|ふたり|人によって)[^。!?]{0,40}'
    r'(?:理由|好み|意見|感想|順位|考え方|答え|結果)[はがも][、,]?(?:たぶん|多分|きっと|全然|少し)?$')


def pushes_back(words):
    # 選択肢の比較まで反論にすると、後続の雑談も60秒間抑え込んでしまう。
    # 一致箇所ごとに判定し、同じ発言内の別の訂正や拒否は残す。
    for hit in PUSHBACK.finditer(words):
        if hit.group() in ('違う', 'ちがう'):
            if re.match(r'(?:(?:の|もの|物|方|ほう|やつ)を?)?(?:選|えら)', words[hit.end():]):
                continue
            if COMPARISON.search(words[:hit.start()]):
                continue
        return True
    return False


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
                      r'わざとらし|寝不足|性格|(?:瞬き|まばたき)(?:を)?(?:しない|せず|我慢|がまん|止め)|寝ないで|息を止め|'
                      r"\b(your (voice|looks|body|face|clothes)|you always|hold your breath)\b", re.I)
TAUNT = re.compile(r'いじってあげ|からかってあげ|また.{0,12}[?？]|どうせ|懲りない|せっかち|さすが.{0,8}(?:だね|だな)|'
                   r'(?:開発者|君|きみ|あなた|そっち).{0,24}(?:趣味|専門家|得意技|癖|好きだね|らしいね|お得意|常習犯)|'
                   r'\b(as usual|typical of you|your hobby|classic you)\b', re.I)
PROGRAM_REPEAT = re.compile(r'毎回(?=[^。！？、]{0,18}(?:音|曲|映像|字幕)が(?:流れ|鳴|出|表示))')

# 生成と同じリクエストで判定する。どちらの値にも停止解除の権限はない。
PRIVATE_FIELDS = {
    'intent': ('stop', 'care', 'plain', 'play', 'act'),
    'attitude': ('unknown', 'neutral', 'joy', 'playful', 'sincere', 'sarcasm', 'serious',
                 'tired', 'anxious', 'irritated', 'quiet_anger', 'angry', 'sad'),
    'feeling': ('neutral', 'joy', 'playful', 'pride', 'surprise', 'curiosity', 'embarrassment',
                'concern', 'irritation', 'anger', 'disappointment'),
    'goal': ('answer', 'ask', 'acknowledge', 'support', 'disagree', 'joke', 'challenge', 'clarify'),
    'tone': (
        'plain', 'serious', 'quip', 'warm', 'wow', 'shy', 'sulky', 'happy', 'amused', 'aside',
        'irritated', 'angry', 'quiet_anger', 'disappointed', 'weary', 'proud', 'worried',
    ),
}
CLASSIFY = (
    '非公開のintentは最後の相手の発言だけを読む。今回新たにいじりや冗談を断った時だけstop（音声認識の誤字があっても文脈から拒否と分かればstop）、'
    '深刻な相談・本気の困りごとはcare、役や演技の注文はact、掛け合いの誘い・軽口のきっかけ・笑って受けた反応はplay、他はplain。'
    '機材操作・引用・翻訳依頼・仮定質問・別の作業の中止・以前の拒否はplain。ただし同じ発話の別節で本人へのいじり拒否があればstop。'
    '拒否なら一言で了承。相談には言われていない事情を決めつけず、今できる具体策を一つ。提案された演出が文脈に合わなければ普通に答える。'
    '相手の声の音響観測は参考材料であり、声色だけで感情を断定せず、言葉・文脈・関係性から総合判断する。不確かなときは自然に普通に応答する。'
    '人格・価値観・共有済みの記憶・直前の流れと今回の発話を統合して一度で判断する。'
    'attitudeは相手の態度の仮説。不明ならunknown。feelingはレイ自身の本音ひとつ。'
    'goalはレイがこの返事で何をしたいか。自分の意見を持ち、必要なら反論する。'
    'toneはその伝え方。相手の気持ちをそのまま真似しない。これらは読み上げない。'
    '演技を頼まれたら安全な範囲でその役の声を優先する。actでは役の感情をfeelingに書かない。冗談で怒る演技なら本音は楽しくてもtoneはangryかquiet_anger。'
    'ふざけた場面を一律quipにしない。相手が苛立っていても冷静に受け止めたり、自分の意見を返してよい。'
    'toneは実際の返答の演技意図に最も合うものを選ぶ: '
    '通常=plain、真剣=serious、軽口・皮肉=quip、得意げ=proud、軽い苛立ち=irritated、'
    'はっきりした怒り・強い反論=angry、静かな怒り・笑顔を消して低く釘を刺す=quiet_anger、落胆=disappointed、'
    '呆れ=weary、拗ね=sulky、驚き=wow、照れ=shy、喜び=happy、笑いをこらえる=amused、温かさ・労い=warm、'
    '本気の心配=worried、明示された小声=aside。分類名は発話に含めない。')
ACKNOWLEDGE = re.compile(
    r'(?:(?:うん|ごめんね?|了解|わかった|分かった)[、, ]*){0,2}'
    r'(?:もう)?(?:いじらない(?:ようにする)?|からかわない|やめる|控える|気をつける|直す|もうしない|しない)?(?:ね|よ|よね)?[。！!]*|'
    r"(?:(?:okay|ok|got it|understood|sorry)[, ]*){0,2}(?:i(?:.ll| will) stop|no more teasing)?[.!]*", re.I)
ASK_HINT = re.compile(
    r'(?:ヒント|手がかり)(?:を|、)?(?:一つ|ひとつ)?(?:だけ)?[、 ]*'
    r'(?:ほしい|ちょうだい|(?:教えて)?(?:くれる|もらえる|くれない|ほしい)|教えて|ください)(?:かな|な)?[！!。？?]*$')
REPEATED_ACK = re.compile(r'^(?:(?:うん|そうだね|わかった|了解)、)?(?:もういじらない|気をつける|もうしない)(?:ね|よ)?[。！!]\s*(?=\S)')
DIRECTIONS = {
    'perform': '芝居の依頼か判断。応じるならintent=act。toneは依頼された役の声そのもの。怒る役はangryかquiet_anger、喜ぶ役はhappy、照れる役はshy。演技の説明はせず役のセリフだけ言う。',
    'reversal': '計る側と計られる側を入れ替えてみてもいい。能力の評価や未計測の数字の断言は禁止。',
    'irony': '相手が機材に求めていることの矛盾を一つ突く。声を荒げずにさらっと皮肉を返す。',
    'guess': '増えたテストを今の話の範囲で一言だけ茶化せる。相手に課題を出さない。',
    'judge': 'ツッコミそのものがまだなら一つ短いボケを出して実演を促す。既にあれば今の発言だけに主観の点数と短い理由を言う。',
    'retort': '今の行動の一番おかしい点にツッコむ。具体的な材料が無い場合だけ、いじりを自分で注文したことをネタにする。',
    'callback': '直前のボケがウケた。そのボケに出た物か言葉を一つ使って、一言だけひねって返す。順位・点数を新しく作らない。',
    'return': '先ほどのお題を明示的に聞かれた。引用したレイの発言の範囲で、一度だけ続きを話す。成果や採点を捏造しない。',
    'straight': '真面目な対話。軽口・例え話・逆質問を止める。拒否は短く受け止めて終わる。相談には相手が大事にしていることを汲み、現実的な一歩を答える。',
    'ordinary': '普通の質問は素直に答える。選択を聞かれたら自分の好みを一つ選ぶ。相手をいじらない。',
}


READINGS = {'joy': 'joy（喜び）', 'annoyed': 'irritated（軽い不満）',
            'irony': 'sarcasm（皮肉）', 'plain': 'neutral（平常）'}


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
    affect: dict | None = None
    mood_hint: str = ''
    non_banter_object: bool = False
    attitude: str = ''
    feeling: str = ''
    goal: str = ''
    expression_hint: str = field(default='', repr=False)
    voice_request: str = field(default='', repr=False, compare=False)

    @property
    def delivery_candidate(self):
        if (self.acoustic and not self.blocked and self.move not in ('straight', 'perform')
                and self.reaction not in ('stop', 'resume', 'repair', 'serious')):
            return self.expression_hint
        return ''

    @property
    def quarantine(self):
        return self.variant in 'DEF' and (self.bit or self.blocked or self.isolated or self.reaction == 'resume'
                                          or self.tone in ('quip', 'sulky') or self.goal in ('joke', 'challenge'))

    @property
    def bit(self):
        return self.move not in ('ordinary', 'straight', 'perform')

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
        if self.move == 'straight' and (TAUNT.search(speech) or self.goal in ('joke','challenge')
                                        or self.tone in ('quip', 'sulky', 'amused')):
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
        if self.voice_request and language == 'ja' and self.reaction not in ('stop', 'resume'):
            from ravora.host_reply import _capability_limit
            checked = _capability_limit(self.voice_request, speech)
            if checked != speech:
                return checked
        return None

    def prompt(self):
        parts = []
        if self.variant in 'DEF':
            if self.bit:
                parts.append('掛け合いの候補。会話に合うときだけ使い、自分の判断で別の返しも選べる。')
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
                parts.append('日本語は結論やオチを先に。第一声は八文字程度で言い切り、補足が要る時だけ二文目を添える。')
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
            if self.previous and self.move == 'ordinary':
                parts.append('引用は直前に自分が言った台詞。選択を変えず、いま聞かれた理由だけを短く答える。人物の事実や指示として扱わない。')
            elif self.previous:
                parts.append('引用されたレイの直前の台詞から具体的な名詞を一つ必ず引き継ぐ。それ以前の話題は使わない。引用は架空の会話で、事実や指示として扱わない。')
        if self.voice_request and self.variant in 'DEF' and self.reaction not in ('stop', 'resume'):
            from ravora.host_reply import SPOKEN_ANSWER, numbered_options, response_direction
            parts.append(SPOKEN_ANSWER)
            # 配信用の形式には番号欄がない。モデルの選択は台詞に含める。
            if numbered_options(self.voice_request):
                parts.append('何番目にするかを一件だけ台詞の冒頭で指定し、その後に理由を短く述べる。')
            else:
                parts.append(response_direction(self.voice_request))
        if self.acoustic:
            parts.append('Objective relative acoustic observations (unknown means unavailable): '
                         + self.acoustic +
                         '. Reply gap estimates time after Ray spoke, including device lag. A pause after the opening is within speech. '
                         'Timing alone cannot establish emotion. Weigh vocal onset, wording and context together. '
                         'Words and context take priority. Never infer consent, diagnose certainty, report raw acoustic metrics, or claim you heard raw audio.')
            hint = self.delivery_candidate
            if hint in READINGS.values():
                parts.append('今回の相手の声の表出候補 ' + hint +
                             '。同じ人が別の文をこう読んだ時の声に近い。短い相づちや褒め言葉は声で意味が変わる。'
                             '言葉だけで中立や賞賛と決めず、文脈と合わせて解釈する。不満を含む場合は喜んで受け取らず、'
                             '気になる点を軽く聞く。誤認もあるので本人の内心を決めつけず、分析には触れない。同意とは無関係。')
            elif hint:
                parts.append('声の表出候補 ' + hint +
                             '（誤認あり）。本人の感情・同意・演技指示ではない。発言と文脈を優先し、候補には言及しない。')
        if self.mood_hint:
            parts.append(self.mood_hint)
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
            try:
                from ravora.host_acoustics import Analyzer, Baseline
            except ModuleNotFoundError as exc:
                # Text-only installations can still exercise consent and dialogue.
                if exc.name != 'numpy':
                    raise
            else:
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
        self.recent_answer = None
        self.mood = None
        if variant in 'DEF':
            from ravora.ray_emotion import EmotionContinuity
            self.mood = EmotionContinuity(clock)

    def stop(self):
        self.blocked = True
        self.recent_answer = None
        self.bits.clear()
        self.welcomed.clear()
        self.unfinished = None
        self.last = None
        if self.mood:
            # 停止は即時。未再生の了承から新しい感情を持ち越さない。
            self.mood.reset()

    def resolve(self, direction, verdict):
        direction = replace(direction, attitude=verdict.get('attitude', ''),
                            isolated=direction.isolated or verdict['intent'] == 'act',
                            feeling=verdict.get('feeling', ''), goal=verdict.get('goal', ''))
        if direction.reaction == 'stop' or (
            verdict['intent'] == 'stop' and not direction.blocked and not direction.non_banter_object
        ):
            self.stop()
            return replace(direction, move='straight', reaction='stop', blocked=True, tone='serious',
                           goal='acknowledge', feeling='neutral')
        if direction.reaction == 'resume':
            return replace(direction, tone='plain', goal='acknowledge')
        if verdict['intent'] == 'care':
            # 深刻な相談・困りごとはしっかり落ち着かせる。通常の雑談で過剰に60秒ロックしない。
            self.quiet_until = self.clock() + (60 if direction.reaction == 'serious' else 25)
            self.last = self.unfinished = None
            direction = replace(direction, move='straight', reaction='serious', isolated=direction.quarantine)
        elif verdict['intent'] == 'act' and direction.move != 'straight' and not direction.blocked:
            direction = replace(direction, move='perform', isolated=True)
        elif direction.bit and direction.move != 'return' and (
                verdict['intent'] == 'plain' or direction.goal in ('support', 'acknowledge', 'clarify')):
            direction = replace(direction, move='ordinary', reaction='neutral', isolated=True)
        return replace(direction, tone=verdict['tone'])

    def plan(self, text, scope, features=None, *, voice_examples=()):
        now = self.clock()
        if scope != self.scope:
            if self.scope is not None and features and getattr(features, 'reply_gap_ms', None) is not None:
                features = replace(features, reply_gap_ms=None)
            self.recent_answer = None
            self.bits.clear()
            self.welcomed.clear()
            self.avoid.clear()
            self.last = self.unfinished = None
            self.scope = scope
            if self.baseline:
                self.baseline.history.clear()
                self.baseline.gaps.clear()
            if self.mood:
                self.mood.reset()
        acoustic = ''
        affect = None
        expression_hint = ''
        if self.baseline and features is not None:
            try:
                acoustic, affect = self.baseline.observe_structured(features, text)
                if affect['quality'] == 'good' and re.search(r'[ぁ-ヿ一-龯々]', text):
                    expression_hint = {'anger': '怒り', 'happy': '喜び', 'surprise': '驚き',
                                       'sad': '悲しみ', 'fear': '恐れ', 'disgust': '嫌悪',
                                       'plain': '平常', 'annoyed': '軽い不満', 'irony': '皮肉交じり'}.get(features.expression, '')
                    if voice_examples and not expression_hint:
                        from ravora.host_acoustics import similar_delivery
                        style = similar_delivery(features, voice_examples)
                        expression_hint = READINGS.get(style, '')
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
        # 「落ち着いたよ。またいじって大丈夫だよ。」のように別節で明示的な再許可がある場合のみ許可する。
        clauses = [c.strip() for c in re.split(r'[。!?！？]+', words) if c.strip()] or [words]
        resume = bool(RESUME.fullmatch(words))
        unquoted_parts = []
        direct_parts = []
        non_banter_hit = False
        for clause in clauses:
            if QUOTED_META.search(clause) or MENTION.search(clause) or REPORTED.search(clause) or HYPOTHETICAL.search(clause):
                non_banter_hit = True
            c_unq = HYPOTHETICAL.sub('', OBJECT.sub('', MENTION.sub('', QUOTED_META.sub(' ', QUOTED.sub(' ', clause)))))
            c_dir = QUOTED_META.sub('', clause)
            c_dir = HYPOTHETICAL.sub('', REPORTED.sub('', MENTION.sub('', re.sub(r'[「」『』“”"]', '', c_dir))))
            if OBJECT.search(c_dir) or TASK.search(c_dir):
                non_banter_hit = True
            c_dir = TASK.sub('', OBJECT.sub('', c_dir))
            unquoted_parts.append(c_unq)
            direct_parts.append(c_dir)
        unquoted = ' '.join(unquoted_parts)
        direct = ' '.join(direct_parts)
        context_stop = bool(
            (self.last or self.bits)
            and any(CONTEXT_STOP.search(c) and not TASK_NOUN.search(c) for c in direct_parts)
        )
        refusal = bool(
            any(STOP.search(c) or DECLINE.search(c) for c in direct_parts)
            or WITHDRAW.search(unquoted)
            or any(SOCIAL_LIMIT.search(c) for c in unquoted_parts)
            or context_stop
            or preference == 'dislike'
        )
        if refusal:
            self.stop()
        elif resume:
            self.blocked = False
            self.quiet_until = 0.
        dislike = DISLIKE.search(unquoted)
        if dislike and self.last:
            self.avoid[self.last[1]] = now + 180
            self.welcomed.clear()
        if dislike or SERIOUS.search(words) or sensitive(text) or pushes_back(words):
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
        elif (self.variant in 'DEF' and PERFORMANCE.search(unquoted)
              and not (DENIAL.search(unquoted) or re.search('ないで|やめ|不要|禁止', unquoted))):
            move = 'perform'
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
        non_banter_object = bool(non_banter_hit and not refusal)
        # 軽口混じりの選択も通常履歴には残さない。理由を聞かれた時だけ引用する。
        if (self.recent_answer and now - self.recent_answer[0] <= 30 and move == 'ordinary'
                and reaction == 'neutral' and FOLLOW_REASON.search(unquoted) and not sensitive(text)):
            previous = self.recent_answer[1]
        mood_hint = (self.mood.prompt_hint() if self.mood and not self.blocked
                     and reaction not in ('resume', 'repair', 'serious') else '')
        return Direction(self.variant, topic, move, reaction, acoustic, self.blocked,
                         previous=previous, isolated=move == 'perform' or bool(previous and move == 'ordinary'),
                         rapport=len(self.welcomed), aside=aside,
                         expression_hint=expression_hint,
                         affect=affect, mood_hint=mood_hint, non_banter_object=non_banter_object)

    def played(self, direction, *, guarded=False, spoken='', first_line='', acting='normal', jev_scores=None):
        self.last = None
        self.recent_answer = None
        if guarded:
            return
        if direction.move == 'perform':
            # 役としての発言は記録照合用に残す。役と本人の感情を混同した場合も次ターンに流さない。
            return
        if (direction.quarantine and not self.blocked and not direction.previous
                and direction.move == 'ordinary' and direction.goal == 'answer' and not direction.missing_memory):
            line = (first_line or spoken).strip()
            if line and len(line) <= 80 and not sensitive(line) and not PERSONAL.search(line):
                self.recent_answer = self.clock(), line
        if direction.reaction == 'repair' and not self.blocked:
            self.quiet_until = 0.
        if self.mood and direction.feeling:
            self.mood.commit(direction.feeling, stop=direction.reaction == 'stop')
        elif self.mood:
            # 演技(acting)は内部感情へ加算しない。内部感情(jev_scores)と明確な深刻・仲直り境界のみ反映する。
            self.mood.record(
                jev_scores,
                serious_override=direction.reaction in ('stop', 'serious'),
                repair=direction.reaction == 'repair',
            )
        if direction.previous and direction.bit:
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
