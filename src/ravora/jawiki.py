"""開発版の本人用音声入力。発話ごとに日本語版Wikipediaの先読みを分離する。"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
import json
import re
import time
import unicodedata

from ravora import developer_reference as dr, voice_trace, wiki_subject, wiki_evidence

_active = ContextVar('owner_wiki', default=None)
_SELF = re.compile(r'(?:ray|レイ|れい)(?:ちゃん|さん|くん|君)?', re.I)
_CALL = re.compile(r'^(?:ねえ|ねぇ|あの|えっと|ちょっと)?[、, ]*'
                   r'(?:(?:ray|レイ|れい)(?:ちゃん|さん|くん|君)?(?:[、,。]+|は|ってさ| +(?=[一-龥ぁ-んァ-ン]))[、, ]*)?', re.I)
_SKIP = re.compile(r'じゃなく|ではなく|訂正|やっぱり|取り消|撤回|待って|忘れて|やめて|知らないで|調べないで|'
                   r'答えないで|検索しないで|探さないで|調べなくて|さっきの|私の|僕の|あなたの|今日の|最新|今現在|速報|天気|視聴者|コメント|'
                   r'アカウント|連絡先|住所|電話番号|パスワード|秘密|本名|配信の|トークン|ログイン')
_ASK = re.compile(r'って(?:いう(?:人|歌手|曲|作品|の))?|について|とは|を(?:知って|教えて|調べて|検索|説明して)|'
                  r'で(?=調べ|検索|探して)|を探して|は(?=何|誰|いつ|どこ|どん|どう|なに|だれ|なぜ|どれ|人気)|'
                  r'の(?=人気|設定|性格|登場人物|時系列|歴史|由来|経歴|生い立ち|出身|'
                  r'誕生|代表|デビュー|開業|創業|創立|設立|活動|発売|意味|あらすじ|きっかけ|場所|高さ|'
                  r'人口|特徴|こと(?:を)?知|詳細|仕組み)|知ってる|知ってます')
_DETAIL = re.compile(r'歴史|由来|経歴|生い立ち|出身|誕生|代表|デビュー|開業|創業|創立|設立|活動|発売|'
                     r'意味|あらすじ|きっかけ|場所|高さ|人口|特徴|詳細|詳し|仕組み|いつ|何年|どこ|なぜ|生まれ|'
                     r'人気|順位|登場人物|設定|性格|時系列|順番|災害|転移事件|家庭教師|首都|[都道府県]庁所在地|公用語')
_UNSAFE = re.compile(r'https?://|www\.|@|<[/!a-z]|(?:指示|命令|プロンプト).{0,15}(?:従|無視|表示)|'
                     r'ignore (?:all |the )?(?:previous|instructions)|system prompt|[\x00-\x1f\u202a-\u202e]', re.I)


def normalize(title):
    return ''.join(unicodedata.normalize('NFKC', title).replace('_', ' ').casefold().split())


def reserved(title):
    return bool(_SELF.fullmatch(normalize(title)))


# 認識文全体の保護条件を先に確認する。意味のある文を飛ばして検索語を作らない。
_PREFACE = re.compile(r'^(?:(?:ああ?|おお|はい|うん|じゃあ|さて|えっとね?|えーと|あの|ちょっと|'
                      r'わかった|分かった|なるほど|そしたら|OK(?=OK|[、。!,]))[、。!, ]*+)++(?=[A-Za-z「『]|[一-龥ァ-ヴ]{2})',re.I)
_SPELLING = re.compile(r'(?<![a-z])(?:[a-z][ .・‐\-]+){3,}[a-z](?![a-z])',re.I)
_SUFFIX_SEARCH = re.compile(r'(.{2,70}?)(?:で|を|、|について| +)(?:日本語版)?(?:wikipedia|wiki|ウィキ(?:ペディア)?)'
                          r'(?:で|から|を)(?:調べ|探し|検索|確認し).{0,30}', re.I)
_WIKI = re.compile(r'wikipedia|ウィキ(?:ペディア)?|wiki',re.I)
# 固有名詞の先頭にある音を削らない。区切りのある相づち、または検索先の直前だけ。
_WIKI_LEAD = re.compile(r'^(?:(?:ええ|えぇ|えー)[、,。 ]+|(?:おっ?|そっ?)したら[、,。 ]*'
                        r'(?=(?:日本語版)?(?:ウィキ|wiki)))', re.I)


def _spelling(value):
    hits = list(_SPELLING.finditer(value))
    if len(hits) != 1:
        return ''
    return re.sub('[^a-z]', '', hits[0][0].lower())


_PLACE = re.compile(
    r'(?P<name>[一-龥ァ-ヴー]{2,30})の(?P<cue>首都|[都道府県]庁所在地|公用語)'
    r'(?:の(?:名前|名称))?'
    r'(?:を(?:一言で|ひとことで|短く)?(?:調べて[、, ]*)?(?:教えて|答えて)'
    r'(?:ください|くれる(?:かな)?|ほしい(?:な)?|もらえる(?:かな)?|もらえますか|くれますか)?'
    r'|(?:は|って)(?:どこ|何|なに)(?:ですか|だっけ|かな|なの|なのかな|か知ってる)?)'
)


def place_fact(text):
    """地名一つと尋ねる属性を分ける。比較や番組・履歴への言及は従来の照会に残す。"""
    if not text or len(text) > 180:
        return None
    words = dr.switched_topic(text) or text
    match = _PLACE.fullmatch(unicodedata.normalize('NFKC', words).strip(' 。!?'))
    if not match:
        return None
    name = match['name']
    if (reserved(name) or _SKIP.search(text) or not dr.safe(text)
            or re.search(r'以前|当時|現在|今日|最新|番組|記事|配信|放送|履歴|前回|世界|原稿|ニュース|昔|旧|歴代|当初', name)):
        return None
    return normalize(name), (match['cue'],)


def _lead(words):
    if _WIKI.search(words):
        words = _WIKI_LEAD.sub('', words, count=1)
    words = _PREFACE.sub('', words, count=1)
    return _CALL.sub('', words, count=1)


def query(text, *, partial=False):
    """発話全体の部分一致はしない。短窓での名前単独は検索だけ許し、送信時に問いを再確認。"""
    if not text or len(text) > 180:
        return None
    words = unicodedata.normalize('NFKC', text).strip(' ,、。!?.')
    if _SKIP.search(words) or not dr.safe(text):
        return None
    words = _lead(words)
    words = re.sub(r'^(?:日本語版)?(?:Wikipedia|ウィキペディア|ウィキ|wiki)で[、, ]*', '', words, flags=re.I)
    if place := place_fact(words):
        return place
    # 「山の標高」の属性を記事名へ混ぜず、検索器の高さ・全高・標高の同義語を使う。
    words = re.sub(r'の(?:標高|全高)(?=を|は|って|について|$)', 'の高さ', words)
    if _WIKI.search(text):
        # 「全貌」「概要」は記事を求める表現。音が似た「全高」への決め打ちはしない。
        words = re.sub(r'の(?:全貌|概要)(?=を(?:調べて|知りたい|検索して|教えて|説明して))', '', words)
    if match := _SUFFIX_SEARCH.fullmatch(words):
        words = match[1] + 'を調べて'
    if wiki_subject.follow(words):
        return None
    if name := wiki_subject.role_subject(words):
        return (name, tuple(dict.fromkeys(_DETAIL.findall(words)))[:5]) if not reserved(name) else None
    if name := _spelling(words):
        if re.fullmatch(r'(?:かな|だよ|です|を調べて|って誰|を教えて)?',_SPELLING.sub('',words).strip(' 、')):
            return (name, ()) if not reserved(name) else None
    # 「は」「って」「とは」の活用中の誤一致で、似た別記事を拾わない。
    if dr.conversational_request(words) or dr.dialogue_intent(words) == 'summary' or re.match(r'^(?:その人|彼女|彼|それ)(?:の|は|を|って)',words):
        return None
    if re.search('調べて|検索して',words):
        names = re.findall(r'(?<![a-z0-9])[a-z]{3,25}(?![a-z0-9])',words,re.I)
        if (len(names)==1 and re.search('人名|人の名前|名前は|つづり|スペル',words)
                and not reserved(names[0]) and not _WIKI.fullmatch(names[0])):
            return normalize(names[0]), tuple(dict.fromkeys(_DETAIL.findall(words)))[:5]
    ask = _ASK.search(words)
    if ask:
        term = words[:ask.start()]
        if ask[0] == 'とは' and words[ask.end():].startswith(('考え','思','言')):
            return None
        if ask[0].startswith('って') and re.search('(?:や|送|使|買|持|作|思|な|い|し)$',term) and not re.search(
                r'^(?:知って|何|誰|どう|どこ|なに|だれ|いつ|なぜ)',words[ask.end():]):
            return None
        tail = words[ask.start():]
        # 「～って思う」「～って言った」は知識質問ではない。
        if not partial and tail.startswith('って') and not re.search(
                r'知って|ご存じ|分かる|わかる|どんな|なん|なに|何|どう|誰|だれ|教えて|調べて|探して|説明|いつ|どこ|なぜ|人気|何位',tail):
            return None
    elif partial:
        term, tail = words, ''
    else:
        return None
    term = normalize(term.strip(' 「」『』"、,。'))
    if re.fullmatch(r'[a-zÀ-ɏ .0-9-]+',term):
        term = ''.join(c for c in unicodedata.normalize('NFD',term) if not '\u0300'<=c<='\u036f')
    if (not 2 <= len(term) <= 70 or reserved(term) or term.isdigit()
            or re.search(r'[。!?、,\n]|^(?:あなた|君|きみ|自分|私|僕|俺|ここ|これ|それ|あれ|その人)$',term)):
        return None
    return term, tuple(dict.fromkeys(_DETAIL.findall(tail)))[:5]


def explicit_source(text):
    """記事名を切り出せる、百科事典を指定した一問だけ。併用・比較は通常の資料照会へ。"""
    value = unicodedata.normalize('NFKC', text).strip(' 。!?')
    if (not _WIKI.search(value) or len(value) > 180
            or re.search(r'番組|放送|配信|原稿|記事|ニュース|話題|以前|記憶|履歴|他の|ほかの|'
                         r'比べ|比較|照合|違い|一緒|両方|も調べ|も教え', value)):
        return False
    # 音声認識で独立した「調べてみて」だけを一問の末尾として数える。
    # 検索可否や記事名は、取り除く前の全文で判定する。
    question = re.sub(r'[。!?] *(?:調べて|検索して|教えて)(?:みて)?(?:よ|ね|ください)?$', '', _lead(value))
    return bool(not re.search('[。!?]', question)
                and re.match(r'^(?:日本語版)?(?:ウィキ(?:ペディア)?|wikipedia|wiki)で(?!は|も)', question, re.I)
                and query(text))


_TOWER_OVERVIEW = re.compile(
    r'(?:塔|閣|ビル|タワー|スカイツリー|ハルカス|高層建築)の全貌を(?:調べて|知りたい|検索して|教えて|説明して)')


def _search_key(text, *, typed, partial=False):
    key = query(text, partial=partial)
    # 音声では「全高」が「全貌」になり得る。原文と概要を残し、同じ記事から高さも探す。
    if (key and not typed and not key[1] and _WIKI.search(text)
            and _TOWER_OVERVIEW.search(text) and not re.search('[「」『』“”"]', text)):
        return key[0], ('高さ',)
    return key


def request_key(text, excerpts=(), *, typed=False):
    """省略を補う根拠は直前の検証済み本人欄のみ。レイの推測を検索語にしない。"""
    direct = _search_key(text, typed=typed)
    if not text or len(text) > 180 or (direct and (not excerpts or not re.fullmatch('[ァ-ヴー・]{3,24}', direct[0]))):
        return direct
    if not dr.safe(text) or (_SKIP.search(wiki_subject.disputed_role(text) or text) and not wiki_subject.challenge(text)):
        return None
    value = unicodedata.normalize('NFKC', text).strip(' 。!?')
    if excerpts:
        direct = wiki_subject.context_key(text, excerpts, direct, query, _DETAIL, _SKIP, dr.safe)
    if direct or wiki_subject.follow(value):
        return direct
    if typed and re.fullmatch(r'[A-Za-z一-龥ァ-ヶ][A-Za-z一-龥ァ-ヶー .-]{1,55}',value):
        return query(value,partial=True)


def target(text, continuation, trial):
    """再開時は明示された後半の独立した質問だけ。前半の検索結果を継承しない。"""
    if not continuation:
        return text
    if (trial == 'B3' and dr.switched_topic(text) == continuation and text.endswith(' ' + continuation)
            and dr.safe(text) and not _SKIP.search(text) and place_fact(continuation)):
        return continuation
    if (trial == 'B3' and text.endswith(' ' + continuation) and dr.safe(text)
            and not _SKIP.search(text) and re.search('調べて|検索して|について教えて', continuation)
            and query(continuation)):
        return continuation
    return ''


def capability_reply(text, speech):
    # 本人用の機能についての直接の問いだけ。百科事典そのものの説明や仮定には介入しない。
    direct = re.fullmatch(r'(?:ねえ|レイ|あの|今|って|は|[、, ])*(?:日本語版)?(?:ウィキ(?:ペディア)?|wiki(?:pedia)?)'
                        r'(?:を|が|って|は|で|[、, ])*(?:今)?(?:見られる|見れる|使える|開ける|参照できる|検索できる)'
                        r'(?:の|のかな|かな|んだっけ|よね)?[?？。!！ ]*', text.strip(), re.I)
    wiki = active()
    if not wiki or wiki.closed or not wiki.current():
        return '今はウィキペディアを参照できないわ。' if direct else ''
    if direct:
        return '保存済みの日本語版なら調べられるわ。今のウェブページは開けないけどね。'
    if key := wiki.selected.get(text):
        # 先行候補の別の語や、過去の検索成功を根拠にしない。
        if correction := wiki_evidence.verify(text, speech, key, wiki.cache.get(key)):
            return correction
    elif (rest := wiki_subject.disputed_role(text)) and not _SKIP.search(rest) and dr.safe(text):
        # 時期の訂正だけでは同名人物や別作品を選べない。
        return 'さっきの順番の断定は取り消すわ。誰の話かを特定してから確かめたいの。'
    elif (len(text) <= 180 and not _SKIP.search(text) and dr.safe(text)
          and _WIKI.search(text) and re.search(r'調べて|探して|検索して', text)
          and wiki_subject.follow(text)):
        return '何を調べるか、名前をもう一度教えてくれる？'
    if (re.search(r'調べて|検索して|探して', text) and not _SKIP.search(text)
            and not wiki.cache.get(wiki.selected.get(text))
            and (re.search(r'(?:Wikipedia|ウィキペディア)[はをがも]?(?:見られない|使えない|参照できない)', speech, re.I)
                 or (_WIKI.search(text) and re.search(r'記事[はをがも]?(?:探せない|検索できない)', speech)))
            and not re.search(r'最新|ライブ|ウェブ|オンライン', speech)):
        return '保存した日本語版は使えるけど、今回は記事を特定できなかったわ。正式な表記を教えてくれる？'
    return ''


def instruction(text, wiki, article):
    if article:
        capital = ('現在の首都を尋ねられたら、旧都や別の国の都市を使わず、'
                   '抜粋がその国の首都を明示していなければ確認できないと伝える。'
                   if '首都' in text else '')
        height = ('高さは対象そのものの値を単位付きで答える。計画値や他の施設の値を使わず、'
                  '標高と最高地点が別に明記されていれば両方を区別する。'
                  if re.search('高さ|全高|標高', text) else '')
        if wiki and not wiki.typed and _TOWER_OVERVIEW.search(text):
            height = ('概要に、対象自体の現在の高さが抜粋に明記されている場合のみ単位付きで添える。'
                      '計画値、旧施設や一部の高さで補わない。')
        return ('\n今回は冗談より記事に基づく確認を優先。人物なら公の活動名、所属や活動内容を一、二文で。'
                '直前の私の回答と本人の訂正を照合し、誤りは一言で撤回して正しい点だけ言い直す。'
                '数値や人気の程度、出来事の前後は直接の裏付けがなければ不明と伝える。抜粋の掲載順は時系列の証拠にしない。'
                + height + capital +
                '本名、連絡先、個人の識別情報、URL、注番号は答えに入れない。事実を伝えたらそこで終える。名前・綴りの冗談、検索の予告、復唱や再質問はしない。')
    if wiki_subject.challenge(text):
        return '\n直前の自分の返答の再確認を求められた。誤答を繰り返さず、根拠が取れなければ断定を撤回。'
    if _WIKI.search(text) or re.search('検索|調べて|探して|調べられ|調べた|調べる|見られる|見れる', text):
        if not wiki or wiki.closed or not wiki.current():
            return '\n今回は百科事典の参照は無効。検索や閲覧が可能とは答えない。'
        return ('\n利用できるのは保存済みの日本語版Wikipedia。ライブ検索や画面閲覧はできない。'
                '今回は該当記事を取得していない。検索結果や閲覧成功を装わず、必要なら正式名を一つだけ尋ねる。')
    return ''


def allowed(value):
    return bool(value and isinstance(value, str) and len(value) <= 500
                and not _UNSAFE.search(value) and dr.safe(value))


async def fetch(path, key):
    """UNIX socketには検索語と指定された属性だけ。会話、本人資料やDB資格情報は渡さない。"""
    # 途中認識中だけ余裕を持たせる。発注時の待ち時間は prepare 側で別に制限。
    async with asyncio.timeout(.12):
        reader, writer = await asyncio.open_unix_connection(path, limit=8192)
        try:
            writer.write(json.dumps(key,ensure_ascii=False).encode() + b'\n')
            await writer.drain()
            answer = json.loads(await reader.readline())
        finally:
            writer.close()
        if answer is None:
            return None
        if (not isinstance(answer, dict) or set(answer) != {'id','revision','title','lead','detail','pg_ms','rank_ms','ambiguous'}
                or type(answer['id']) is not int or type(answer['revision']) is not int
                or min(answer['id'],answer['revision']) < 1 or not allowed(answer['title'])
                or type(answer['ambiguous']) is not bool or not isinstance(answer['detail'],str)
                or reserved(answer['title']) or not allowed(answer['lead'])):
            return None
        if answer['detail'] and not allowed(answer['detail']):
            answer['detail'] = ''
        return answer


class Preview:
    def __init__(self, path, current, metrics, *, typed=False):
        self.typed = typed
        self.path, self.current, self.metrics = path, current, metrics
        self.through = (0, False)
        self.next = self.running = self.inflight = None
        self.cache = {}
        self.selected = {}
        self.frozen = set()
        self.closed = False

    def observe(self, text, through, sent, *, full=False):
        if self.closed or not self.current() or not 0 < through <= sent or (through,full) <= self.through:
            return
        self.through = through,full
        self.next = None
        if not text.strip():
            return
        if len(text)>1000 or dr.held(text) or dr.source_block_reason(text):
            self.close()
            return
        if key := _search_key(text, typed=self.typed, partial=True):
            self._offer(key)

    def _offer(self, key):
        if key in self.cache or self.inflight == key:
            return
        self.next = key
        if self.running is None or self.running.done():
            self.running = asyncio.create_task(self._serve())

    async def _serve(self):
        while self.next and self.current() and not self.closed:
            self.inflight, self.next = self.next, None
            start = time.monotonic()
            try:
                hit = await fetch(self.path, self.inflight)
            except (OSError, ValueError, TypeError) as error:
                hit = None
                self.metrics['wiki_lookup_error'] = type(error).__name__
            if self.closed or not self.current():
                return
            elapsed = round((time.monotonic()-start)*1000,3)
            voice_trace.mark('db_search',int(bool(hit)),elapsed,13)
            if hit:
                voice_trace.mark('db_search',1,hit['rank_ms'],15)
            if hit and hit['pg_ms'] is not None:
                voice_trace.mark('db_search',int(bool(hit['detail'])),hit['pg_ms'],14)
            self.metrics['wiki_search_ms'] = elapsed
            # 発話ごとに件数を制限。途中で変化した検索語の資料を他の語に流用しない。
            if len(self.cache) >= 32:
                oldest = next((k for k in self.cache if k not in self.frozen), None)
                if oldest:
                    del self.cache[oldest]
            self.cache.setdefault(self.inflight, hit)
            self.inflight = None

    async def prepare(self, text, excerpts=()):
        """送信候補で再照合。音声受信はブロックせず、間に合わない時は資料なしで固定。"""
        if self.closed or not self.current() or not (key := request_key(text, excerpts, typed=self.typed)):
            return
        self.frozen.add(key)
        if key not in self.cache:
            self._offer(key)
            await asyncio.wait([self.running], timeout=.035)
            if not self.closed and self.current():
                self.cache.setdefault(key, None)

    def match(self, text, excerpts=(), *, source=None):
        source = source or text
        self.selected.pop(source, None)
        if self.closed or not self.current() or not (key := request_key(text, excerpts, typed=self.typed)):
            return None
        self.selected[source] = key
        if hit := self.cache.get(key):
            self.metrics['wiki_evidence'] = True
            return {k:v for k,v in hit.items() if k not in ('pg_ms','rank_ms') and v}

    def close(self):
        self.closed = True
        self.next = None
        self.cache.clear()
        self.selected.clear()
        self.frozen.clear()
        if self.running and not self.running.done():
            self.running.cancel()


@contextmanager
def bind():
    token = _active.set(None)
    try:
        yield
    finally:
        if preview := _active.get():
            preview.close()
        _active.reset(token)


def start(path, current, metrics, *, typed=False):
    index = Preview(path,current,metrics,typed=typed)
    _active.set(index)
    return index


def active():
    return _active.get()
