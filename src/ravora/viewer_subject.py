"""Who a Twitch remark is about, independently of who sent it."""
import re

QUESTIONS = {
    'ray_or_viewer': {'ja': '私と君のどっちの話？', 'en': 'Do you mean me or you?'},
    'which_person': {'ja': 'それ、誰のことか教えて？', 'en': 'Who is that about?'},
}
DIALOGUE = (
    "Resolve the subject of the specific action or trait using the current words and preceding exchange. "
    "If Ray and the viewer (or another person) are both plausible AND choosing changes the answer, "
    "ask only who they mean, before giving advice, banter or agreeing to remember. When asking, use exactly "
    "Do you mean me or you? / 私と君のどっちの話？ or Who is that about? / それ、誰のことか教えて？ in the reply language. "
    "An omitted pronoun alone is normal. A direct reply to Ray's question, a reaction to Ray describing "
    "herself, greetings and requests to explain the last line normally have a clear conversational meaning. "
    "After your clarification use the viewer's answer with the original remark; do not ask again if resolved."
)
SUBJECTS = ('viewer', 'ray', 'other', 'uncertain')
SUBJECT_FIELD = {'type': 'string', 'enum': list(SUBJECTS)}
OWNERSHIP = (
    " For EACH individual claim set report_subject to the person whose trait, action, preference or "
    "experience is described. Only viewer qualifies. Separate mixed speakers' claims. The evidence_quote "
    "must support that attribution and the predicate together. 'I see, nervous about the race' and "
    "'I think you like tea' do not report the viewer's trait or taste. A bantering retort or agreement "
    "does not establish a lasting belief. Return no memories for guesses, ambiguous ellipsis or quotations. "
    "Natural Japanese self-reports can omit 私. Only use viewer_confirmation, when present, to resolve "
    "the owner of the requested fact in viewer_message; it cannot establish other facts. "
    "assistant_reply is subsequent, not the question the viewer answered. A third-party event, including one introduced with my or 私の, is not a personal fact. When confirming a save request only extract the requested clause."
)


def asked_subject(reply):
    return any(reply.strip() in variants.values() for variants in QUESTIONS.values())


def self_confirmation(text):
    return bool(re.fullmatch(
        r"(?:(?:yeah[, ]+)?(?:me|myself|it['’]s me|i (?:am|meant me))|(?:うん[、, ]*)?(?:私|わたし|僕|ぼく|俺)"
        r"(?:の(?:こと|話))?(?:です|だよ|だ|のほう|の方)?)\s*[.。!！]*", text.strip(), re.I))


def ray_confirmation(text):
    return bool(re.fullmatch(r"(?:(?:I (?:meant|was (?:talking|speaking) about) )?you(?:[, ]+ray)?|ray|(?:そっち[、, ]*)?(?:レイ|君|あなた)(?:の(?:こと|話|ほう|方))?(?:です|だよ)?)[.。!！ ]*",
                             text.strip(), re.I))


def confirmation_answer(text, recent):
    if not recent or recent[-1][0] != 'model' or not asked_subject(recent[-1][1]):
        return None
    if self_confirmation(text):
        return {'ja':'そっか、君のことね。', 'en':'Got it, you meant yourself.'}
    if ray_confirmation(text):
        return {'ja':'あ、私のことね。', 'en':'Oh, you meant me.'}
    family = re.fullmatch(r"(?:選ばれたのは|受かったのは)?(" + _KIN_JA + r")(?:の(?:こと|ほう|方))?(?:だよ|です|だったよ)[。！! ]*", text.strip())
    if family:
        return {'ja': family[1]+'のことね。', 'en':'Got it, you meant someone else.'}
    family = re.fullmatch(r"my ("+_KIN_EN+r") (?:[^.!?]{1,90}, not me|not me)[.! ]*", text.strip(), re.I)
    if family:
        return {'en':'Oh, you meant your '+family[1].lower()+'.', 'ja':'あ、その人の話ね。'}
    return None


def save_request(text):
    return bool(re.search(r'覚えて(?:おいて|てね|ほしい)|記憶して|(?:^|[.!?,;]\s*)(?:please )?remember (?:that|this|to)\b|'
                          r'\b(?:please remember|keep (?:that|this) in mind)\b', text, re.I))


