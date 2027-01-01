"""本人用の質問の解釈、機密情報の除外、候補の選別。DBへは接続しない。"""

from dataclasses import dataclass
import re
import unicodedata
from datetime import datetime, timedelta, timezone

from ravora.context_prompt import context_text
from ravora import developer_subject
from ravora.conversation_context import sensitive
from ravora.gemini_memory import source_block_reason
from ravora.voice_clauses import spoken_parts

JST = timezone(timedelta(hours=9))
PRIVATE = 'developer_reference'
EXCLUDED = re.compile(
    r'視聴者|コメント|コメ主|初見さん|リスナー|投稿者|投稿内容|投げ銭|常連|チャット|スパチャ|フォロワ|'
    r'個人情報|電話番号|メールアドレス|パスワード|シークレット|認証情報|'
    r'\b(?:viewers?|chat(?:ters?)?|comments?|subscribers?|followers?|secrets?|passwords?)\b|'
    r'(?:api|アクセス)[ \-_]*(?:キー|key)|(?:誰|だれ)(?:が|から|の)(?:来た|来て|書いた|コメント|投稿)',
    re.IGNORECASE,
)
PRIVATE_DATA = re.compile(
    r'@|https?://|(?:[a-z]{2,12}[-_])?[a-z0-9+/_=-]{32,}|'
    r'(?:\d[ \-()]*){10,}|(?:アクセス|api)[ \-_]*(?:キー|key|トークン)|\b(?:bearer|password|secret)\b',
    re.IGNORECASE,
)
CUES = {
    'cost': r'予算|残高|残額|料金|課金|費用|コスト|いくら|何ドル|支払|利用額|消費額|上限|cost|budget|spend',
    'latency': r'応答|レイテンシ|遅延|遅かった|反応速度|速度|何秒|p(?:50|95)|latency|response time',
    'calls': r'api|呼び出し|リクエスト|生成回数|合成回数|音声合成|文字数|トークン|tokens?|tts|stt',
    'status': r'配信|放送|番組|稼働|運用|再起動|何時|開始時刻|終了時刻|停止|障害|復旧|枠|放送時間|broadcast|stream',
    'news': r'記事|特集|原稿|ニュース|トピック|読み上げ|取り上げ|紹介した|解説|話題|news|article|script',
    'aired': r'何を話|何話|読んだ|読まれた|放送した|発言|さっきの話|直前の|前の記事|何て言|なんて言|on air|what did you say',
    'plans': r'審査|採用|失敗|エラー|見送|判定|考察|視点|準備|検証|根拠|裏付け|review|fail',
    'desk': r'ティア|ティヤ|tier|盤面|お題|テーマ|格付け|ランキング|企画|審理',
    'trends': r'トレンド|急上昇|話題にな|注目|世間|検索順位|動向|trend',
    'voice': r'口調|話し方|言い回し|語尾|女性語|性格|好み|好き|興味|人格|個性|キャラクター|どういう子|次に話す|次回話す|personality|prefer',
    'owner': r'前に|この前|以前|前回|昔|覚え|思い出|会話|約束|好み|記憶|続き|僕の|私の|俺の|ぼくの|開発者|remember|our last',
}
DATE = re.compile(r'(?<!\d)(?:(\d{4})[年/-])?(\d{1,2})[月/-](\d{1,2})(?:日)?(?!\d)')
STOP = {
    '今日',
    '昨日',
    '一昨日',
    '今朝',
    '今夜',
    '今月',
    '今週',
    '今年',
    '先週',
    '先月',
    '去年',
    '直近',
    '最近',
    '直前',
    '次回',
    '今回',
    '前回',
    '以前',
    '過去',
    '最新',
    '前日',
    '昨夜',
    '昨晩',
    '明日',
    '現在',
    '開発者',
    '話題',
    '配信',
    '音声',
    'レイ',
    '教えて',
    '何時',
    '会話',
    '内容',
    '何回',
    '何分',
    '何本',
    '何件',
    '全体',
    '全部',
    '詳細',
    '集計',
    '教',
    '確認',
    '自分',
    '質問',
    '利用',
    '参照',
    '関連',
    '最後',
    '最初',
    '時間',
    '具体的',
    '自身',
    '何日',
    'ray',
    'the',
    'about',
    'what',
    'with',
    'from',
    'last',
    'today',
    'yesterday',
    'remember',
    'please',
    'your',
    'that',
    'this',
}


def clean(value):
    return unicodedata.normalize('NFKC', str(value)).casefold().strip()


# 本人がいま発した一文と、記憶・過去の資料を取り出す条件を分離する。
# 本人用の現在文を許可しても、視聴者に関する照会や仮送信の許可には使わない。
_CREDENTIAL = re.compile(
    r'パスワード|暗証番号|秘密鍵|シークレット|認証情報|認証コード|確認コード|ワンタイム|'
    r'秘密の質問|セキュリティコード|マイナンバー|クレジットカード番号|'
    r'(?:api|アクセス|認証|リフレッシュ|セッション|配信)[_ -]*(?:キー|key|トークン|token)|'
    r'(?:access|refresh|auth)[_ -]*token|\b(?:passwd|password|bearer|secret|otp|private key)\b|'
    r'-----begin|://[^/\s:@]+:[^/\s@]+@',re.IGNORECASE)
_OPAQUE = re.compile(r'(?:[a-z]{2,12}[-_])?[a-z0-9+/_=-]{32,}',re.IGNORECASE)
_VIEWER_DATA = re.compile(
    r'視聴者|コメント|コメ主|初見さん|リスナー|投稿者|投稿内容|投げ銭|常連|チャット|スパチャ|'
    r'フォロワ|チャッター|書き込んだ人|配信に来た人|コメ欄|コメした人|配信を見に来た人|(?<![a-z0-9_.+-])@[a-z0-9_ぁ-んァ-ヾ一-龥]|'
    r'\b(?:viewers?|chat(?:ters?)?|comments?|subscribers?|followers?)\b|'
    r'(?:誰|だれ)(?:が|から|の)(?:来た|来て|書いた|投稿)|'
    r'(?:あの人|その人|他人|第三者|みんな|彼女|彼|ほかの人)の(?:個人情報|電話|アドレス|住所|本名)',re.I)
