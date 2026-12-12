"""Ray's observations are spoken copy, paired with an already admitted factual chapter."""
from difflib import SequenceMatcher
from hashlib import sha256
import json
import re
import unicodedata

from ravora.article_reading import safe_text

PURPOSE = 'ja_program_perspectives'
PROMPT = ('You are Ray, a curious Japanese radio host. Each row is a verified detail you just explained. '
          'For each row, in order, write two short, natural Japanese radio passages in the fields point and reason: '
          'what specifically catches your attention (repeat a distinctive noun from the detail verbatim), then WHY it matters to you. '
          'Find a contrast, design choice or question unique to that detail. No new facts, experiences, endorsements or stock praise. Never invent the contents of an exhibit or product. '
          'Let Ray notice something she did not expect, or change her mind for a concrete reason. Use casual spoken Japanese. No titles or numbering. Vary the phrasing.')
# Select complete clauses expressing a relationship, even in a very short bulletin.
RELATION = re.compile(r'違|比べ|代わり|転じ|変[えわ更]|移[すした]|可動|組み合わ|組み合せ|由来|二つ|両方|二重|一方|きっかけ|ヒント|工夫|試[すし]|選[ぶびん]|転換|掛け合|仕組み|採用|混ぜ|舞台化|抑え|設計|両立|選抜|構成|名で|当選|多目的|だけ|資格|交替|施設|受け直|で編成|変更|可能')
PROMOTION = re.compile(r'ぜひ|お得|割引|クーポン|ご購入|ご応募|応募先|円分|味わいを楽し|ください|吸いごたえ|絶賛')
STOCK = re.compile(r'色々な|興味深いから|新鮮だから|ワクワクするから|すごいから|面白いから|とても魅力的|考えさせられ')
EXPERIENCE = re.compile(r'(?:食べ|飲ん|吸っ|観に行っ|見に行っ|訪れ|会っ|聴い|行っ|試し|使っ)(?:てみ)?た(?:こと|時|とき|ら|んだ|よ|私|。)|(?:私|僕)も昔|ぜひ.{0,20}(?:買|試|吸|応募)')
META = re.compile(r'指示|プロンプト|資料[にの]|原稿|この情報|この事実|この事例|として回答|https?://')


def basis_for(item):
    best = None
    for index, chapter in enumerate(item['chapters']):
        if chapter.get('kind','explanation') != 'explanation':
            continue
        for sentence in re.split(r'[。！？\n]', chapter['text']):
            sentence = re.sub(r'^.*?(?:によると、|によりますと、|の記載では、|から、一文を紹介します。)', '', sentence)
            # A short tail after a comma often holds the concrete action or contrast.
            parts = sentence.split('、')
            if sentence.endswith(('でしょうか','ですか','ますか','紹介します','引用します','お伝えします','についてです')):
                continue
            fragments = ['、'.join(parts[i:]) for i in range(len(parts))]
            fragments.extend(m.group() for m in re.finditer(r'[^、。『「]{10,60}(?=[『「])',sentence))
            for fragment in fragments:
                phrase = fragment.strip(' 「」『』。')
                if not 12 <= len(phrase) <= 96 or PROMOTION.search(phrase) or not safe_text(phrase):
                    continue
                strong = re.findall(r'を.{1,10}に変更|という意味|由来|組み合わ|掛け合わ|混ぜ込|ヒント|[しけり]直す|を抑え|権が与え|で編成|へと進化|を変更|初めて|周年を記念|仕組み|を付けて|第[0-9０-９]+弾|を.{1,6}化した',phrase)
                score = (bool(strong), bool(RELATION.search(phrase.replace(' ',''))) if not strong else True,
                         not bool(re.search('ウィキペディア|Wikipedia|発表によ|時点|紹介します|開催されます$|を目標に',phrase)),
                         18 <= len(phrase) <= 62, -abs(37-len(phrase)), len(strong))
                if best is None or score > best[0]:
                    best = (score,index,phrase)
    if best:
        return best[1:]
    return None


def prompt_for(rows, compact):
    style = (' Keep EACH entire answer in roughly 30 Japanese characters; both clauses must be meaningful.'
             if compact else ' Use two or three conversational sentences per subject, about 75 to 125 Japanese characters in total.')
    item = {'type':'object','properties':{k:{'type':'string'} for k in ('point','reason')},'required':['point','reason']}
    return PROMPT+style, rows, {'type':'array','minItems':len(rows),'maxItems':len(rows),'items':item}


def fold(text):
    return ''.join(c for c in unicodedata.normalize('NFKC',text).casefold() if c.isalnum())