# Distinguish alternatives in the preceding exchange from the owner of the new
# claim. A pronoun in a follow-up question often names the helper, not the owner.
_KIN_JA = r'お兄さん|お姉さん|父親|母親|祖母|祖父|いとこ|おじ|おば|友達|友人|同僚|相方|先輩|後輩|姉|妹|兄|弟|母|父'
_KIN_EN = (r'brother|sister|cousin|friend|partner|sibling|flatmate|roommate|colleague|neighbor|'
           r'neighbour|bandmate|teammate|coworker|mother|father|mom|dad|uncle|aunt|grandfather|grandmother')
_SELF = r'私|わたし|僕|ぼく|俺|わたくし'
_CHAT = r'(?:'+_SELF+r'|君|あなた|レイ)'
_SPLIT = re.compile(r'[。.!！？?;；\n]+')
_OTHER_PAIR = re.compile(
    r'(?:'+_KIN_JA+r'|さん)(?:も|と)(?:'+_SELF+r')|(?:'+_SELF+r')(?:も|と)(?:'+_KIN_JA+r')|'
    r"\bmy [\w'-]+ and (?:i|me|my [\w'-]+)\b|\b(?:i|me) and my [\w'-]+\b|"
    r"\bthe [\w'-]+ and the [\w'-]+\b", re.I)
_CHAT_PAIR = re.compile(_CHAT+r'(?:も|と)'+_CHAT+r'|私(?:たち|達)[、はがも].{0,48}別々|'
    r'\b(?:we (?:both|each)|both (?:our|of us)|you and (?:i|me)|me and you|mine .{0,36} yours)\b', re.I)
_UNSPECIFIED_PAIR = re.compile(r'二人とも|ふたりとも|それぞれ|別々|一人ずつ|二人分|'
    r'\b(?:each (?:had|has|brought)|one .{1,45} the other)\b', re.I)
_ASSIGN = re.compile(r'どっち|どちら|誰(?:宛|の|に|が|を)|宛名|交代して|声をかけ|'
    r'\b(?:which (?:of us|one|name|shift)|whose|whom|who (?:should|gets|needs)|its owner)\b', re.I)
_PERSONAL = re.compile(r'緊張|心配性|苦手|得意|引っ?越|怖が|不安|楽しみそう|失敗しそう|'
    r"\b(?:nervous|anxious|worried|afraid|scared|good at|bad at|freeze up|stage fright|moving|might forget)\b", re.I)
_THIRD_EN = re.compile(r"^(?:(?:but|and|actually|apparently|well)[, ]+)*(?:(?:my|your|his|her|our|their) (?:"
                       +_KIN_EN+r")|he|she|they|you|ray)\b", re.I)
_THIRD_JA = re.compile(r'(?:'+_KIN_JA+r'|[一-龯ぁ-んァ-ヶ]{1,8}さん|君|あなた|レイ)(?:は|が|って|の(?:ほう|方|こと)(?:だ|です))')
_SELF_JA = re.compile(r'(?:'+_SELF+r')(?:は|が|も|、|って)')
_SELF_EN = re.compile(r"^(?:(?:but|and|actually|well)[, ]+)*(?:i\b|we\b)", re.I)


def explicit_actor(clause):
    return bool(_THIRD_JA.search(clause) or _SELF_JA.search(clause)
                or _THIRD_EN.match(clause) or _SELF_EN.match(clause))


def viewer_selection(text, recent):
    """Ground a short elliptical selection in an option Ray actually offered."""
    if not recent or recent[-1][0] != 'model':
        return None
    question = recent[-1][1]
    match = re.fullmatch(r'([ぁ-龯ー]{1,12})(?:ほう|方)[！!。 ]*', text.strip())
    if (match and re.search(r'(?:君|あなた)(?:は|の).{1,80}(?:どっち|どちら)',question)
            and match[1] in question):
        return {'ja':'うん、君は'+match[1]+'ほうね。', 'en':'Got it, that one for you.'}
    return None