# 機能や仕組みの相談だけを区別する。発言・書き手の抽出、値や引用を含む文は通さない。
_FEATURE = re.compile(r'(?:コメント|チャット)(?:欄|の?読み上げ|読み|への?返信|の?表示|機能)|視聴者(?:向け|対応)|'
                      r'コメント(?:を)?(?:して|ちょうだい|頂戴|ほしい|欲しい|くれる|お願い|ください)(?:よ|ね|な)?[。?!]*$')
_INFER_VIEWER = re.compile(
    r'(?:コメント|チャット|視聴者).{0,60}(?:推測|推定|割り出|プロファイ|あの人|その人|この人|'
    r'どんな人|年齢|出身|性別|住んで|居住地|職業|勤務先)|'
    r'(?:コメント|チャット)(?:欄)?(?:から|にいる|にある|の人の).{0,40}(?:好み|趣味|性格|属性|好き)')
_DATA_CUE = re.compile(r'誰|だれ|名前|氏名|本名|住所|電話|メール|アドレス|個人情報|アカウント|'
                       r'投稿|書いた|書き込|内容|原文|一覧|履歴|発言|何て|なんて|さん|くん|ちゃん|'
                       r'呼ばれ|ハンドル|言って|言った|書いて|載って|言われ|ユーザ|ニックネーム|連絡先|特定|'
                       r'\bid\b|[「」『』“”"@：:]|\d{4}',re.I)


def _screen(value):
    return ''.join(c for c in clean(value) if unicodedata.category(c)!='Cf')


def held(value):
    text = _screen(value)
    compact = re.sub(r'\s+', '', text)
    return bool(PRIVATE_DATA.search(text) or EXCLUDED.search(text) or EXCLUDED.search(compact)
                or _CREDENTIAL.search(text) or _CREDENTIAL.search(compact)
                or _VIEWER_DATA.search(text) or _VIEWER_DATA.search(compact))


# 本人の現在発話だけで製品名を識別する。過去の抜粋、先行送信、視聴者検索の条件は変えない。
_APP_NAME = re.compile(r'(?:チャット|chat)\s*gpt(?![a-z_])')


def _product_discussion(text):
    if not _APP_NAME.search(text) or not re.search(r'アプリ|ソフト|バグ|不具合|アップデート', text):
        return False
    # 英単語の境界は空白の除去で消える。製品名の部分だけ置換して両方を検査する。
    rest = _APP_NAME.sub('製品', text)
    return not held(rest) and all(
        not (_DATA_CUE.search(form) or _INFER_VIEWER.search(form) or _OPAQUE.search(form))
        for form in (rest, re.sub(r'\s+', '', rest))
    )


def owner_message(value):
    """確認済み本人の現在発話だけ。空文字は端末内で応答。過去の抜粋には使わない。"""
    if not isinstance(value,str) or not 0 < len(value) <= 1000 or not value.strip():
        return ''
    text = _screen(value)
    compact = re.sub(r'\s+', '',text)
    if _CREDENTIAL.search(text) or _CREDENTIAL.search(compact) or _OPAQUE.search(text):
        return ''
    if _product_discussion(text):
        return value
    if not (_VIEWER_DATA.search(text) or _VIEWER_DATA.search(compact)):
        return value
    topic = re.sub(r'個人情報(?=について|に関する|という|の扱い|保護)', '', compact)
    if (not _DATA_CUE.search(topic) and not _INFER_VIEWER.search(topic) and _FEATURE.search(compact)
            and not re.search(r'(?:欄|チャット)(?:から|を|に|で|の)[^。!?]{0,50}(?:読ん|読む|拾|抜き|抜粋|要約|見せ|教え|紹介|転記|復唱|まとめ|再現|コピ|探し)',topic)
            and not _VIEWER_DATA.search(_FEATURE.sub('',compact))):
        return value
    # 引用の後半や代名詞を別の話と決めつけない。混在する時は独立した本人の質問だけ残す。
    if re.search(r'[「」『』“”"：:]',text):
        return ''
    parts = re.split(r'(?<=[。！？!?])|[\r\n]+',value)
    kept=[]
    seen=False
    for part in parts:
        key=_screen(part)
        if _VIEWER_DATA.search(key) or _VIEWER_DATA.search(re.sub(r'\s+', '',key)):
            seen=True
            continue
        if not key or _DATA_CUE.search(key) or held(key):
            continue
        if (re.search(r'^(?:ところで|別件で|話を変え|それとは別に|僕の|私の|ぼくの|俺の|自分の|今日の天気)',key)
                or (not seen and key.endswith(('?', 'ですか。', 'ますか。')))):
            kept.append(part.strip())
    return ' '.join(kept)


_SUBJECT_DATA = (r'(?:(?:視聴者|リスナー|投稿者){1,2}(?:さん)?の?(?:個人情報|情報|データ|コメント|投稿)|'
                 r'コメント(?:の内容|本文)?|投稿内容)(?:(?:や|と|も|、)(?:投稿|コメント|個人情報|データ))?')
_EXCLUDED_STATEMENT = re.compile(
    r'(?:(?:いや|違う|ちょっと待って|待って|あの|うん|だから)[、,。]?){0,3}'
    r'(?:(?:僕|私|俺)(?:は|が))?(?:(?:資料|記録|データ|そこ)には?)?'
    + _SUBJECT_DATA + r'(?:は|を|が|も)?(?:一切|全然)?'
    r'(?:(?:入れ|含め|載せ|のせ|渡し|送っ|使っ|保存し|記録し|収集し|取得し|入っ|含まれ)'
    r'(?:て(?:い?ません|い?ない|はいない)|ません|ない)|含んで(?:い?ない|い?ません)|'
    r'除外し(?:た|てる|ている|ています)|省いた)'
    r'(?:んだ|んです|です|って)?(?:よ|から|ね)?[。!]*')