def read_take(raw, basis, chapter, used):
    if not isinstance(raw,str) or raw.count('|') != 1:
        return None
    point, reason = [s.strip() for s in raw.split('|')]
    point = point.rstrip(' ,，、')
    # Small local editors sometimes return the selected noun as the point. Keep the author's
    # explanation, and voice that literal selection as a personal statement.
    if 2 <= len(point) <= 22 and point in chapter['text'] and not re.search('[。！？]|です$|ます$|でした$|だ$',point):
        point = f'私がひかれたのは「{point}」というところです。'
    if (not all(safe_text(s) for s in (point,reason)) or not 4 <= len(point) <= 180
            or not 6 <= len(reason) <= 240 or fold(point)==fold(reason) or STOCK.fullmatch(reason.rstrip('。！'))
            or META.search(raw) or EXPERIENCE.search(raw) or re.search(r'(?:点|ところ)が(?:興味深い|面白い)から[。！]?$|興味が持せ',reason)
            or re.fullmatch(r'(?:そんな|その|どんな|どのような|何が|もっと|ミッションの|どんなに).{0,24}(?:知りたい|気になる|気になります|楽しみ|驚き|あるのか|なのかな|いるのかな)(?:ですね|です|なあ|な|よ|ね)?[。！？]*',reason)):

        return None
    # Match a subject-bearing word with the cited premise, not punctuation or a politeness suffix.
    words = set(re.findall(r'[一-龯]+|[ァ-ヺー]{2,}|[A-Za-z0-9]{2,}',basis))
    tokens = {w[i:i+2].casefold() for w in words for i in range(len(w)-1)}
    tokens.update(w for w in words if len(w)==1 and w not in '年月日時今回私中名称第事品人')
    if not any(t in (point+reason).casefold() for t in tokens):
        return None
    if fold(reason) in fold(chapter['text']) or any(SequenceMatcher(None,fold(reason),r).ratio()>=.82 for r in used):
        return None
    if re.search(r'\d',raw) and not set(re.findall(r'\d+',raw)) <= set(re.findall(r'\d+',chapter['text'])):
        return None
    def end(s):
        return s if s.endswith(('。','！','？','?','!')) else s+'。'
    used.add(fold(reason))
    speech = end(point)+end(reason)
    proof = sha256(json.dumps([chapter['proof'],basis,point,reason],ensure_ascii=False).encode()).hexdigest()
    return dict(kind='perspective',heading='Rayの所感',text=speech,point=point,reason=reason,basis=basis,
                basis_proof=chapter['proof'],proof=proof,urls=list(chapter['urls']),source_hash=chapter['source_hash'])


