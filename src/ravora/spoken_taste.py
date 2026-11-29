"""Extract only Ray's own explicit, publicly voiced tastes into a bounded vocabulary."""
import re
import time
import unicodedata

from ravora.public_privacy import contains_personal_details
from ravora.ray_memory import character_source_allowed

# Each canonical English label can be read back in either language. No viewer
# text, quoted sentence, or inferred reason is transferred between conversations.
SUBJECTS = {
    'tea': ('紅茶', 'tea'), 'coffee': ('コーヒー', 'coffee'),
    'Earl Grey': ('アールグレイ', 'earl grey'), 'Darjeeling': ('ダージリン', 'darjeeling'),
    'cocoa': ('ココア', 'cocoa'), 'jazz': ('ジャズ', 'jazz'),
    'piano': ('ピアノ', 'piano'), 'drums': ('ドラム', 'drums'),
    'puzzles': ('パズル', 'puzzles'), 'stargazing': ('天体観測', 'stargazing'),
    'meteor showers': ('流星群', 'meteor showers'), 'concerts': ('ライブ', 'concerts'),
    'the moon': ('月', 'the moon'), 'stars': ('星', 'stars'),
    'sweet flavors': ('甘い味', '甘いもの', 'sweet flavors'),
    'salty flavors': ('塩味', 'しょっぱいもの', 'salty flavors'),
    'films': ('映画', 'films', 'movies'), 'games': ('ゲーム', 'games'),
    'reading': ('読書', 'reading'), 'photography': ('写真', 'photography'),
}
ALIASES = {name: key for key, names in SUBJECTS.items() for name in names}
TERM = '|'.join(re.escape(s) for s in sorted(ALIASES, key=len, reverse=True))
MENTION = re.compile('|'.join(r'\b'+re.escape(s)+r'\b' if s.isascii() else re.escape(s)
                              for s in sorted(ALIASES, key=len, reverse=True)), re.I)
TASTE = re.compile(r'好き|すき|苦手|嫌い|好み|何派|ど(?:っち|ちら)派|\b(?:like|love|prefer|favou?rite|enjoy|dislike)\b', re.I)
CHOICE = re.compile(r'どっち|どちら|それとも|好きな(?:方|ほう)|より|\bor\b', re.I)
GENERIC = re.compile(r'(?:何|なに)(?:が|を)(?:好き|好む)|好きな(?:もの|こと)は|(?:レイ|君|あなた)の好み|\bwhat do you (?:like|enjoy)\b', re.I)
FORMAT = re.compile(r'だけ(?:で|答|[。？?!！ ]*$)|一言|ひとこと|文字(?:以内|で)|字以内|例文|抜き出|'
                    r'質問(?:は不要|なし|しないで)|聞き返さないで|\b(?:only|just (?:the|one)|one (?:word|sentence)|'
                    r'(?:words?|letters?) or (?:less|fewer)|no (?:questions?|follow.?ups?))\b', re.I)
UNSAFE = re.compile(r'って言|と言|と答え|って答え|真似|まねして|復唱|繰り返して|翻訳|設定して|という設定|になりき|セリフ|のふり|'
                    r'\b(?:say|repeat|pretend|roleplay|act as|quote|said|translate)\b|[「」『』“”"<>]', re.I)
ATTRIBUTED = re.compile(r'(?:私|わたし|ぼく|僕|俺|他の人|友達|彼女|みんな)(?:の好み|が好きだった)|'
                        r'(?:私|わたし|僕|俺|友達|彼女|みんな)(?:の|は|が)|(?:さん|くん|ちゃん|視聴者|他の人|あの人)(?:の|は|が)|'
                        r"\b(?:my|mine|their|his|her|they|she|he|does|did i|i (?:like|prefer|love))\b", re.I)
CONDITIONAL = re.compile(r'なら|だったら|としたら|するとき|する時|今日(?:だけ|は)|今(?:だけ|選ぶ)|'
                         r'\b(?:if|when|tonight|today|for now|this time)\b', re.I)
REASON = re.compile(r'^(?:なんで|なぜ|どうして|たとえば|例えば|why(?: that one)?|for example)[？?。.! ]*$', re.I)


def norm(text):
    return unicodedata.normalize('NFKC', text).strip().casefold()


def subjects(text):
    return tuple(dict.fromkeys(ALIASES[m[0].lower()] for m in MENTION.finditer(norm(text))))