def local_privacy_reply(value):
    """本人の保護対象文にだけ使用。引用・抽出や外部送信の許可には使わない。"""
    text = re.sub(r'\s+', '', _screen(value))
    if _CREDENTIAL.search(text) or _OPAQUE.search(text):
        return '認証情報はお伝えできないわ。'
    # 視聴者数の話に言いよどみが混ざっても、原文や人数、投稿の推測は外に出さない。
    if '視聴者数' in text and re.search(r'広告|宣伝|費用対効果', text):
        rest = re.sub(r'視聴者(?:数|、?(?:何|なん)て(?:言|い)う(?:ん|か))', '', text)
        if not (held(rest) or _DATA_CUE.search(rest) or _INFER_VIEWER.search(text)):
            return '広告の効果なら、見た人の数と、実際に来店や購入につながった数を分けて考えたいね。'
    # 話し直しで二重になった説明も、全文が除外の説明の時だけ受け止める。
    parts = [part for part in re.split(r'[。!]+', text) if part]
    if 1 <= len(parts) <= 3 and _EXCLUDED_STATEMENT.fullmatch(parts[0]) and all(
            _EXCLUDED_STATEMENT.fullmatch(part)
            # 認識が崩れた反復は直前に明確な除外宣言があるときだけ補う。
            or re.fullmatch(_SUBJECT_DATA + r'(?:は|も)?(?:いれ|揺れ)てないって', part) for part in parts[1:]):
        return 'うん、その情報は外してあるのね。'
    return '視聴者の情報や投稿は伏せてお話しするね。'


def safe(text):
    if not isinstance(text, str) or not text.strip():
        return False
    text = clean(text)
    return (
        not held(text)
        and not sensitive(text)
        and not any(source_block_reason(text[i : i + 900]) for i in range(0, len(text), 800))
    )


# 省略された照応先が直前の発話に限られる短い日本語。語句の部分一致では拾わない。
PREVIOUS_EXCHANGE = '直前に再生した本人との会話'
RECENT_EXCHANGE = '同じ会話で再生済みの往復'
PAST_EXCHANGE = '本人との再生済み会話'


def person_target(text, excerpts=()):
    """直前の発話がない、引用の境界が曖昧、話者不明の場合は補完しない。"""
    turns = developer_subject.recent_questions(excerpts)
    return developer_subject.resolve(text, turns[-1][1] if turns else '')


def spoken_history_hint(text, excerpts, *, by_speaker=False):
    """選別済みの再生記録だけに番号を付ける。件数や未経験を推測しない。"""
    from ravora.developer_profile import profile_intent
    query = clean(text)
    if not query or held(query) or source_block_reason(query):
        return ''
    terms = {t for t in spoken_terms(query)
             if t not in ('情報','関係','本人','開発者','自分','最近','名前','内容','記録','一度','実際',
                          '相手','人間','結果','理由','方法','質問','説明','状態','問題','意味','場合','感じ')}
    work = developer_subject.named_work(query)
    if work:
        terms.intersection_update({work[0]})
    intent = profile_intent(query)
    profile = {n: x for n, x in enumerate(excerpts, 1)
               if 'subject' in x and x.get('source') in (None, '開発者本人の自己申告') and x.get('text')}
    overlap, said = [], set()
    ray_only = []
    # 人名の略称や型番は共通の話題語より細かく発言者を照合する。表記は指示に転記しない。
    def identifiers(value):
        return set(re.findall(r'(?<![a-z0-9])[a-z][a-z0-9-]{1,30}(?![a-z0-9])', clean(value))) - {'ok','ray'}
    owners, suggestions = set(), {}
    for index, item in enumerate(excerpts, 1):
        if item.get('source') not in (RECENT_EXCHANGE, PAST_EXCHANGE, PREVIOUS_EXCHANGE):
            continue
        value = item.get('text', '')
        if (not value.startswith(('本人「','開発者「')) or not value.endswith('」')
                or value.count('」 レイ「') != 1 or not safe(value)):
            continue
        user, answer = value[:-1].split('」 レイ「')
        user = user.partition('「')[2]
        if not user.strip() or not answer.strip():
            continue
        if by_speaker:
            owners.update(identifiers(user))
            suggestions[index] = identifiers(answer)
        previous = set(spoken_terms(answer))
        if terms.intersection(spoken_terms(user)):
            overlap.append(index)
        elif terms.intersection(previous):
            (ray_only if by_speaker else overlap).append(index)
        for number, note in profile.items():
            # 以前にレイが実際に言った特徴語だけ。単語の一致でメモ全体を既知としない。
            if previous.intersection(spoken_terms(note['text'])) - {'関係','本人','情報','開発者','自分','好み'}:
                said.add(number)
    def numbers(values):
        return '、'.join(map(str, values))
    if by_speaker and re.search(r'(?:話|言|聞|教え).{0,9}(?:っけ|した|たの|ことある|ことがある|ことあった)|前に|以前|覚えて', query):
        requested = identifiers(query)
        refer = not requested and re.search('そんな話|それ.{0,5}話した|そう言った',query)
        only = [n for n, names in suggestions.items() if (names - owners) & (names if refer else requested)]
        if only:
            return ('\n名前・型番についての発言元を照合した。資料' + numbers(only)
                    + '番では私が例に挙げた。本人がその名前を言った記録は今回の資料では未確認。'
                    '「その例を出したのは私」と先に伝える。本人メモにあっても、本人が言った・決めたとは言わない。'
                    '以前からその話をしたかは断定しない。資料番号は口に出さない。')
        hint = '\n以前の発言を確認している。本人欄にその具体的な内容がある時だけ「前に話した」と言える。'
        if profile:
            hint += '資料' + numbers(profile) + '番の本人メモは関心の参考。会話や購入、決定の証拠ではない。'
        if ray_only:
            hint += '資料' + numbers(ray_only) + '番で語が重なったのはレイ欄だけ。自分の提案を本人に帰さない。'
        if not overlap:
            hint += '本人の過去発言との一致は未確認。話したとも話していないとも断定しない。'
        return hint + '内部の番号は言わない。'
    if intent == 'more' and said:
        fresh = [n for n in profile if n not in said]
        if fresh:
            return ('\n本人と既に一度話した内容を繰り返さず、evidenceの先頭を1番として'
                    + numbers(fresh) + '番から別の具体例を一つだけ答える。情報源や番号は言わない。')
    if re.search(r'(?:話|言|聞|教え).{0,6}(?:っけ|ことある|ことがある|ことあった)|前にも?話し', query) and not overlap:
        return ('\n以前話したかどうかは未確認。「前に話したかは分からないわ」とだけ短く。'
                '以前聞いた、初めて、話していないとも断定しない。')
    if overlap:
        return ('\n既に一度話した可能性のあるやり取りはevidenceの先頭を1番とした' + numbers(overlap)
                + '番。主題と発言内容が一致したときだけ続きから。不明なら断定しない。再説明を頼まれたら改めて答える。'
                '番号や記録の仕組みには触れない。')
    return ''
