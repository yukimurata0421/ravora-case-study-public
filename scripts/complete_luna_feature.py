"""開発比較専用。同じ原稿に足りない一章を追加し、通し読みから再確認する。"""
from dataclasses import dataclass, replace
from hashlib import sha256
from itertools import groupby
import re

from ravora import japanese_news_desk as desk, luna_brief as brief, ray_perspectives as rp
from ravora.article_reading import EditionHeld, Line
from ravora.conversation_series import estimated_seconds
from ravora.japanese_news_edit import revise
from ravora.japanese_news_evidence import ALLOCATION, broadcast_at, elapsed_preview
from ravora.japanese_news_radio import restrained
from ravora.luna_news import delivery
from ravora.news_angles_ja import LENSES
from ravora.news_policy import checked_chapters
from ravora.ray_speech import Choice

# 公開資料、当該稿の構成、審査済みの各行だけから組み立てる。再取得や原稿全体の再送はしない。
@dataclass(frozen=True)
class Section:
    article: object
    role: str
    kept: tuple
    sources: tuple
    focus: rp.Focus
    removed: frozenset


def prepare(article, allocation, sequence, audit, supported, *, attempted, related, failed, seed):
    """同じ資料版で確定した通し読みが対象。冒頭不合格、複数章欠落、候補枯渇は保留。"""
    stamp = broadcast_at(article)
    if (not stamp or not article.planned_minutes or ALLOCATION not in article.retrieval
            or desk.grave(article) or restrained(article)
            or sequence.get('broadcast_jst') != stamp or not audit or audit.get('lead_ok') is not True):
        return None
    if article.trend_observation and len(article.source_sections) > 1:
        main, *others = article.source_sections
        reference = (main, article.edition.date)
        dates = dict(article.source_dates)
        if any(row[2] not in dates or not desk.confirmed_trend_source(
                reference, (row, dates[row[2]]), article.event_checks) for row in others):
            return None
    choice = Choice.decode(article.speech_plan)
    if not choice.learn_failures:
        return None
    _, refs = desk.numbered_sources(desk.deep_sources(article))
    raw = sequence['lines']
    if not raw or raw[0]['part'] != 'what-0' or not isinstance(audit.get('omit'), list):
        return None
    if any(type(i) is not int or not 0 <= i < len(raw) for i in audit['omit']):
        return None
    omit = set(audit['omit'])
    for i, row in enumerate(raw):
        tag = audit['audit'].get(f'id{i}')
        if (row['id'] != i or not re.fullmatch(r'(?:what|background|views|impact|ray)-\d+',row['part'])
                or not desk.safe_text(row['speech'])):
            return None
        labels = brief._KEEP[1:] if row['part'].startswith('ray-') else brief._KEEP[:1]
        if tag not in labels or elapsed_preview(row['speech'], stamp):
            omit.add(i)
    ray = {r['id'] for r in raw if r['part'].startswith('ray-')}
    if ray & omit or len(ray)<2:
        omit.update(ray)
    if 0 in omit:
        return None
    retained, used = [], set()
    for row in raw:
        if row['id'] in omit:
            continue
        # 位置を決められない転載は保留し、別媒体で穴埋めしない。
        ids = [k for k,(doc,text) in refs.items() if row['anchor']==text
               and row['publishers']==[article.source_sections[int(doc)][3]]]
        if len(ids)!=1:
            return None
        key, = ids
        source, text = refs[key]
        url = article.source_sections[int(source)][2]
        digest = sha256((url+'\n'+text).encode()).hexdigest()
        kind = 'view' if row['part'].startswith('ray-') else 'report'
        if kind=='view' and row['speech'].endswith(('？','?')):
            return None
        line = Line('discussion',0,row['speech'],url,article.edition.title,
                    desk.desk_check(kind,row['part']),digest,article.expires)
        used.add(key)
        retained.append((row['part'].split('-')[0],line))
    roles = {name for name,_ in retained}
    if 'what' not in roles or len(roles) < 2:
        return None
    kept = tuple(tuple(line for _,line in group) for _,group in groupby(retained,key=lambda p:p[0]))
    if len(kept)!=len(roles):
        return None
    forbidden = set(allocation['omit'] + allocation['conflicts'])
    if used & forbidden:
        return None
    blocked = used | forbidden | set(allocation['what'])
    # 重複を理由に外れた文は再掲しない。同じ取材箇所に別の事実がある場合だけ再検討。
    # 主体や数値の誤り、根拠不足を指摘された箇所は、この原稿では再使用しない。
    rejected = {raw[i]['anchor'] for i in omit if audit['audit'].get(f'id{i}') != '重複'}
    blocked.update(k for k,(_,text) in refs.items() if text in rejected)
    if 'ray' in roles:
        if roles != {'what','ray'}:
            return None
        role = 'background'
        try:
            focus = choice.for_anchors([l.evidence_sha256 for n,l in retained if n=='ray'])
        except ValueError:
            return None
        if focus.key in forbidden or focus.key not in allocation['ray']:
            return None
        keys = tuple(dict.fromkeys(k for name in ('background','impact','views','extra')
                    for k in allocation[name] if k in refs and k not in blocked))[:8]
        if len(keys)<2:
            return None
    else:
        role = 'ray'
        used_pairs = set(attempted) | set(failed)
        available = [(item,score) for item,score in supported
                     if item.focus.key in allocation['ray'] and item.focus.key not in blocked
                     and (item.focus.fragment,item.focus.axis) not in used_pairs and score>=rp.MIN_SUPPORT]
        ordered = rp.rank(available, related, choice, seed, failures=failed)
        if not ordered:
            return None
        focus, keys = ordered[0], (ordered[0].key,)
    if not any(item.focus==focus and score>=rp.MIN_SUPPORT for item,score in supported):
        return None
    focus.resolve(article,*refs[focus.key])
    chosen = replace(choice, focus=(focus,))
    updated = replace(article,speech_plan=chosen.encode())
    return Section(updated,role,kept,keys,focus,
                   frozenset(raw[i]['speech'] for i in omit))