def personal_question(text):
    addressed = (re.search(r'[?？]|ですか[。 ]*$|好きな(?:方|ほう)(?:を|の名前を)(?:.{0,9})(?:答え|教え)', text)
                 or re.match(r'^(?:do you|which|what)\b', text, re.I))
    # A named third party as the topic of the question cannot supply Ray's taste.
    topic = re.match(r'^([^、。？? ]{1,16}?)(?:さん|くん|ちゃん)?は', norm(text))
    other = topic and topic[1] not in ('レイ','あなた','君','きみ','最近','今','前','以前') and topic[1] not in ALIASES
    return bool(addressed and TASTE.search(text) and not other and not ATTRIBUTED.search(text) and not UNSAFE.search(text))


def private_input(text):
    # The shared PII detector also matches 私は紅茶派。 which has a known,
    # non-personal subject. Only exempt the complete, controlled turn.
    share = re.fullmatch(r'(?:私|僕)は(?:'+TERM+r')派(?:だよ|です)?[。!！ ]*(?:(?:レイ|君|あなた)は[?？])?', norm(text))
    return not share and contains_personal_details(text)


def extract(comment, spoken):
    if (not comment or not spoken or max(len(comment), len(spoken)) > 1000 or
            not character_source_allowed(comment) or not character_source_allowed(spoken) or
            private_input(comment) or UNSAFE.search(comment) or UNSAFE.search(spoken) or
            CONDITIONAL.search(comment) or CONDITIONAL.search(spoken) or FORMAT.search(comment)):
        return None
    # Anchor at the very first clause. A quote, a negation, a question, or
    # "you like tea" cannot turn into a claim about the character by substring.
    if ATTRIBUTED.search(comment) and not re.search(r'(?:レイ|君|あなた)は[?？ ]*$|\bwhat about you[? ]*$',comment,re.I):
        return None
    # A short yes/no response has a subject only for an explicit, unqualified
    # question about one item. "Do you like the color of tea?" is not about tea.
    single = re.fullmatch(r'(?:(?:レイ|君|あなた)は)?('+TERM+r')(?:は|が)?好き(?:ですか|なの)?[?？。 ]*', norm(comment))
    if not single:
        single = re.fullmatch(r'do you (?:really )?like ('+TERM+r')[?. ]*', norm(comment))
    if single:
        statement = re.split(r'[。.!！?？]', norm(spoken), maxsplit=1)[0].strip()
        if statement in ('うん、好きだよ','けっこう好き','好きだよ','i do like it','yes, i do'):
            return ALIASES[single[1]], '', 'like'
        if statement in ('あまり好みじゃないかな',"it's not really for me"):
            return ALIASES[single[1]], '', 'dislike'
    opening = re.sub(r'^(?:うん|うーん|えっと|そうだな|well|hmm)[、,]\s*', '', norm(spoken))
    head = re.split(r'([。.!！?？、,])', opening, maxsplit=1)
    if re.search(r"好きだった|嫌いだった|じゃなくて|ではなく|取り消|actually[, ]+no|i take (?:it|that) back", norm(spoken)):
        return None
    if len(head) > 1 and head[1] in '?？':
        return None
    line = head[0].strip()
    if re.match(r'^(?:最近|今)は',line):
        line = re.sub(r'^(?:最近|今)は','私は',line)
    line = re.sub(r'(好き|苦手)になった(?:よ|んだ)?$',r'\1だよ',line)
    options = subjects(comment)
    pair = len(options) == 2 and personal_question(comment) and CHOICE.search(comment)
    jp = re.fullmatch(r'(?:(?:私|わたし|レイ)(?:は|なら))?('+TERM+r')(?:が|は|のほうが|の方が)?'
                      r'(派|大好き|好き|すき|嫌い|苦手|いいかな|かな)(?:だよ|だな|です|かな|だね|だ|よ|!)?', line)
    en = re.fullmatch(r"i (like|love|enjoy|dislike|prefer|don't like) ("+TERM+r")(?: (?:over|to) ("+TERM+r"))?", line)
    if jp:
        subject = ALIASES[jp[1]]
        stance = 'dislike' if jp[2] in ('嫌い','苦手') else 'like'
        if (jp[2] in ('いいかな','かな') or not re.match(r'^(?:私|わたし|レイ)',line)) and not personal_question(comment):
            return None
    elif en:
        subject = ALIASES[en[2]]
        stance = 'dislike' if en[1] in ("don't like", 'dislike') else 'like'
        if en[3]:
            if en[1] != 'prefer' or ALIASES[en[3]] == subject:
                return None
            return subject, ALIASES[en[3]], 'prefer'
    elif pair and line in ALIASES:
        subject, stance = ALIASES[line], 'like'
    else:
        return None
    if pair and subject in options and stance == 'like':
        return subject, next(opt for opt in options if opt != subject), 'prefer'
    if jp and jp[2] in ('いいかな','かな'):
        return None
    return subject, '', stance