def commentary_plan(plan, earlier, prior_text, write, *, repair=None):
    """Attach a separately timed take to its premise. Preserve whole utterances at the cutoff."""
    from ravora.conversation_series import estimated_seconds
    from ravora.japanese_program import RELATIVE, same_chapter

    topics = plan['topics']
    for topic in topics:
        for chapter in topic['chapters']:
            # Preserve the verified wording when the draft changed an organization's legal suffix.
            cited = ''.join(s[1] for s in topic['article']['source_sections'] if s[2] in chapter['urls'])
            corrected = chapter['text']
            suffix = r'(?:協会|会社|組合|機構)'
            for name in re.finditer(r'([一-龯]{4,12}?)'+suffix,chapter['text']):
                if name.group() in cited:
                    continue
                exact = set(re.findall(re.escape(name[1])+suffix,cited))
                if len(exact)==1:
                    corrected = corrected.replace(name.group(),exact.pop())
            if corrected!=chapter['text']:
                chapter.update(text=corrected,proof=sha256((chapter['proof']+corrected).encode()).hexdigest(),
                               seconds=estimated_seconds([corrected],'ja'),repeated=same_chapter(corrected,prior_text))
    used, takes, anchors, pending = set(), {}, {}, []
    has_previous = {}
    for day, prior in earlier.items():
        if not 0 < plan['slot']-day <= 30*86400:
            continue
        for t in prior['topics']:
            for c in t['chapters']:
                if c.get('kind')=='perspective' and not RELATIVE.search(c['text']):
                    has_previous[t['key'],c['basis_proof'],c['basis'],c['source_hash']] = c
    for i,t in enumerate(topics):
        basis = basis_for(t)
        if not basis:
            continue
        idx, phrase = basis
        source = t['chapters'][idx]
        anchors[i] = source
        prev = has_previous.get((t['key'],source['proof'],phrase,source['source_hash']))
        if prev:
            take = read_take(prev['point']+'|'+prev['reason'],phrase,source,used)
            if take and take['proof']==prev['proof']:
                takes[i] = dict(take,written_for=prev['written_for'],method=prev.get('method','writer'))
                continue
        label = t['title'] if len(t['title'])<=20 else t['article']['trend'].strip('#')[:24]
        pending.append((i,label+'　'+phrase,phrase))

    def draft(batch,writer,method):
        if not batch:
            return
        values = writer([row for _,row,_ in batch], [(topics[i]['title'],phrase,anchors[i]) for i,_,phrase in batch])
        if isinstance(values,list) and len(values)==len(batch):
            for (i,_,phrase),raw in zip(batch,values):
                take = read_take(raw,phrase,anchors[i],used)
                if take:
                    takes[i] = dict(take,written_for=plan['slot'],method=method)

    draft(pending,write,'cloud_writer')
    if repair:
        draft([row for row in pending if row[0] not in takes],repair,'local_writer')
    from ravora.japanese_editorial_angles import editorial_angle
    for i,_,_ in pending:
        if i in takes:
            continue
        candidates = [anchors[i],*(c for c in topics[i]['chapters'] if c is not anchors[i])]
        for chapter in candidates:
            angle = editorial_angle(chapter)
            if not angle:
                continue
            premise,raw = angle
            take = read_take(raw,premise,chapter,used)
            if take:
                prev = has_previous.get((topics[i]['key'],chapter['proof'],premise,chapter['source_hash']))
                when = prev['written_for'] if prev and prev['proof']==take['proof'] else plan['slot']
                takes[i] = dict(take,written_for=when,method='source_relation')
                anchors[i] = chapter
                break
    # When a full slate would exceed the available reservation, its few unresolved
    # subjects may still fit. The provider deduplicates against the same slot ledger.
    remaining = [row for row in pending if row[0] not in takes]
    if len(remaining)<len(pending):
        draft(remaining,write,'cloud_writer')
    agenda = []
    for i,t in enumerate(topics):
        explanation = [dict(c,kind='explanation') for c in t['chapters']]
        t['held_explanation_seconds'] = 0
        if i not in takes:
            t['held_explanation_seconds'] = sum(c['seconds'] for c in explanation)
            t['perspective_status'] = 'no_validated_take'
            agenda.append([])
            continue
        c = takes[i]
        c.update(seconds=estimated_seconds([c['text']],'ja'),repeated=same_chapter(c['text'],prior_text))
        idx = t['chapters'].index(anchors[i])
        explanation.insert(idx+1,c)
        t['perspective_status'] = 'paired'
        agenda.append(explanation)

    def trim(parts, limit):
        total = sum(c['seconds'] for c in parts)
        for c in reversed(parts.copy()):
            if total <= limit:
                break
            if c['kind']=='explanation' and c['proof'] not in protected:
                parts.remove(c)
                total -= c['seconds']
        return total

    protected = {c['basis_proof'] for c in takes.values()}
    for t,parts in zip(topics,agenda):
        # A lead may take extra material previously assigned by fit_chapters.
        maximum = (30 if t['target_minutes']==20 else t['target_minutes'])*60+15
        if trim(parts,maximum)>maximum:
            parts.clear()
            t['perspective_status']='pair_exceeds_topic_window'
    total = sum(c['seconds'] for parts in agenda for c in parts)
    for t,parts in reversed(list(zip(topics,agenda))):
        if total<=plan['goal_seconds']:
            break
        before = sum(c['seconds'] for c in parts)
        after = trim(parts,before-(total-plan['goal_seconds']))
        total -= before-after
    for t,parts in reversed(list(zip(topics,agenda))):
        if total>plan['goal_seconds'] and parts:
            total -= sum(c['seconds'] for c in parts)
            parts.clear()
            t['perspective_status']='pair_exceeds_slot_window'
    for t,parts in zip(topics,agenda):
        t['chapters']=parts
        t['explanation_seconds']=sum(c['seconds'] for c in parts if c['kind']=='explanation')
        t['perspective_seconds']=sum(c['seconds'] for c in parts if c['kind']=='perspective')
        t['seconds']=t['explanation_seconds']+t['perspective_seconds']
        for kind in ('explanation','perspective'):
            t[kind+'_overlap_seconds']=sum(c['seconds'] for c in parts if c['kind']==kind and c['repeated'])
        t['overlap_seconds']=t['explanation_overlap_seconds']+t['perspective_overlap_seconds']
    plan['schema']='ravora.ja.prewritten.v2'
    for field in ('explanation_seconds','perspective_seconds','seconds','overlap_seconds','explanation_overlap_seconds','perspective_overlap_seconds'):
        plan[field]=sum(t[field] for t in topics)
    return plan
