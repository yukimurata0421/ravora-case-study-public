"""日本語のレイの口調、言い回し、着眼点を選ぶ。DBの自由文を指示に使わない。"""
from collections import Counter
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
import json
import logging
import sqlite3
import re
import time
import unicodedata

from ravora import luna_phrasing
from ravora.ray_register import register


# 口調は共通。レイが大事にするものは ray_personality の投稿用設定と同じ方向に絞る。
ATTENTION = {
    'detail': '数字や肩書きだけで決めず、小さな工夫や意外な違いにひかれる。',
    'choice': 'うまくいかない時にどうやり方を変えるかにひかれる。',
    'empathy': '人の気持ちを決めつけず、さりげない気遣いにひかれる。',
}
REGISTER = {
    'feminine': '自然な女性の話し言葉を優先し、難しいところはですます調で。',
    'polite': 'やわらかいですます調を中心に、自然な女性の話し言葉も交える。',
}
# 文章を残さず、何を重く見たかを同じ軸で比較する。複数の軸が同時に当てはまってよい。
ANGLES = (
    ('順序', r'最初|先に|後で|てから|順番|先ほど|真っ先',
     '順番。何から知れば次の話を受け止めやすい？'),
    ('相手', r'相手|聞き手|受け手|伝わ|届く|会話|伝え|向き合',
     '受け取る人に注目。相手が違うと、どの部分が生きてくる？'),
    ('制約', r'間に合|時期|期限|タイミング|待[つちたっ]|限られ|時間',
     '機会に注目。いつまで選べるかで、選択の価値はどう変わる？'),
    ('見分け方', r'見分け|聞き分け|区別|確かめ|比べ|手がかり|手掛かり',
     'よく似た二つを見分ける決め手はどこ？ 一見同じに見える理由から考える。'),
    ('見落とし', r'見逃|見えな|取りこぼ|見落|埋もれ|分からな|拾え|気づ',
     '見過ごしそうな一点に注目。それが抜けると受け止め方はどうずれる？'),
    ('裁量', r'任せ|託|自分で|役割|委ね|頼[るりっ]|自分の手',
     '自分で決められることと人に委ねることの境目が、どこにあるか考える。'),
    ('実践', r'試[すしせ]|実際|くり返|繰り返|身に|練習|なじ|習慣|慣れ',
     '一度で足りることと、繰り返して初めて分かることの違いを考える。'),
    ('転換', r'変え|切り替|変わ|一転|別の道|きっかけ|諦め|転じ',
     '状況が動いたとき、何を残し、何を変えるか。その線引きが気になる。'),
    ('ことば', r'言い方|言葉|響き|声の|口に|言い回し|表現|音の',
     'その人が選んだ言葉そのものに注目。ありふれた一言に置き換えると何が消える？'),
    ('選択肢', r'選択|選べ|選ん|こだわ|決断|譲れ|優先|条件',
     '選ばなかった方にも良さがある。その良さを手放すだけの違いが私にはあるか考える。'),
)
FORMS = (
    ('条件', r'なら|だったら|あれば|場合|ときは', 'その場面をもう一度確かめるとき、どこにこだわる？ 条件は「〜が目的なら」など。'),
    ('対比', r'より|それでも|反対に|一方|ただ、|けれど', '二つの動作を対比して、自分に響くほうを。条件は「〜だったら」。'),
    ('疑問', r'どう|どこ|なぜ|何が|かしら|かな[。？]', '私の疑問が解けるところから。条件は「〜がもう分かっていたら」。'),
    ('発見', r'意外|面白|ひかれ|気づ|驚|好き|おもしろ', '私には意外な点から。条件は一度だけ聞く時と聞き返せる時など。'),
    ('想像', r'私に|私の|私が|自分に|自分が', '自分の印象を変える一言から。条件は「仮に〜しか知らなかったら」など。'),
)
# 実際の結びのほか、別の位置でも癖になりやすい表現を数える。
HABITS = ('私なら', 'もし', 'たいです', '心が動', '重く見', '耳を傾け', '気になります', '注目します', '大切にしたい', 'からです', 'と思います',
          '確かめたい', '私には', 'なんです', 'ですよね', 'ですね', 'ますね',
          '伝えます', '伝えたい', '優先します', '知りたい', '先に', 'にひかれ', '気になる', '惹かれ', '注目したい',
          '今度は', '選びます', '見たいです', '気がします', '目を向け', '感じます', 'と受け取', '気にし')
_TERM = re.compile(r'[一-龥々]{2,8}|[ァ-ヺー]{3,14}|[a-zA-Z]{3,12}')
_GENERIC = {'自分','注目','優先','大切','今回','最初','一番','理由','判断','気持','情報','気分','言葉','意味','実際','記事','話題'}