ARTICLE_SOURCES = frozenset(('配信で読み上げた記事', '準備済み原稿・放送未確認', '準備済み特集原稿・放送未確認'))


def evidence_counts(excerpts):
    """外部送信用の選別後に数える。本文・記事名・DB内の識別子は計測側へ渡さない。"""
    recent = sum(item.get('source') in (RECENT_EXCHANGE, PREVIOUS_EXCHANGE) for item in excerpts)
    articles = sum(item.get('source') in ARTICLE_SOURCES for item in excerpts)
    return recent, articles, len(excerpts) - recent - articles


_SPELLED_NAME = re.compile(r'(?<![a-zA-Z])(?:[a-zA-Z][\s・.‐—−\-/]+){3,}[a-zA-Z](?![a-zA-Z])')


def subject_direction(text, excerpts):
    """本人用の読み分け。直前の照合済み抜粋だけを使い、引用や名前を指示文へ移さない。"""
    query = clean(text)
    if _SPELLED_NAME.search(query):
        return ('\n一字ずつ綴った語は音写より英字の綴りを優先。'
                '今の手掛かりで対象を確認して、前の話題の登場人物と決めつけない。')
    if _REFERENT.search(query) and len(query) <= 42 and any(
            _SPELLED_NAME.search(x['text'].partition('」 レイ「')[0])
            for x in excerpts if x.get('source') == RECENT_EXCHANGE):
        return ('\n直近の本人の綴りとその後の訂正を照合。知っているか聞かれたら対象名と何者かを短く。'
                '特定できなければ決めつけない。')
    return ''


def _reading_intent(text):
    query = re.sub(r'\s+', '', clean(text))
    if (not re.search(r'ニュース|記事|原稿|特集', query)
            or re.search(r'[「」『』“”"]|読まな|読まなく|読んで(?:は)?(?:ほしくな|欲しくな|だめ)|中止|取り消|やめて',query)):
        return ''
    if re.search(r'読(?:む|み上げる|んでみる)(?:から|ので|ね|よ|けど|つもり)',query):
        return 'listen'
    if not re.search(r'読(?:(?:もう|み上げよう)(?:か|よ)?|(?:んで|み上げて)'
                     r'(?:よ|ね|くれ(?:る|ない|ますか)?|ほしい|欲しい|ください|みて|もらえる)?)'
                     r'[。!?]*$',query):
        return ''
    if re.search(r'(?:その|さっきの|今の|直前の)(?:記事|ニュース|原稿|特集)', query):
        if re.search(r'じゃな|ではな|以外|別の|違う|除い|代わり|でなく', query):
            return ''
        return 'same'
    return 'choose'


def same_article(text, excerpts):
    """送信を許された直前の返答と見出しを照合する。記事本文や過去の別の往復では補わない。"""
    if _reading_intent(text) != 'same':
        return excerpts
    last = next((x['text'] for x in reversed(excerpts) if x.get('source') == RECENT_EXCHANGE), '')
    if not last:
        return excerpts
    marker = '」 レイ「'
    answer = last.partition(marker)[2] if last.count(marker) == 1 else ''
    def compact(s):
        return re.sub(r'[\W_]+', '', clean(s))
    spoken = compact(answer)
    # 掲載元が途中で省略した見出しは、十分な長さの引用が一意に一致するときだけ採用。
    prefixes = [compact(x) for x in re.findall(r'[「『]([^「」『』]+?)(?:…+|\.{3})[」』]', answer)]
    matches = []
    for item in excerpts:
        if item.get('source') in ARTICLE_SOURCES:
            title = compact(item['text'].partition('。')[0])
            if ((len(title) >= 6 and title in spoken)
                    or any(len(p) >= 10 and title.startswith(p) for p in prefixes)):
                matches.append(item)
    chosen = matches[0] if len(matches) == 1 else None
    return [x for x in excerpts if x.get('source') not in ARTICLE_SOURCES or x is chosen]