_FACTS = (
    '補うのは冒頭と考察をつなぐ経緯だけ。すでに決まった結果、割り振られた番号、日程は繰り返さない。'
    '誰が、希望をどう話し、どんな動作や工夫をしたか。初めて聞く人に、場面が目に浮かぶように。'
    '同じ場面の別人の話を混ぜない。冗談と実際の行動、希望と確定した内容を区別。'
    '資料番号の違う具体的な事実を二つか三つ、各一文で。話者が曖昧な引用は避ける。'
)
_VIEW = (
    '今回の聞き手には話題の予備知識がありません。最初に誰の何をどう見るかが分かるように。'
    '理由は一文目の言い換えを避け、その行動がないと何を見逃すか一つ具体的に話す。'
    '難しい言葉を言い換え、発言者を補わず、これからの出来事を既に見たように言わない。'
    '理由だけで十分伝わればswitchは空文字。言い切りの「だ」を避け、自然な女性語か敬体で。'
)


def new_chapter(plan, ask):
    """残した行と同じ出典・削除行は再掲せず、既存の章の生成・審査を一度だけ通す。"""
    article, target = plan.article, plan.role
    _, refs = desk.numbered_sources(desk.deep_sources(article))
    choice = Choice.decode(article.speech_plan)
    stamp = broadcast_at(article)
    previous = [dict(chapter=c[0].check.split('/')[-1].split('-')[0],
                     speech=''.join(l.text for l in c))for c in plan.kept]
    prior = {line.text for chapter in plan.kept for line in chapter}
    seen = [desk.signature(s) for s in prior]
    def duplicate(text):
        return (text in prior or text in plan.removed or
                any(desk.equivalent(desk.signature(text), sig) for sig in seen))

    # 生成しない章はローカルで固定。既に承認された原文番号だけを今回の割当表に残す。
    first = next(k for k,(doc,text) in refs.items()
                 if sha256((article.source_sections[int(doc)][2]+'\n'+text).encode()).hexdigest()
                 ==plan.kept[0][0].evidence_sha256)
    fixed = dict(what=[first],ray=[plan.focus.key],background=[],views=[],impact=[],extra=[],conflicts=[])
    fixed[target] = list(plan.sources)
    fixed['omit'] = sorted(set(refs)-{first,plan.focus.key,*plan.sources})
    def request(stage,prompt,data,schema,tokens,temp):
        if stage=='ja_deep_plan':
            return fixed
        if stage=='ja_deep_write':
            if data['chapter'] != target:
                return None
            docs = []
            for doc in data['sources']:
                picked = {k:text for k,text in doc['excerpts'].items() if k in plan.sources}
                if picked:
                    docs.append(dict(doc,excerpts=picked))
            if set(brief._entries(docs))!=set(plan.sources):
                raise EditionHeld(article)
            inputs = dict(data,broadcast_jst=stamp,sources=docs,earlier=previous)
            def request_new(purpose,text,*args):
                return ask(purpose,text+(_VIEW if target=='ray' else _FACTS),*args)
            if target=='ray':
                return brief._opinion(request_new,inputs,tokens,temp,choice=choice,article=article)
            facts = brief._facts(request_new,inputs,tokens,temp)
            rows = [row for row in (facts or {}).get('lines',()) if row and not duplicate(row['speech'])]
            return brief._draft(rows)
        if stage!='ja_deep_review':
            raise ValueError('UNEXPECTED_SECTION_STAGE')
        if any(duplicate(row['speech']) for row in data['lines']):
            return None
        details = dict(data,broadcast_jst=stamp,earlier=previous)
        if target=='ray':
            details['question'] = LENSES[plan.focus.axis].question
        return brief._review(ask,details,tokens,temp,structured=True)
    pieces = list(desk.draft_chapters(article,request))
    if len(pieces)!=1 or len(pieces[0])<2:
        raise EditionHeld(article)
    chapter, = pieces
    if any(not l.check.split('/')[-1].startswith(target+'-') for l in chapter):
        raise EditionHeld(article)
    return chapter


def complete(plan, ask, judge):
    """一章の追加後は全文を再審査。未確定・不採用で再生成しない。"""
    article = plan.article
    sources, refs = desk.numbered_sources(desk.deep_sources(article))
    added = new_chapter(plan, ask)
    chapters = list(plan.kept)
    if plan.role=='ray':
        chapters.append(added)
    else:
        chapters.insert(1,added)
    duration = estimated_seconds([l.text for c in chapters for l in c if '/report/' in l.check], 'ja')
    if duration > desk.DEEP_SPOKEN - desk.RAY_RESERVE:
        raise EditionHeld(article)
    def sequence(stage,prompt,data,schema,tokens,temp):
        return brief._sequence(ask,prompt,data,schema,tokens,temp,sources)
    checked = desk.check_sequence(article,chapters,refs,sequence)
    material = revise(article,checked)
    script = brief.finish_feature(article,material)
    checked = list(checked_chapters(article,delivery(article,checked_chapters(article,script))))
    lines = [l for c in checked for l in c]
    roles = {l.check.split('/')[-1].split('-')[0]for l in lines}
    if (len(checked)<3 or not {'what', 'ray', plan.role} <= roles
            or not any(l.check=='ja-news/report/what-0' for l in lines)
            or sum(l.check.startswith('ja-news/view/ray-')for l in lines)<2
            or any(l.text in plan.removed for l in lines)
            or not rp.review(article,lines,judge)):
        raise EditionHeld(article)
    return lines