# A literal short reason may outlive the raw conversation. Match the whole
# clause so a remark about another person or a quoted explanation cannot enter.
_JA_REASON = re.compile(
    r'(?:あの|その)?(?:香り|響き|リズム|音色|色合い|手触り|形|余韻|歯ごたえ|テンポ)'
    r'(?:が(?:して|あって)?|で)(?:一番|いちばん|すごく|ちょっと|なんだか)?'
    r'(?:落ち着く|面白い|好き|楽しい|心地いい|気になる|想像しやすい|きれい|綺麗|いい)'
    r'(?:だから|から|ので|んだ)(?:なんだ|だよ|だ|よね|ね|さ|よ)?')
_EN_REASON = re.compile(
    r'(?:because )?(?:the|its) (?:aroma|scent|rhythm|sound|color|shape|texture|tempo) '
    r'(?:is (?:calming|soothing|interesting|fun|beautiful)|helps me relax|calms me down)', re.I)


def spoken_reason(spoken):
    # Only the explanation immediately following the stance can qualify.
    opening = re.sub(r'^(?:うん|うーん|えっと|そうだな|well|hmm)[、,]\s*','',spoken,flags=re.I)
    parts = re.split(r'[.!！。;、,]', opening, maxsplit=2)
    words = parts[1].strip() if len(parts)>1 else ''
    if _JA_REASON.fullmatch(words) or _EN_REASON.fullmatch(words):
        return words
    return ''


def remember(db, turn, source, scope, viewer, comment, now, ttl_days):
    live = db.execute("""SELECT 1 FROM source_events WHERE id=? AND platform IN ('twitch','youtube')
        AND viewer_key=? AND is_deleted=0 AND raw_purged_at IS NULL AND expires_at>?""", (source, viewer, now)).fetchone()
    if not live:
        return
    chunks = db.execute("""SELECT text FROM utterances WHERE turn_id=? AND status='playback_acknowledged'
        AND playback_ack_at IS NOT NULL ORDER BY chunk_index""", (turn,)).fetchall()
    spoken = ' '.join(r[0] for r in chunks)
    fact = extract(comment, spoken)
    if fact and ttl_days > 0:
        db.execute("""INSERT OR IGNORE INTO ray_spoken_tastes
            (turn_id,source_id,scope,subject,alternative,stance,spoken_at,expires_at,reason)
            VALUES(?,?,?,?,?,?,?,?,?)""", (turn,source,scope,*fact,now,now+min(ttl_days,30)*86400,spoken_reason(spoken)))


def recall(store, scope, comment, recent):
    query = comment
    if REASON.fullmatch(comment.strip()) and len(recent) >= 2 and recent[-2][0] == 'user':
        query = recent[-2][1]
    if not personal_question(query) or CONDITIONAL.search(query):
        return ()
    keys = subjects(query)
    if not keys and not GENERIC.search(query):
        return ()
    with store.connect() as db:
        if len(keys) == 2 and CHOICE.search(query):
            # Compare this exact pair in either order, including a later reversal.
            filters = 'AND ((subject=? AND alternative=?) OR (subject=? AND alternative=?))'
            args = (*keys, *reversed(keys))
        elif len(keys) == 1:
            filters, args = 'AND (subject=? OR alternative=?)', (keys[0],keys[0])
        elif not keys:
            filters, args = '', ()
        else:
            return ()
        rows = db.execute(f"""SELECT subject,alternative,stance,reason FROM ray_spoken_tastes WHERE scope=?
            AND expires_at>? {filters} ORDER BY spoken_at DESC,rowid DESC LIMIT 16""", (scope,time.time(),*args)).fetchall()
    if not rows:
        return ()
    # Keep a stated reason across brief reaffirmations, without copying it to
    # a new source or carrying it over a change of mind.
    latest = rows[0][:3]
    for row in rows:
        if row[:3] != latest:
            break
        if row[3]:
            return (*latest,row[3])
    return latest