def digest(text):
    return sha256(unicodedata.normalize('NFKC', text).encode()).hexdigest()


def _terms(text):
    return tuple(dict.fromkeys(word for word in _TERM.findall(text) if word not in _GENERIC))


def _matches(items, text):
    return [i for i, (_, pattern, _) in enumerate(items) if re.search(pattern, text)]


def describe(text, *, public_news=False, choice=None, anchors=()):
    """一つの発話又は審査済みの見解。会話からトピックや固有名詞を取り出さない。"""
    text = unicodedata.normalize('NFKC', text).strip()
    sentences = [s.strip() for s in re.split(r'[。！？!?\n]+', text) if s.strip()]
    result = dict(register=register(text), endings=luna_phrasing.marks(text),
                  habits=[i for i, word in enumerate(HABITS) if word in text])
    if public_news and sentences:
        core = '。'.join(sentences[:2])
        result.update(start=digest(sentences[0][:6]), end=digest(sentences[-1][-6:]),
                      opener=next((i for i, (_, pattern, _) in enumerate(FORMS)
                                   if re.search(pattern, sentences[0])), -1),
                      angles=_matches(ANGLES, core), words=[digest(s)[:16] for s in _terms(core)[:16]],
                      anchors=list(dict.fromkeys(s for s in anchors if re.fullmatch('[0-9a-f]{64}',s))),
                      lead=digest(sentences[0]), reason=digest(sentences[1]) if len(sentences)>1 else '')
        if choice:
            result['form'] = choice.form
            if choice.focus:
                item = choice.for_anchors(result['anchors'])
                result.update(lens=item.axis, family=item.family, fragment=item.fragment)
            else:
                result['angle'] = choice.angle
    return result


def _rank(total, used, seed):
    """頻度、最後に使った順、同率時だけ題材ごとの順番で選ぶ。"""
    count = Counter(used)
    last = {k: i for i, k in enumerate(used)}
    return min(range(total), key=lambda i: (count[i], last.get(i,-1), (i-seed) % total))


@dataclass(frozen=True)
class Choice:
    register: str
    attention: str
    ending: int
    angle: int
    form: int
    avoid: tuple
    words: tuple
    evidence: tuple
    recent: int
    related: int
    prior_angles: tuple = ()
    last_words: tuple = ()
    focus: tuple = ()
    learn_failures: bool = False

    def for_anchors(self, anchors):
        if len(set(anchors)) == 1:
            for item in self.focus:
                if item.anchor in anchors:
                    return item
        raise ValueError('NEWS_FOCUS_NOT_USED')

    def encode(self):
        data = asdict(self)
        if not self.focus:
            del data['focus']  # 既存の原稿と同じキーを保つ。
        if not self.learn_failures:
            del data['learn_failures']
        return json.dumps(data, sort_keys=True, separators=(',', ':'))

    @classmethod
    def decode(cls, text):
        data = json.loads(text)
        for k in ('avoid','words','evidence','prior_angles','last_words'):
            if k in data:
                data[k] = tuple(data[k])
        if 'focus' in data:
            from ravora.ray_perspectives import Focus, LIMIT
            if not isinstance(data['focus'], list) or not 1 <= len(data['focus']) <= LIMIT:
                raise ValueError('INVALID_RAY_FOCUS_PLAN')
            data['focus'] = tuple(Focus(**v) for v in data['focus'])
            for field in ('key', 'anchor'):
                if len({getattr(v, field) for v in data['focus']}) != len(data['focus']):
                    raise ValueError('DUPLICATE_RAY_FOCUS')
        obj = cls(**data)
        if (type(obj.learn_failures) is not bool or obj.learn_failures and not obj.focus
                or obj.register not in REGISTER or obj.attention not in ATTENTION or
            any(type(v) is not int or not 0 <= v <= 32 for v in (obj.recent,obj.related)) or
            any(type(i) is not int or not 0 <= i < n for i,n in (
                (obj.ending,len(luna_phrasing.STYLES)),(obj.angle,len(ANGLES)),(obj.form,len(FORMS)))) or
            any(type(i) is not int or not 0 <= i < len(HABITS) for i in obj.avoid) or
            any(type(i) is not int or not 0 <= i < len(ANGLES) for i in obj.prior_angles) or
            any(not re.fullmatch(r'[0-9a-f]{16}', x) for x in obj.words + obj.last_words) or
            any(not re.fullmatch(r'[0-9a-f]{64}', x) for x in obj.evidence)):
            raise ValueError('INVALID_RAY_SPEECH_PLAN')
        return obj

    def delivery(self):
        hint = REGISTER[self.register] + '「〜だ」「〜だよ」「〜だな」の言い切りは避ける。'
        if self.register == 'feminine':
            hint += '自然なら一箇所だけ「' + luna_phrasing.STYLES[self.ending][0] + '」のような結びを。'
        if self.avoid:
            hint += '最近よく使った「'+'」「'.join(HABITS[i] for i in self.avoid)+'」は今回は控える。'
        return hint

    def news(self, text, *, focus=None):
        angle = '切り口の候補。' + ANGLES[self.angle][2] + '話し方の候補。' + FORMS[self.form][2]
        if self.focus:
            from ravora.news_angles_ja import LENSES
            if focus not in self.focus:
                raise ValueError('NEWS_FOCUS_REQUIRED')
            lens = LENSES[focus.axis]
            angle = ('今回の問いは「' + lens.question + '」。' + lens.requires +
                     'を原文に確かめ、問いを読まずに判断と理由で答える。')
        hint = (self.delivery() + 'レイは' + ATTENTION[self.attention] + '性格の紹介はせず、この場面に合う時だけ生かす。'
                + angle)
        if self.prior_angles and not self.focus:
            hint += '前の見方は「'+'、'.join(ANGLES[i][0] for i in self.prior_angles)+'」。同じ理由の言い換えを避ける。'
        # 指示に入れられる語は今回の公開原文に実在する語だけ。保存値や以前の発言を連結しない。
        seen = [word for word in _terms(text) if digest(word)[:16] in self.words]
        if seen and not self.focus:
            hint += ('これまで「'+'」「'.join(seen[:4])+'」をよく取り上げた。'
                     '同じ場面でも別の手掛かりか、違う理由から考える。根拠を優先。')
        return hint

    def overlap(self, text):
        terms = {digest(s)[:16] for s in _terms(text)}
        return len(terms.intersection(self.words)) + 2*len(terms.intersection(self.last_words))

    def scene_cost(self, text, url):
        # 同じ文を別の媒体が配信した場合も、注目した細部の重なりを評価する。
        cited = sha256((url+'\n'+text).encode()).hexdigest()
        return min(22, self.evidence.count(cited)*9 + self.overlap(text)*3)