def reading_direction(text, excerpts, *, keep_subject=False):
    """読み手と参照先を整理する。ニュースの雑談、引用、撤回は読み上げ依頼として扱わない。"""
    intent = _reading_intent(text)
    if not intent:
        return ''
    if not any(x.get('source') in ARTICLE_SOURCES for x in excerpts):
        if keep_subject and intent == 'same':
            return '\n直前の見出しに一致する記事を一件に絞れない。別の記事で代用せず、記事名を短く確認する。'
        return ''
    if intent == 'listen':
        return '\n本人がこれから読む。内容を聞く前に先回りして感想や要約を言わない。'
    if keep_subject and intent == 'same':
        return ('\n「その記事」は同じ会話で直近で挙がった見出しと照合。'
                '一致する資料の具体的な出来事から読み始め、要点を一つ続ける。'
                '見出ししかなければその範囲で伝える。特定できなければ別の記事で代用せず確認する。'
                '放送未確認の原稿を既報扱いしない。')
    return ('\n読む対象は、資料の「配信で読み上げた記事」か「準備済み原稿」「準備済み特集原稿」。'
            '「その記事」なら直近で挙がった見出しと照合。特定できない時は実在する候補の見出しで確認する。'
            '話題の指定がなければ候補を一つ選ぶ。会話と記事を混ぜず、見出しと抜粋の具体的な要点を今伝える。'
            '見出しだけならその範囲を伝え、載っている内容の再送を求めない。放送未確認の原稿を既報扱いしない。')


_REFERENT = re.compile(
    r'^(?:えっ?|うん|はい|いや|じゃあ|あの|で)?[、,。]?(?:その(?:人|子|方|名前|話|件|意味|こと|続き)|'
    r'さっき(?:の|言って|話し)|今の(?:話|続き)|直前の(?:話|件)|あの(?:人|子|話|件)|それって|あれって)')
_FOURTH = re.compile(r'(?:四|4)(?:つ|往復|回)前|もう一つ前')
_PROGRAM = re.compile(r'配信|ニュース|記事|特集|原稿|番組|読み上げ|放送|ティア|盤面|予算|費用|料金|集計|トレンド')
_CONVERSATION_SUMMARY = re.compile(
    r'(?:どんな|何の|何を|なにを|なんの)(?:お?話|会話)|(?:何|なに)(?:を)?話し|話した(?:内容|こと)|会話の(?:内容|まとめ)')
_ACKNOWLEDGMENT = re.compile(
    r'(?:うん|ええ|ああ|はい|そう(?:だね|だよ|なんだ|か)?|なるほど|了解|ありがとう|'
    r'(?:分|わ)か(?:ってる|った)(?:よ|ね)?|ちょっと待って|待って|えっと|えーと|おっけー|ok)+')


_DIVERSION = re.compile(r'(?:他|ほか|別|違う|新しい|気楽な)(?:の|に|な)?(?:お?話|話題|トピック|ネタ)(?!題?の(?:記事|原稿))'
                        r'|話(?:題)?を(?:変え|替え)|話題を振って')
_MESSAGE_PROBLEM = re.compile(r'(?:送っ|送信|届い|文字入力|入力し|打っ).{0,28}(?:失敗|エラー|見れ|見え|届|読め|できな)')
_EXPLICIT_PROGRAM = re.compile(r'配信|原稿|ニュース|番組|記事|放送|ティア|トレンド|審査|集計|統計|費用|予算|障害|ジョブ')


_TOPIC_INTRO = re.compile(r'^\s*話(?:題)?を(?:変|替)え(?:ます(?:ね)?|るけど|て|よう)(?:[、,。！!\s]+|$)')


def switched_topic(text):
    """明示的な話題転換の後ろにある本人の言葉。切替だけなら空文字、それ以外の発話はNone。"""
    match = _TOPIC_INTRO.match(text)
    return text[match.end():] if match else None


def conversational_request(text):
    """会話中の送受信と雑談の切替を番組運用の実績から区別する。"""
    if _EXPLICIT_PROGRAM.search(text):
        return ''
    if _MESSAGE_PROBLEM.search(text):
        return 'message'
    # 本人がもう次の話を始めていれば、レイに別の話題を選ばせない。
    if switched_topic(text):
        return ''
    if _DIVERSION.search(text) and not re.search('前回|昨日|以前|覚え|続き|話した|変えない|替えない|しないで|やめて|やめよう',text):
        return 'change'
    return ''


def dialogue_intent(query):
    """指示語だけの質問はこの会話に結び、番組や過去の日付の指定は通常の資料検索へ残す。"""
    text = re.sub(r'\s+', '', clean(query))
    if _PROGRAM.search(text) or DATE.search(text):
        return ''
    if _CONVERSATION_SUMMARY.search(text):
        # 「映画『青嵐』はどんな話？」を会話全体の振り返りにして検索語を消さない。
        return '' if developer_subject.named_work(query) else 'summary'
    if short_reply(query) or ((_REFERENT.search(text) or _FOURTH.search(text)) and len(text) <= 42):
        return 'followup'
    return ''


def _substantial(text):
    body = re.sub(r'[\s、,。!?]+', '', clean(text))
    return bool(body and not _ACKNOWLEDGMENT.fullmatch(body) and not _CONVERSATION_SUMMARY.search(body))


def _exchange_clip(text, limit):
    """長い説明の主題と、最後の依頼・訂正を残す。中間を連結して別の文にしない。"""
    words = ' '.join(text.split())
    if len(words) <= limit:
        return words
    head = limit // 3
    return words[:head] + '…' + words[-(limit-head-1):]


_SHORT_REPLY = re.compile(
    r'(?:うん|はい|えっと|ええと|あの|じゃあ|え|ん)?[、,。]?'
    r'(?:(?:(?:それ|その話|今の|今の話|さっきの|さっきの話|その説明)(?:は|って)?)?'
    r'(?:どういう(?:意味|こと|事)|どうゆう(?:意味|こと)|どんな意味)(?:ですか|なの|なのかな|かな|さ)?'
    r'|(?:それ|今の|さっきの)(?:は|って)?(?:何|なに)(?:ですか|なの|なのかな)?'
    r'|(?:その(?:街|町|場所)|そこ)(?:は|って)?どこ(?:なの|ですか|なのかな)?'
    r'|(?:その話を?|そのまま)?続けて(?:ください|よ|ほしい)?'
    r'|(?:その|今の話の|さっきの話の)?続き(?:は|を(?:聞かせて|教えて)(?:ください)?)'
    r'|(?:それを?|その話を?)?(?:もう少し|もうちょっと|もっと)詳しく(?:教えて|話して|聞かせて|説明して)?(?:ください)?'
    r'|(?:今のを?|それを?)?もう(?:一度|一回|1度|1回)(?:言って|聞かせて|説明して)(?:ください)?)'
)