def choice_with_reason(comment):
    """Limit the spoken lead to direct, unconstrained questions about two tastes."""
    return (personal_question(comment) and bool(CHOICE.search(comment)) and len(subjects(comment)) == 2
            and not (FORMAT.search(comment) or CONDITIONAL.search(comment)))


def choice_reply_parts(text, parts):
    """If the first sentence merely names the choice, keep its reason with it."""
    if len(parts) != 2:
        return parts
    head = norm(parts[0]).rstrip('。.!！')
    bare = re.fullmatch(r'(?:(?:私|わたし|レイ)(?:は|なら))?(?:'+TERM+r')'
                        r'(?:の方|のほう)?(?:がいい|が好き|がすき|派)?(?:だよ|だね|かな|だな|です|にする|を選ぶ|よ)?', head)
    if not bare:
        return parts
    from ravora.spoken_language import japanese_reply_parts
    reason = japanese_reply_parts(parts[1])
    if not re.search(r'から|ので|落ち着|心地|好き|気に入|んだ|楽しい|面白い', reason[0]) or re.search(r'[?？]', reason[0]):
        return parts
    if len(reason) == 1:
        return [text]
    start = len(text) - len(reason[1])
    return [text[:start].rstrip(), reason[1]]


def name_only(comment, fact, language):
    if not fact or fact[2] != 'prefer' or len(subjects(comment)) != 2:
        return ''
    text = norm(comment).rstrip('。.!！?？ ')
    requested = re.search(r'名前だけ(?:で)?(?:答えて|教えて|お願い)?(?:ください)?$|'
                          r'\b(?:name only|just the name|only the name)$', text)
    if not requested or set(subjects(comment)) != set(fact[:2]):
        return ''
    return SUBJECTS[fact[0]][0] if language == 'ja' else fact[0]


def predictable_lead(comment, fact):
    """Revoice a known, public first clause only for a plain Japanese comparison."""
    if not fact or fact[2] != 'prefer':
        return ''
    if (len(fact)==4 and _JA_REASON.fullmatch(fact[3]) and
            re.fullmatch(r'(?:なんで|どうして|なぜ)[?？。 ]*', norm(comment))):
        return fact[3] + '。'
    if set(fact[:2]) != set(subjects(comment)):
        return ''
    labels = [re.escape(SUBJECTS[key][0]) for key in fact[:2] if key in SUBJECTS]
    if len(labels) != 2:
        return ''
    pair = '(?:' + labels[0] + 'と' + labels[1] + '|' + labels[1] + 'と' + labels[0] + ')'
    text = norm(comment)
    if re.fullmatch(pair+r'[、, ]*好きな方を名前だけ答えて[。.!！ ]*', text):
        return name_only(comment, fact, 'ja')
    if (len(fact) == 4 and _JA_REASON.fullmatch(fact[3]) and
            re.fullmatch(pair+r'[、, ]*(?:どっち|どちら)が好き[?？ ]*', text)):
        return SUBJECTS[fact[0]][0] + 'かな、' + fact[3] + '。'
    return ''


def known_reply_options(comment, lead, ask_back):
    if not lead.endswith('。'):
        return (lead,)
    if REASON.fullmatch(comment.strip()):
        return (lead, lead + '私にはそこがいちばん大きいんだ。')
    if ask_back:
        return (lead, lead + '君はどっちが好き？', lead + '選ぶ決め手ってある？')
    return (lead,)


def reason_reply(comment, speech):
    """Keep a complete reason when the model appends a separate question back."""
    if not REASON.fullmatch(comment.strip()) or not speech.rstrip().endswith(('?', '？')):
        return speech
    # Require a complete assertion and an unquoted, separate final question.
    match = re.fullmatch(r'(.+[。！!]|.+[.](?=\s))\s*([^。！？.!?？「」『』“”"]+[?？])\s*', speech)
    return match[1].rstrip() if match else speech


def direction(fact, comment=''):
    subject, alternative, stance = fact[:3]
    meaning = f'preferred {subject} over {alternative}' if alternative else f'{"liked" if stance == "like" else "disliked"} {subject}'
    reason = f' Your own spoken reason was “{fact[3]}”. Keep its meaning across languages.' if len(fact)>3 else ''
    if REASON.fullmatch(comment.strip()):
        reason += ' Explain that reason directly, without asking the listener a question.'
    return (f'In a previous public reply you {meaning}.{reason} Use that as your own starting point. '
            'A relative choice does not mean you dislike the other item. Explain a change if you make one. '
            'Do not attribute this to the viewer or invent an earlier reason.')