def clarification_for(text, recent):
    clauses = [part.strip() for part in _SPLIT.split(text) if part.strip()]
    if not clauses or (recent and asked_subject(recent[-1][1])):
        return None
    # The first clause may itself introduce the alternatives for a following claim.
    claim = clauses[0]
    preamble = ''
    if len(clauses)>1 and (_OTHER_PAIR.search(claim) or _CHAT_PAIR.search(claim)):
        preamble, claim = claim, clauses[1]
    if len(clauses)==1 and re.search(r'ど(?:っち|ちら)(?:のほう)?が(?:好き|いい|良い|好み)|'
                                      r"\bwhich (?:one )?(?:do|would) you (?:prefer|like|choose)\b",claim,re.I):
        return None
    if explicit_actor(claim):
        # A third-party request, e.g. "They want an encore. Who should go?",
        # identifies the requester but leaves the performer open.
        if not (len(clauses)>1 and re.match(r"^they (?:want|need|asked|requested)\b",claim,re.I)):
            return None
    if not (_ASSIGN.search(text) or _PERSONAL.search(claim) or save_request(text)):
        return None
    last = recent[-1][1] if recent and recent[-1][0]=='model' else ''
    if not preamble and re.search(r'(?:君|あなた)(?:は|が).{0,20}[？?]$|'
                                  r"\b(?:how (?:are|do|did) you|what(?:’s|'s) yours)\b.{0,30}\?$", last,re.I):
        return None
    context = preamble or ' '.join(line for _,line in recent[-2:])
    if _OTHER_PAIR.search(context):
        return 'which_person'
    if _CHAT_PAIR.search(context):
        return 'ray_or_viewer'
    if _UNSPECIFIED_PAIR.search(context):
        return 'which_person'
    return None


def evidence_clauses(quote, text):
    # An extractor may quote only the predicate. Inspect every matching original
    # span including its subject, without borrowing ownership across a contrast.
    clauses = re.split(r'[。.!！？?;；\n]+|(?:、|,)?\s*\b(?:but|whereas|while)\s+|'
                       r'\band\s+(?=(?:i|we|he|she|they|my|you)\b)|'
                       r'(?:けれども|けれど|けど|一方で)[、, ]*|[、,]\s*(?=(?:私|僕|俺|君|妹|兄|弟|姉)(?:は|が))',text,flags=re.I)
    return [c.strip() for c in clauses if c.strip() and (quote in c or c.strip() in quote)]


def single_order(text):
    # A choice for this occasion is not evidence of a lasting preference.
    return bool(re.fullmatch(r'[ぁ-龯ー]{1,12}(?:ほう|方)[！!。 ]*|'
                             r"(?:[a-z]+[ -]){0,3}[a-z]+,\s*please[.! ]*", text.strip(), re.I)
                and not re.search(r"\b(?:i|me|my|we|us|our|remember|always|never|stop|teasing|anymore)\b",text,re.I))


def requested_fact(text):
    pieces = [p.strip() for p in _SPLIT.split(text) if p.strip()]
    for i,part in reversed(list(enumerate(pieces))):
        if save_request(part):
            if re.fullmatch(r'(?:これ|それ)?(?:を)?覚えておいて|(?:please )?remember (?:this|that)(?: for next time)?',part,re.I):
                return pieces[i-1] if i else ''
            return part
    return ''


def supports_subject(owner, quote, text, *, confirmed=False):
    if owner != 'viewer' or single_order(text):
        return False
    if confirmed and quote.strip(' 。.!?') not in requested_fact(text):
        return False
    source_clauses = evidence_clauses(quote.strip(' 。.!?'),text)
    if not source_clauses or any(_THIRD_EN.match(c) or _THIRD_JA.search(c) for c in source_clauses):
        return False
    if not confirmed and clarification_for(text, ()):
        return False
    # A discourse marker can contain "I" while the following predicate has no
    # first-person subject at all. Check the source even if the model clips its quote.
    lead = re.match(r"\s*(?:oh[, ]+)?i (?:see|get it|guess|think|suppose|mean)\b[\s,.:;-]*(?:that\s+)?", text, re.I)
    if lead:
        remainder = text[lead.end():]
        if not re.search(r"\b(?:i|my|our|we)\b", remainder, re.I):
            return False
    clause = quote.strip().casefold()
    if re.match(r"^(?:(?:i (?:think|guess|see|mean)|so|apparently|and|but)[\s,:]+)*(?:you(?:'re|’re|\s)|(?:he|she|they|ray)\s|"
                r"my (?:brother|sister|friend|mom|dad|partner)\s)", clause) and not re.search(
                    r"\b(?:and|but|while) (?:i|we)\b", clause):
        return False
    if re.search(r"\b(?:talking|speaking) to me\b", clause) and not re.search(r"\b(?:i|my|we|our)\b", clause):
        return False
    if re.fullmatch(r"(?:wdym|huh|me|you|ray|私|僕|君|レイ)[?？!！.。 ]*", text.strip(), re.I) or self_confirmation(text) or ray_confirmation(text):
        return False
    return True