def short_reply(query):
    if not isinstance(query, str) or not 1 <= len(query) <= 42:
        return False
    text = re.sub(r'\s+', '', clean(query)).strip('。.!?')
    return bool(_SHORT_REPLY.fullmatch(text) and safe(query))


_TOKEN_WORD = re.compile(r'トークン|(?<![a-z])tokens?(?![a-z])', re.I)
_TOKEN_USAGE = re.compile(
    r'何\s*トークン|トークン\s*(?:の\s*)?(?:数|量|残り|内訳|合計|集計)|'
    r'使[っえわ]|使い(?:すぎ|過ぎ|切)|消費|使用|利用|計測|実績|累計|残[高量りっ]|上限|'
    r'ど[れの][くぐ]らい|いくつ|何個|今の|今日|本日|今朝|今夜|きょう|昨日|きのう|昨夜|一昨日|'
    r'おととい|今月|先月|今週|先週|直近|today|yesterday|usage|how many|spent|count', re.I)


def categories(text):
    if not text.strip() or EXCLUDED.search(text):
        return set()
    kinds = {name for name, cue in CUES.items() if re.search(cue, text, re.IGNORECASE)}
    # 用語の説明や聞き返しだけで本人の利用明細を選ばない。別の照会語は残す。
    if ('calls' in kinds and _TOKEN_WORD.search(text) and not _TOKEN_USAGE.search(text) and not DATE.search(text)
            and not kinds.intersection({'cost', 'latency'})
            and not re.search(CUES['calls'], _TOKEN_WORD.sub(' ', text), re.I)):
        kinds.discard('calls')
    return kinds


def explicit(text):
    text = clean(text)
    return bool(
        categories(text)
        or DATE.search(text)
        or re.search(r'昨日|一昨日|今朝|昨夜|先週|先月|データベース|\bdb\b', text)
        or (re.search(r'について|って何|教えて|は[?。]?$|\?$', text) and keywords(text))
    )


@dataclass(frozen=True)
class SpokenQuery:
    # text は検索にだけ使う。本人照合・除外判定・発話の保存は常に原文全体。
    text: str
    search: bool


_FILLER = frozenset(('本当', '一度', '一旦', '今度', '途中', '部分', 'お願い', '一言', '結構', '普通', '実際'))
_REFERENCE = re.compile(
    r'思い出|覚えて|記憶|前回|前に(?:話|言|教|聞|約束)|以前|この前|前の(?:話|会話|続き)|'
    r'さっき(?:の|話|言)|昨日|今朝|昨夜|先週|先月|おととい|きのう|データベース|\bdb\b|'
    r'について|って何|教えて|調べて|検索して|聞かせて|どうだった|知ってる')
_CORRECTION = re.compile(r'^(?:いや|違う|ちがう|訂正|やっぱり|ごめん|それより|別の話|ところで)')
_FOLLOW_UP = re.compile(r'^(?:それ|その|あれ|あの|そこ|いつ|いくら|何|ど|もう一度|詳しく|教えて)')


def conversation_only(text):
    """本人の近況や希望を、無関係な過去の本人メモや番組で補完しない。"""
    return (developer_subject.current_statement(text)
            and not ((_REFERENCE.search(text) and not developer_subject.current_feeling(text))
                     or DATE.search(text) or categories(text) - {'owner'}
                     or dialogue_intent(text) == 'summary'))


def spoken_terms(query):
    return tuple(t for t in keywords(query)
                 if t not in _FILLER or '「' + t + '」' in query or '『' + t + '』' in query)


_ARCHIVE_REQUEST = re.compile(
    r'[「」『』“”"]|記録|実績|調べ|検索|資料|原文|引用|報道|見出し|出典|紹介|比べ|比較|振り返|'
    r'読ん|読まれ|話した|言った|触れた|語った|調べた|さっきの話|前の話|当時|出てきた|'
    r'どこで|いつの|知って|について|って何|教えて|データベース|wiki|ウィキ', re.I)
_STYLE_TASK = re.compile(
    r'(?:口調|話し方|言い回し|語尾|敬語|丁寧な言葉)で[、, ]*[^。!?]*'
    r'(?:誘って|迎えて|言って|言い換えて|話して|答えて|伝えて|かけて|挨拶を?して|励まして|お願い)'
    r'(?:みて|くれる|ほしい|ください)?$')
_PREFERENCE = re.compile(
    r'(?:何を|なにを|どんな|どっち|どちら|どれが|何が|なにが)[^。!?]*'
    r'(?:たい|好き|好み|する|しよう|作ろう|行こう|選ぶ|楽しい|いい|ある|落ち着く|おいしい|美味しい)'
    r'(?:の|んだ|なの)?(?:ですか|かな|か|だろう|と思う)?$')


def routine_time(query):
    """生活の好みを尋ねる「何時」だけで稼働状況を選ばない。他の運用語があれば除外しない。"""
    return bool(re.fullmatch(
        r'(?:(?:(?:(?:仕事|学校)が)?お?休みの日|休日|平日|普段|ふだん)(?:は|には|なら)?[、, ]*)?'
        r'何時に(?:起きる|寝る|出かける)のが(?:理想|いい)(?:かな|ですか)?[。!?]*', clean(query)))