def available(db):
    return db.execute('PRAGMA user_version').fetchone()[0] >= 41


def _profile(db):
    return db.execute("SELECT register,attention,recent FROM ray_speech_profile WHERE locale='ja'").fetchone()


def choose(db, *, topic='', slot=None, owner=None, seed=0, empty=False, supported=(),
           learn_failures=False, aired=None, profile=None):
    """全チャンネル共通の口調。会話の利用履歴は本人に限定。準備中は同じ枠の採用稿も見る。"""
    mode, attention, limit = profile if profile is not None else _profile(db)
    recent, related = [], []
    if not empty:
        if owner is not None:
            rows = db.execute("""SELECT h.features FROM ray_speech_history h JOIN conversation_turns t USING(turn_id)
                 JOIN source_events e ON e.id=t.source_event_id
                 JOIN developer_memory_sources d ON d.event_id=e.id AND d.owner_key=e.viewer_key
                 WHERE h.channel='developer' AND t.viewer=? AND e.is_deleted=0 AND e.raw_purged_at IS NULL
                   AND e.expires_at>? ORDER BY h.id DESC LIMIT ?""",(owner,time.time(),limit))
            recent = [json.loads(r[0]) for r in rows][::-1]
        elif aired is not None:
            recent = [item for _,_,item in aired[:limit]][::-1]
            related = [item for kind,key,item in aired if kind=='news' and key==topic][:limit][::-1]
        else:
            rows = db.execute("""SELECT features FROM ray_speech_history WHERE channel<>'developer'
                  ORDER BY id DESC LIMIT ?""",(limit,))
            recent = [json.loads(r[0]) for r in rows][::-1]
        if topic and owner is None:
            if aired is None:
                related = [json.loads(r[0]) for r in db.execute("""SELECT features FROM ray_speech_history
                     WHERE channel='news' AND topic=? ORDER BY id DESC LIMIT ?""",(topic,limit))][::-1]
            if slot is not None:
                for target,where,params in ((recent,'',(slot,limit)),(related,'AND topic=?',(slot,topic,limit))):
                    planned = db.execute(f"""SELECT features FROM ray_news_plans WHERE slot=? AND prepared IS NOT NULL
                               {where} ORDER BY prepared DESC LIMIT ?""",params)
                    target.extend([json.loads(r[0]) for r in planned][::-1])
                    del target[:-limit]
    # 直近の同題で採用した切り口と実際の文から拾った判断軸の両方を扱う。
    used = [r['angle'] for r in related if 'angle' in r]
    meanings = [i for r in related[-3:] for i in r.get('angles',())]
    forms = [r['form'] for r in recent if 'form' in r]
    actual = [r['opener'] for r in recent[-3:] if r.get('opener',-1) >= 0]
    habits = Counter(i for r in reversed(recent[-6:]) for i in r['habits'])
    avoid = tuple(i for i,_ in habits.most_common(4))
    words = Counter(w for r in reversed(related[-4:]) for w in r.get('words',()))
    evidence = tuple(d for r in related for d in r.get('anchors',()))
    ending = luna_phrasing.choose_marks([r['endings'] for r in recent],offset=seed)
    angle = _rank(len(ANGLES), used*2+meanings, seed)
    previous = Counter(i for i in reversed(meanings) if i != angle)
    choice = Choice(mode, attention, ending, angle,
                  _rank(len(FORMS), forms*2+actual, seed//7), avoid,
                  tuple(w for w,_ in words.most_common(16)), evidence, len(recent), len(related),
                  tuple(i for i,_ in previous.most_common(2)),
                  tuple(related[-1].get('words',())) if related else ())
    if supported:
        from ravora.ray_perspectives import rank
        rejected = ()
        if learn_failures:
            if owner is not None or not topic or slot is None:
                raise ValueError('NEWS_HISTORY_REQUIRED')
            # 採用順や話者履歴には入れない。同じ枠・題材の直近の計画だけで失敗が古くなる。
            if not empty:
                rejected = tuple(db.execute("""
                    SELECT f.fragment,f.lens FROM ray_news_failures f
                    JOIN (SELECT slot,draft FROM ray_news_plans WHERE slot=? AND topic=?
                          ORDER BY rowid DESC LIMIT ?) AS recent USING(slot,draft)
                    """, (slot,topic,limit)))
        choice = replace(choice, learn_failures=learn_failures)
        choice = replace(choice, focus=rank(supported, related, choice, seed, failures=rejected))
    return choice


def conversation_choice(db, *, owner=None, store=None):
    """予算台帳と口調のDBが別なら、枠の開始時に照合済みのDBだけを読む。"""
    history = getattr(store, 'news_history', None)
    if history is not None and owner is None:
        from ravora.ray_spoken_history import recent_broadcast
        try:
            with history.connect() as settings:
                settings.execute('PRAGMA busy_timeout=25')
                profile = _profile(settings)
            # 返信では同題の過去原稿を使わない。設定件数が揃い次第、走査を終える。
            aired = recent_broadcast(db, limit=profile[2])
            choice = choose(db, aired=aired, profile=profile)
        except (sqlite3.Error, OSError, ValueError, TypeError):
            logging.getLogger(__name__).warning('RAY_SHARED_PROFILE_UNAVAILABLE')
            return None
    elif available(db):
        choice = choose(db, owner=owner)
    else:
        return None
    return choice if choice.recent or choice.register != 'feminine' else None


def freeze(db, slot, draft, topic, *, empty=False, supported=(), learn_failures=False, aired=None):
    """原稿を開き直しても指示と課金済みの依頼キーが変わらないよう、送信前に一度選ぶ。"""
    if not db.in_transaction:
        raise ValueError('RAY_NEEDS_TRANSACTION')
    row = db.execute('SELECT topic,choice FROM ray_news_plans WHERE slot=? AND draft=?',
                     (slot,draft)).fetchone()
    if row:
        if row[0] != topic:
            raise ValueError('RAY_NEWS_TOPIC_CHANGED')
        return Choice.decode(row[1])
    choice = choose(db, topic=topic, slot=slot, seed=int(digest(draft)[:8],16), empty=empty,
                    supported=supported, learn_failures=learn_failures, aired=aired)
    db.execute('INSERT INTO ray_news_plans(slot,draft,topic,choice) VALUES(?,?,?,?)',
               (slot,draft,topic,choice.encode()))
    return choice


def article_key(article):
    return digest(article.topic_key or article.edition.title)


def plan_article(store, slot, article, *, draft=None, empty=False, perspective_judge=None, learn_failures=False):
    # 外部判定は書き込みロックの外。保存済みの計画を開く時に再送しない。
    supported = ()
    topic = article_key(article)
    draft = draft or digest(topic + ':' + article.source_revision)
    with store.connect() as db:
        if type(learn_failures) is not bool or (learn_failures and (
                perspective_judge is None or db.execute('PRAGMA user_version').fetchone()[0] < 42
                or getattr(store, 'readonly', False))):
            raise ValueError('NEWS_FAILURE_HISTORY_REQUIRED')
        if not available(db):
            if perspective_judge is not None:
                raise ValueError('NEWS_HISTORY_REQUIRED')
            return article
        if perspective_judge is not None:
            from ravora.article_reading import EditionHeld
            from ravora.ray_perspectives import match
            if not db.execute('SELECT 1 FROM ray_news_plans WHERE slot=? AND draft=?',
                              (slot,draft)).fetchone():
                supported = match(article, perspective_judge, learn_failures=learn_failures)
                if not supported:
                    raise EditionHeld(article)
        aired = None
        source = getattr(store, 'broadcast_source', None)
        if source is not None and not empty:
            from ravora.ray_spoken_history import recent_broadcast
            with source.connect() as shared:
                aired = recent_broadcast(shared)
        db.execute('BEGIN IMMEDIATE')
        choice = freeze(db, slot, draft, topic, empty=empty, supported=supported,
                        learn_failures=learn_failures, aired=aired)
        if perspective_judge is not None and not choice.focus:
            raise ValueError('NEWS_PLAN_MISSING_FOCUS')
    return replace(article, speech_plan=choice.encode())


def rejected(store, slot, article, item, reason, *, draft=None):
    """判定が完了した一節と問いだけを記録。再読や同一通知で重みを増やさない。"""
    choice = Choice.decode(article.speech_plan)
    if (not choice.learn_failures or item not in choice.focus or
            reason not in ('extract','writing','review','verification')):
        raise ValueError('INVALID_NEWS_FAILURE')
    topic = article_key(article)
    draft = draft or digest(topic + ':' + article.source_revision)
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        plan = db.execute("""SELECT choice, prepared FROM ray_news_plans
                           WHERE slot=? AND draft=? AND topic=?""", (slot,draft,topic)).fetchone()
        if not plan or plan[0] != article.speech_plan:
            raise ValueError('RAY_NEWS_PLAN_CHANGED')
        if plan[1] is not None:
            return
        db.execute("""INSERT INTO ray_news_failures(slot,draft,fragment,lens,reason) VALUES(?,?,?,?,?)
                    ON CONFLICT(slot,draft,fragment,lens) DO NOTHING""",
                   (slot,draft,item.fragment,item.axis,reason))


def prepared(store, slot, article, lines, *, draft=None):
    """放送前の採用稿。次回の準備だけで参照し、再生実績にはしない。"""
    if not article.speech_plan:
        return
    views = [l for l in lines if l.check.startswith('ja-news/view/ray-')]
    if not views:
        raise ValueError('RAY_VIEW_REQUIRED')
    topic = article_key(article)
    draft = draft or digest(topic + ':' + article.source_revision)
    choice = Choice.decode(article.speech_plan)
    features = describe(''.join(l.text for l in views), public_news=True,
                        choice=choice, anchors=[l.evidence_sha256 for l in views])
    encoded = json.dumps(features, ensure_ascii=False, sort_keys=True)
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute("""SELECT choice,features FROM ray_news_plans
                         WHERE slot=? AND draft=? AND topic=?""",(slot,draft,topic)).fetchone()
        if not row or row[0] != article.speech_plan or row[1] not in (None,encoded):
            raise ValueError('RAY_NEWS_PLAN_CHANGED')
        if choice.learn_failures and db.execute("""
            SELECT 1 FROM ray_news_failures WHERE slot=? AND draft=? AND fragment=? AND lens=?
            """, (slot,draft,features['fragment'],features['lens'])).fetchone():
            raise ValueError('REJECTED_NEWS_FOCUS')
        if row[1] is None:
            db.execute("""UPDATE ray_news_plans SET features=?,prepared=(
                SELECT coalesce(max(prepared),0)+1 FROM ray_news_plans WHERE slot=?)
                WHERE slot=? AND draft=?""", (encoded,slot,slot,draft))


def gemini_writer(ask, choice):
    """通常のGeminiの章構成・審査は維持し、見解の指示だけを変える。"""
    from ravora.luna_news import news_prompt
    def write(purpose, prompt, data, schema, tokens, temperature):
        if purpose == 'ja_deep_write' and data.get('chapter') == 'ray' and data.get('broadcast_jst'):
            passages = ''.join(s for d in data['sources'] for s in d['excerpts'].values())
            prompt = news_prompt(prompt) + choice.news(passages)
        return ask(purpose, prompt, data, schema, tokens, temperature)
    return write