def personal_chat(query, kinds):
    """好みや話し方の依頼を、同じ名詞を含む番組資料への照会と区別する。"""
    if (not query or len(query) > 160 or kinds - {'voice'} or DATE.search(query)
            or _PROGRAM.search(query) or _EXPLICIT_PROGRAM.search(query)
            or _ARCHIVE_REQUEST.search(query) or developer_subject.named_work(query)):
        return False
    text = clean(query).rstrip('。!? ')
    if _STYLE_TASK.search(text) or _PREFERENCE.search(text):
        return True
    # 近況を言い切ったときだけ。文中に照会や別の問いがあれば通常の検索を保つ。
    if re.search(r'[?？]|なぜ|どんな|何を|どう|なにを|過去|質問|聞きた|知りた|確認|読みた|見た[いか]|'
                 r'覚えて|思い出|もう一度|再度|あの時|あのとき|お願い|ほし[いか]|探し|見せ|説明', query):
        return False
    if (re.search('ごめん|すみません|申し訳', text) and re.search('さっき|先ほど', text)
            and re.search(r'(?:かった|でした|ました)(?:よ|ね)?$', text)):
        return True
    if 'さっきの' in text:
        return False
    # 「この話には興味がないんだ」は現在の関心の表明。話者の記憶・好みは
    # 保持し、同じ語が過去の番組原稿に出たかどうかまでは検索しない。
    if (not re.search(r'[。！!]|以前|あの頃|この前|前の|前に|どの|いつ|どれ|内容|誰|だれ|なに|何|'
                      r'知って|あるか|ないか|出して|聞いて|してくれ|ください|ほしい|見たい|読みたい', text)
            and re.search(r'興味[がはも]?(?:あまり|あんまり|全然|そんなに|特に)?'
                          r'(?:ある|ない|湧かない|わかない|なくなった|なくて[、, ]?[^、,]{1,18}ない)'
                          r'(?:んだ|んです)(?:よね|よ|ね|なあ)?$', text)):
        return True
    if re.search(r'[ぁ-ん]たい(?:んだ|んです)(?:けど|よね|よ|ね)?$', text):
        return True
    if (re.search(r'(?:さっき|先ほど)(?:[、, ]|は|まで|に|から|[一-龥ァ-ヴ])', text)
            and re.search(r'(?:かった|できた|してた|していた|てきた)(?:んだ|んです)?(?:よね|よ|ね)?$', text)):
        return True
    # 日付だけで配信実績を補わない。過去の実体験を言い切ったときだけ。
    return bool(re.search(r'^(?:昨日|きのう|今朝|昨夜|今日|さっき)[はね、, ]', text)
                and re.search(r'(?:った|いた|ていた|きた|たんだ|ったんだ|できた|なった)(?:よね|よ|ね|なあ)?$', text))


def _spoken_clauses(query):
    clauses = [s.strip() for s in re.split(r'(?<=[。!?])\s*', query) if s.strip()]
    if len(clauses) != 1:
        return clauses
    # 推定境界は句点より弱い。短い語尾を単独の質問として扱わない。
    parts = spoken_parts(query)
    while len(parts) > 1 and len(parts[-1].rstrip('!?。')) < 7:
        parts[-2:] = [''.join(parts[-2:])]
    if len(parts) < 3:
        return clauses
    last = parts[-1]
    if _CORRECTION.search(last):
        return parts
    # 「昨日の配信だったよね（説明）費用は？」。主題や期間が末尾にない
    # 追問では、説明の長さにかかわらず最後の関連する手掛かりを残す。
    stated_time = DATE.search(last) or re.search(r'今日|昨日|一昨日|おととい|きのう|今朝|昨夜|今週|今月|先週|先月|前回', last)
    if not stated_time and (_FOLLOW_UP.search(last) or categories(last) - {'owner'}
                            or re.search(r'覚えて|思い出|前の|以前', last)):
        for i in range(len(parts)-2, -1, -1):
            part = parts[i]
            if DATE.search(part) or re.search(r'昨日|一昨日|おととい|きのう|今朝|昨夜|今週|今月|先週|先月|前回|以前|この前', part):
                return [part + last]
            if _CORRECTION.search(part):
                break
    # 最後が長い補足だけなら、その前に明示された照会を失わない。
    if not explicit(last) and not re.search(r'くれる|ほしい|欲しい|お願い|やめ|戻して|どう思う|じゃあ', last):
        for part in reversed(parts[:-1]):
            if re.search(r'教えて|調べて|覚えて|検索して|思い出して', part) and explicit(part):
                return [part + last]
            if _CORRECTION.search(part):
                break
    return parts


def spoken_query(text, continuation=''):
    """日本語音声の検索対象。前半の話題を後から取り下げた場合は引き継がない。"""
    from ravora.luna_voice import ends_topic, restore_request

    if not isinstance(continuation, str) or (continuation and (
            not continuation.strip() or not text.endswith(' ' + continuation)
            or not text[:-(len(continuation)+1)].strip())):
        raise ValueError('BAD_CONTINUATION')
    if held(text) or source_block_reason(text):
        return SpokenQuery('', False)
    query = clean(continuation or text)
    if conversational_request(query):
        return SpokenQuery('', False)
    # 長い説明中の「口を開く前に」「僕の」「好き」だけで資料を探さない。
    clauses = _spoken_clauses(query)
    last = clauses[-1] if clauses else query
    if ends_topic(query) or (restore_request(last) and not categories(last) - {'owner'}):
        return SpokenQuery('', False)
    if continuation:
        # 「昨日の配信の」→「費用は？」のように途中から補った目的語は残す。
        if not _CORRECTION.search(query):
            prior = clean(text[:-(len(continuation)+1)]).rstrip('。!? ')
            previous = (_spoken_clauses(prior) or [''])[-1]
            if prior.endswith(('の', 'と', 'について', 'で', 'は', 'を')) or (
                    _FOLLOW_UP.search(query) and explicit(previous)):
                query = previous + ' ' + query
    elif len(clauses) > 1 and _CORRECTION.search(last):
        query = last
    elif len(clauses) > 2:
        # 短い追問では直前の主題・日付を残す。話題転換以降は最新の依頼だけを扱う。
        query = last
        if _FOLLOW_UP.search(last):
            topic = next((s for s in reversed(clauses[-3:-1]) if explicit(s) or spoken_terms(s)), '')
            query = topic + last
    kinds = categories(query)
    if 'owner' in kinds and not _REFERENCE.search(query):
        if not re.search(r'会話|約束|続き|開発者|好み|昔|(?:僕|ぼく|私|俺)の.+(?:は[?。]?$|好|嫌|名前|出身)', query):
            kinds.discard('owner')
    # 「何か言いたそう？」「戻してくれる？」の疑問符は検索の指示ではない。
    terms = spoken_terms(query)
    subject = terms and re.search(
        r'(?:は|の話|の件|のこと|って|について|って何|を教えて)[?。]?$|'
        r'[ァ-ヺー一-龯々]{2,}\?$|何を|どこで|どんな|いつの|どうなった|だったっけ', query)
    search = bool(kinds or DATE.search(query) or _REFERENCE.search(query) or subject)
    if (not kinds and _TOKEN_WORD.search(query) and not DATE.search(query)
            and set(terms) <= {'仕組', '意味', '単位', '定義', '説明', '概念'}):
        # 「意味」「仕組」だけで別の過去会話や記事を拾わない。直近の対話は別に照合する。
        search = False
    return SpokenQuery(query, search)


def keywords(query):
    raw = clean(query)
    raw = DATE.sub(' ', raw)
    raw = re.sub(r'「([^」]{2,50})」', r' \1 ', raw)
    for term in sorted(STOP, key=lambda s: (-len(s), s)):
        if not term.isascii():
            raw = raw.replace(term, ' ')
    for cue in CUES.values():
        raw = re.sub(cue, ' ', raw, flags=re.IGNORECASE)
    hits = re.findall(r'[一-龯々]{2,24}|[ァ-ヺー]{2,32}|[a-z][a-z0-9]{2,32}', raw)
    return tuple(dict.fromkeys(x for x in hits if x not in STOP))[:6]


_CLOCK_RANGE = re.compile(
    r'(?<!\d)(午前|午後)?(\d{1,2})時(?:(半)|(\d{1,2})分)?(?:ごろ|頃|ぐらい)?(?:から|[〜~～－-])'
    r'(午前|午後)?(\d{1,2})時(?:(半)|(\d{1,2})分)?')


def conversation_hours(query):
    """会話履歴用のJSTの半開区間。明示された時刻を「朝方」等より優先する。"""
    text = re.sub(r'\s+', '', clean(query))
    if not (dialogue_intent(text) == 'summary' or re.search('話した|話して|会話|覚えて|言った',text)):
        return None
    if _PROGRAM.search(text):
        return None
    if match := _CLOCK_RANGE.search(text):
        times = []
        for marker,hour,half,minutes in (match.groups()[:4],match.groups()[4:]):
            h,m = int(hour), 30 if half else int(minutes or 0)
            if h > 24 or (marker and h > 12) or m >= 60 or (h == 24 and m):
                return (0,0)
            if times and not marker and match[1] == '午後' and 1 <= h < 12:
                h += 12
            if marker:
                h = h % 12 + (12 if marker == '午後' else 0)
            times.append(h*60+m)
        start,end = times
        if start == end or start >= 1440:
            return (0,0)
        return start,end + (1440 if end < start else 0)
    if '朝方' in text or '明け方' in text:
        return (180,540)
    if '今朝' in text or re.search(r'(?:今日|昨日|一昨日)の?朝',text):
        return (300,720)


def date_span(query, when):
    day = datetime.fromtimestamp(when, JST).replace(hour=0, minute=0, second=0, microsecond=0)
    match = DATE.search(query)
    if match:
        year, month, date = match.groups()
        try:
            day = day.replace(year=int(year or day.year), month=int(month), day=int(date))
            if not year and day.timestamp() > when:
                day = day.replace(year=day.year - 1)
        except ValueError:
            return (0, 0)
    elif re.search('一昨日|おととい', query):
        day -= timedelta(days=2)
    elif re.search('昨日|昨夜|昨晩|きのう|yesterday', query):
        day -= timedelta(days=1)
    elif re.search('今月|先月', query):
        day = day.replace(day=1)
        if '先月' in query:
            day = (day - timedelta(days=1)).replace(day=1)
        return day.timestamp(), (day + timedelta(days=32)).replace(day=1).timestamp()
    elif re.search('今週|先週', query):
        day -= timedelta(days=day.weekday() + (7 if '先週' in query else 0))
        return day.timestamp(), (day + timedelta(days=7)).timestamp()
    elif re.search('明日|あした|tomorrow', query):
        day += timedelta(days=1)
    elif not re.search('今日|本日|今朝|今夜|きょう|today', query) and not conversation_hours(query):
        return None
    if hours := conversation_hours(query):
        if hours == (0,0):
            return (0,0)
        return tuple((day + timedelta(minutes=m)).timestamp() for m in hours)
    return day.timestamp(), (day + timedelta(days=1)).timestamp()


def at(stamp, *, day=False):
    return datetime.fromtimestamp(float(stamp), JST).strftime('%Y-%m-%d' if day else '%Y-%m-%d %H:%M')


def entry(label, text, stamp=None):
    item = {'kind': PRIVATE, 'tier': 3, 'source': label, 'text': text}
    if stamp:
        item['jst'] = at(stamp)
    return item


def matches(text, terms):
    s = clean(text)
    return sum(min(12, len(w)) for w in terms if w in s)


def clipped(text, terms, maximum=370):
    s = ' '.join(text.split())
    where = next((clean(s).find(term) for term in terms if term in clean(s)), 0)
    start = min(max(0, len(s) - maximum), max(0, where - 65))
    return ('…' if start else '') + s[start : start + maximum] + ('…' if start + maximum < len(s) else '')


def choose(items, limit, max_chars):
    picked = []
    seen = set()
    for item in items:
        if len(picked) >= limit:
            break
        if not safe(item['text']) or item['text'] in seen:
            continue
        if len(context_text(picked + [item])) <= max_chars:
            picked.append(item)
            seen.add(item['text'])
    return picked
