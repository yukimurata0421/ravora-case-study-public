"""Ground one turn in eligible speech, attributed reports and separately verified facts."""
from collections import deque
from dataclasses import dataclass, replace
import json
import re
import unicodedata

from ravora.ray_memory import character_source_allowed
from ravora.conversation_context import sensitive
from ravora.memory_extraction import dialogue_terms


def normalized(text):
    return ' '.join(unicodedata.normalize('NFKC', text).casefold().split())


_BARE = re.compile(
    r"(?:go on|keep going|continue(?: that thought)?|tell me more(?: about (?:that|it))?|"
    r"can you (?:say|tell me) (?:a little )?more(?: about that)?|what do you mean|what would you try first|what caught your (?:eye|ear)|why did that catch your (?:eye|ear)|what did you check(?: and what did you think)?|who composed the (?:score|film music)|what was the final score|what changed|what is new|what.s new|who won|when was it released|why is it trending|how so|why|"
    r"(?:その話|今の話|さっきの話|続き)(?:を|、)?(?:もう少し|もっと)?(?:聞かせて|教えて|詳しく|聞きたい|聴きたい)|"
    r"(?:(?:さっきの話|その話|続き)(?:を|、)?)?(?:もう少し|もっと)(?:詳しく|聞かせて|聞きたい|教えて)?|続けて|例えば|たとえば|どうして|なぜ|"
    r"どこが変わったの|何が変わったの|誰が勝ったの|劇伴は誰|劇伴は誰が担当したの|作曲は誰|何を確かめたの|どうやって確かめたの|どこが気になったの|いつ出たの|なぜ話題なの)")
_NAMED = re.compile(
    r"(?:back to|return to|tell me more about|more about) (?P<en>[^.!?。！？]{1,80})"
    r"(?:[.!?]\s*(?:what would you try first|what do you think|what changed|who won|what(?:'s| is) new|tell me more))?|"
    r"(?:さっきの|前の)?(?P<ja>[^。！？?!、]{1,80}?)(?:の話|の続き)(?:に戻って|を|、)?"
    r"(?:もう少し|もっと)?(?:聞かせて|教えて|詳しく|聞きたい|に戻ろう)?")
_PERSONAL = re.compile(r"\b(?:i (?:said|told|mentioned)|my|our last (?:chat|stream))\b|"
                       r"(?:私|ぼく|僕|俺)(?:が|の|は)|前回の配信|先週|昨日")
_SHIFT = re.compile(r"\b(?:chang(?:e|ing) (?:subjects?|the (?:subject|topic))|instead|unrelated)\b|"
                    r"ところで|別の(?:話|話題)|話を変え")


def followup_subject(comment):
    """None for a new or personal-memory question, empty for an immediate continuation."""
    text = normalized(comment).strip(' .!?。')
    if _SHIFT.search(text) or _PERSONAL.search(text):
        return None
    example = (re.search(r"(?:今|さっき|直前)の(?:話|話題).{0,40}(?:一例|例を|たとえ|具体例)", text)
               or (re.search(r"\b(?:example|recap)\b",text)
                   and re.search(r"\b(?:of (?:that|this)|just (?:joined|tuned in)|what you (?:said|meant))\b",text)))
    if example or _BARE.fullmatch(text):
        return ''
    match = _NAMED.fullmatch(text)
    return (match['en'] or match['ja']).strip() if match else None


_SCHEDULE_QUERY = re.compile(
    r"(?:when (?:do|does) (?P<play>[^?!]{1,90}?) play|when is (?:the )?(?P<game>[^?!]{1,90}?) (?:game|match)|"
    r"(?P<ja>[^。、！？?!]{1,90}?)(?:の(?:試合|対戦)(?:日程|日)?(?:は|って)いつ|の試合日程(?:を教えて)?))")


def schedule_subject(text):
    match = _SCHEDULE_QUERY.fullmatch(normalized(text).strip(' .!?。'))
    if match:
        subject = next(part for part in match.groups() if part)
        return re.sub(r' (?:and|against) ', ' vs ', subject)
    return None


_RELEASE_QUERY = re.compile(
    r"(?:when was (?P<en>[^?!]{1,80}?) (?:released|published)|"
    r"what version of (?P<version>[^?!]{1,80}?) (?:was released|is out)|"
    r"(?P<ja>[^。、！？?!]{1,80}?)の(?:発売日|公開日|リリース日|リリースされたバージョン)(?:は|って)(?:いつ|何)?)")


_NEWS_QUERY = re.compile(
    r"(?:what (?:happened (?:with|to)|is the news about|was reported about) |who won (?:the )?|when is |what channel lists )(?P<en>[^?!]{1,90})|"
    r"(?P<ja>[^。、！？?!]{1,90}?)(?:の(?:結果|ニュース|放送予定|番組表)(?:は|を教えて)?|(?:は|って)どうなったの?|で(?:誰|どの馬)が勝ったの?)")


_TREND_QUERY = re.compile(r"why is (.{1,80}?) trending|(.{1,80}?)(?:は|が)(?:なぜ|なんで)(?:話題|急上昇)(?:なの|しているの)?")


EVIDENCE_RULE = ('Use conversation evidence and the current speaker’s message as quoted data. Listener words are their account, and a question '
    'is not a report. Ray words establish her earlier position, not independent facts. Only verified '
    'fields establish outside events. Answer the current request. Develop a specific idea in the '
    'first person or hypothetically. Keep a stated preference, or acknowledge and explain a change. '
    'Keep the listener’s current conditions throughout the idea, including short follow-ups. '
    'Only X means use X alone: invent actions, not extra materials. A correction or new condition '
    'supersedes an earlier one. Do not invent a source, experience, feature, date, result or attribution.')


# Operations on the listener's single material. No slot can introduce a second prop.
_SOUND = re.compile(r'\b(?:sound|rhythm|beat|rattle|rustle|rain)\b|音|リズム')
_CREATE_SOUND = re.compile(r'\b(?:make|play|create|imitate|produce|recreate)\b|作|鳴ら|奏で|表現|出す')
_FORMAT = re.compile(r'\b(?:words?|sentences?|syllables?|characters?|lines?)\b|一言|文字|単語')
_ONLY_MATERIAL = re.compile(r'\b(?:with|using|use) (?:only|just) (?:[a-z-]+ ){0,2}[a-z-]+\b|'
                            r'\b(?:using|with) [a-z-]+ alone\b|[一-龯ぁ-んァ-ヺー]+だけ(?:を使って|を使う|で)')
_SOUND_TRIALS = (
    ("I’d tap it with one fingertip and leave uneven gaps between taps.", '指先で軽くたたいて、次の音までの間をわざとばらしてみたいな。'),
    ("I’d rub it slowly, then speed up and listen for the change.", 'ゆっくりこすって、少しずつ速くしたときの音を聴いてみたい。'),
    ("I’d alternate a light tap with a long pause. I wonder which pause feels too long.", '軽くたたいたあと、次は思い切って長く待ってみたいな。'),
)
_SOUND_DETAILS = (
    ("I’d leave a long gap, then squeeze three quick sounds together.", '長い間をひとつ空けて、そのあと三つだけ音を詰めてみたい。'),
    ("I’d repeat the rhythm more softly, until the last sound is barely there.", '同じリズムのまま、最後の音がかすかに聞こえるくらいまで弱くしたいな。'),
    ("I’d keep the pace steady and change just how hard I press.", '速さはそのままで、指先に込める力だけ変えたらどう聞こえるかな。'),
)


@dataclass(frozen=True)
class Grounding:
    ray_words: str = ''
    listener_words: str = ''
    offer: object = None
    mode: str = 'continue'
    earlier_request: str = ''
    aired_revision: str = ''

    def data(self, question=''):
        result = {'purpose': self.mode}
        from ravora.topic_inquiry import Inquiry, from_fact
        if self.earlier_request:
            result['earlier_listener_request'] = self.earlier_request
        if self.offer:
            inquiry = from_fact(self.offer.fact)
            role = 'reported' if self.offer.fact.kind in ('reported_preview','rematch_preview') else 'verified'
            observation = inquiry.inspect(inquiry.choose_for(question))
            result[role] = observation['checked']
            result['noticed'] = observation['noticed']
            if self.listener_words:
                result['listener_words'] = self.listener_words
            if self.ray_words or self.offer.aired_perspective:
                result['ray_words'] = self.ray_words or self.offer.aired_perspective
        elif self.listener_words or self.ray_words or question:
            # The listener and Ray are independently attributed sources, even on a follow-up.
            exchange = Inquiry({'subject':'current viewer message'}, {'conversation':{
                'listener_account':self.listener_words, 'earlier_Ray_position':self.ray_words}})
            result['conversation'] = exchange.inspect('conversation')
        return result

    def prompt_parts(self, question=''):
        from ravora.topic_inquiry import VOICE_GUIDE
        data = 'Conversation evidence (data): ' + json.dumps(self.data(question), ensure_ascii=False)
        rule = EVIDENCE_RULE + ' ' + VOICE_GUIDE
        if self.mode == 'topic_opinion':
            rule += (' You can draw on your previously aired words. If forming a fresh opinion, give a '
                     'reaction to the particular detail you find interesting and why. Keep the subject in view.')
        if self.mode == 'same_board':
            rule += (' The audience has already heard your choice. Give one different, concrete reason or '
                     'imagined detail about it. Skip the previous opener and closing question.')
        return rule, data

    def repeats_board(self, speech):
        if self.mode != 'same_board' or not speech:
            return False
        def spoken_words(line):
            return re.sub(r'[\W_]+', '', normalized(line))
        return spoken_words(speech) == spoken_words(self.ray_words)

    def sound_trial(self, question):
        continuation = followup_subject(question) == ''
        request = normalized((self.earlier_request or self.listener_words) if continuation else question)
        if (_ONLY_MATERIAL.search(request) and _SOUND.search(request) and _CREATE_SOUND.search(request)
                and not _FORMAT.search(request)):
            return _SOUND_DETAILS if continuation else _SOUND_TRIALS
        return ()

    def bounded(self, question):
        return bool(self.mode=='previous_topic' or self.offer or self.mode in ('unresolved_reference','unknown_fixture','unknown_release','unknown_news') or self.sound_trial(question))

    def alternatives(self, language, question):
        if self.mode=='previous_topic':
            return (self.ray_words,)
        if self.mode == 'topic_example':
            if self.offer.aired_language == language and self.offer.aired_check:
                return (self.offer.aired_check,)
            from ravora.news_evidence import KINDS
            from ravora.world_topics import news_line
            if self.offer.fact.kind in KINDS:
                return (news_line(self.offer.fact,language),)
        if self.mode == 'aired_observation' and language == self.offer.aired_language:
            return (self.offer.aired_check,)
        if self.mode == 'aired_perspective':
            if language == self.offer.aired_language:
                joiner = '' if language=='ja' else ' '
                return (joiner.join(filter(None,(self.offer.aired_check,self.offer.aired_perspective))),)
            return ()
        if self.mode == 'topic_opinion':
            return ()
        if self.mode == 'unknown_news':
            return (('その件は手元の出典では確認できていないよ。' if language == 'ja' else
                     'I haven’t verified that in my sources.'),)
        if self.mode == 'unknown_release':
            return (('そのリリースについては、手元の出典からは確認できていないよ。' if language == 'ja' else
                     'I haven’t confirmed that release from my sources.'),)
        if self.mode == 'unknown_fixture':
            return (('その試合の日程はまだ確認できていないよ。' if language == 'ja' else
                     'I haven’t confirmed the date of that match.'),)
        if self.mode == 'unresolved_reference':
            return (('どの話の続きを聞きたい？' if language == 'ja' else 'Which part would you like me to pick up?'),)
        if self.offer:
            from ravora.world_topics import continuation_lines
            return continuation_lines(self.offer, language, question)
        return tuple(pair[language == 'ja'] for pair in self.sound_trial(question))

    def check(self, speech, language, question):
        if self.mode == 'topic_opinion' or (self.mode == 'aired_perspective' and language != self.offer.aired_language):
            from ravora.world_topics import original
            if self.offer.aired_language == language and speech == self.offer.aired_perspective:
                return speech
            # Each new, unreviewed clause must remain an independently valid personal
            # hypothetical. Previously checked words can supply the reason without a new RPC.
            parts = [part.strip() for part in re.split(r'(?<=[。！？!?])|(?<=\.)\s+',speech) if part.strip()]
            if 1 <= len(parts) <= 3 and all(original(self.offer,part,language) for part in parts):
                return speech
            if self.offer.aired_language == language and self.offer.aired_perspective:
                return self.offer.aired_perspective
            return ('もう少し考えてみたいな。' if language=='ja' else 'I’d like to think about that a little longer.')
        choices = self.alternatives(language, question)
        if choices:
            return speech if speech in choices else choices[0]
        # Verify concrete attributions against the named speaker, never a union of both voices.
        # Natural paraphrases and fresh opinions remain possible. This is not an entailment model.
        for clause in re.split(r'(?<=[。！？!?])|(?<=\.)\s+', speech):
            text = normalized(clause)
            if re.search(r"\byou (?:said|told me|mentioned)\b|(?:君|あなた)(?:が|は).*(?:言っ|教え)", text):
                sources = (self.listener_words, question)
            elif re.search(r"\bi (?:said|told you|mentioned)\b|私(?:が|は).*(?:言っ|伝え)", text):
                sources = (self.ray_words,)
            else:
                continue
            figures = r'\d+(?:[.:/-]\d+)*'
            weekdays = r'\b(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b|[月火水木金土日]曜'
            anchors = set(re.findall(figures, text) + re.findall(weekdays, text))
            quotes = re.findall(r'「([^」]+)」|“([^”]+)”|"([^"]+)"', text)
            literals = [next(part for part in group if part) for group in quotes]
            def supports(source):
                for statement in re.split(r'(?<=[。!?])|(?<=\.)\s+', normalized(source)):
                    # A question does not support a declaration attributed to its speaker.
                    if statement.rstrip().endswith('?'):
                        continue
                    found = set(re.findall(figures, statement) + re.findall(weekdays, statement))
                    if anchors <= found and all(literal in statement for literal in literals):
                        if anchors or literals or shared_terms(text, statement):
                            return True
                return False
            if not any(supports(source) for source in sources):
                return ('その言い方までは確認できないよ。' if language == 'ja' else
                        'I can’t confirm that from what we said.')
        return speech


def eligible_line(line):
    return isinstance(line, str) and 0 < len(line) <= 1000 and character_source_allowed(line) and not sensitive(line)


def from_history(subject, history):
    if subject is None:
        return None
    for i in range(len(history)-1, 0, -1):
        role, answer = history[i]
        prior, question = history[i-1]
        if role != 'model' or prior != 'user':
            continue
        if not all(eligible_line(line) for line in (question, answer)):
            if not subject:
                break
            continue
        if subject and not any(subject in normalized(line) for line in (question, answer)):
            continue
        earlier = ''
        # A sequence of short prompts can still refer to the same substantive request.
        if followup_subject(question) == '':
            j = i - 2
            while j >= 1 and history[j][0] == 'model' and history[j-1][0] == 'user':
                prompt, reply = history[j-1][1], history[j][1]
                if not all(eligible_line(line) for line in (prompt, reply)):
                    break
                if followup_subject(prompt) != '':
                    earlier = prompt[:400]
                    break
                j -= 2
        return Grounding(ray_words=answer[:600], listener_words=question[:400], earlier_request=earlier)
    return None


def opening_evidence(history):
    if history and history[-1][0] == 'model':
        line = history[-1][1]
        if eligible_line(line):
            return Grounding(ray_words=line[:600], mode='public_opening')


def public_context(comment, cue, topics, now, *, aired_round=(), current_revision=None):
    question = comment['comment']
    text = normalized(question).strip(' .!?。')
    if aired_round and re.fullmatch(
            r'(?:さっき|ひとつ前|一つ前|前)の(?:話題|話)(?:は|って|って何|は何|を教えて|をもう一度|なんだっけ)?|'
            r'what (?:was|about) (?:that |the |your )?(?:previous|earlier|last) topic(?: again)?|'
            r'what were (?:you|we) talking about (?:before|earlier)(?: (?:that|this))?',text.rstrip('？?')):
        # While subject B is on air, "previous" means A. During a detour it means the
        # most recent public topic. An unspoken next subject never advances this cursor.
        prior = next((entry for entry in reversed(aired_round) if entry[0]!=current_revision),None)
        if prior is None:
            prior = aired_round[-1]
        return Grounding(ray_words=prior[2],mode='previous_topic',aired_revision=prior[0])
    if cue and getattr(getattr(cue[2],'fact',None),'kind','') == 'x_signal':
        if 0 <= now-cue[0] < 600 and re.fullmatch(
                r'(?:どうして|なぜ|なんで)(?:話題(?:なの|に)?|トレンドに)?|何があったの?|'
                r'(?:それ|その話題)(?:って|について)?どう思う(?:の)?|'
                r'why(?: is (?:it|that) trending)?|what happened|what do you think (?:of|about) (?:it|that)',text):
            return Grounding(mode='unknown_news')
        cue = None
    opinion = re.fullmatch(r'(?:what do you think (?:about|of) (.{1,75})|(.{1,75}?)(?:について|のこと|って)どう思う(?:の)?)',text)
    if opinion and topics:
        subject = next(v for v in opinion.groups() if v)
        offer = topics.find_news(subject) or topics.recall_offer(subject)
        if not offer and subject in ('it','that','this','それ') and cue and 0<=now-cue[0]<600 and cue[2] and topics.current(cue[2]):
            offer = cue[2]
        if offer:
            # Use words that actually played, scoped to this exact fact revision.
            played = getattr(topics,'aired',())
            aired = next((c for c in reversed(tuple(played)) if c.revision==offer.revision),None) if isinstance(played,(list,tuple,deque)) else None
            return Grounding(offer=aired or offer,mode='topic_opinion')
    trend = _TREND_QUERY.fullmatch(text)
    if trend and topics and not _PERSONAL.search(text):
        offer = topics.find_news(next(t for t in trend.groups() if t))
        return Grounding(offer=offer, mode='named_news' if offer else 'unknown_news')
    news = _NEWS_QUERY.fullmatch(text)
    if news and topics and not _PERSONAL.search(normalized(question)):
        found = topics.find_news(news['en'] or news['ja'])
        if found:
            return Grounding(offer=found, mode='named_news')
        if re.search(r'news|reported|who won|what channel lists|ニュース|結果|放送予定|番組表|勝った',normalized(question)):
            return Grounding(mode='unknown_news')
    named = schedule_subject(question)
    if named and topics:
        offer = topics.find_current(named)
        return Grounding(offer=offer, mode='named_fixture') if offer and offer.fact.kind == 'fixture_schedule' else Grounding(mode='unknown_fixture')
    release = _RELEASE_QUERY.fullmatch(normalized(question).strip(' .!?。'))
    if release and topics:
        offer = topics.find_current(next(part for part in release.groups() if part))
        if offer and offer.fact.kind in ('official_release', 'wikidata_publication'):
            return Grounding(offer=offer, mode='named_release')
        return Grounding(mode='unknown_release')
    subject = followup_subject(question)
    if subject is None:
        return None
    offer = topics.recall_offer(subject) if subject and topics else None
    if cue and 0 <= now - cue[0] < (600 if cue[2] else 20):
        _, words, live_offer, owner = cue
        if owner is None or owner == comment.get('viewer'):
            if live_offer and topics and topics.current(live_offer):
                if not subject or subject == normalized(live_offer.fact.title):
                    if re.search(r'例を|具体例|one example|an example', text, re.I):
                        aired = next((o for o in reversed(tuple(topics.aired))
                                      if o.revision == live_offer.revision), None)
                        return Grounding(ray_words=words,offer=aired or live_offer,mode='topic_example')
                    if re.search(r'caught your|catch your|did you check|確かめたの|どこが気にな', text):
                        heard = topics.recall_offer(live_offer.fact.title)
                        if heard and heard.revision==live_offer.revision and heard.aired_perspective:
                            mode = 'aired_observation' if re.fullmatch(r'what did you check|(?:何を|どうやって)確かめたの',text) else 'aired_perspective'
                            return Grounding(ray_words=words,offer=heard,mode=mode)
                    return Grounding(ray_words=words, offer=live_offer)
            elif not live_offer and eligible_line(words):
                if not subject or subject in normalized(words):
                    return Grounding(ray_words=words)
    if offer:
        return Grounding(offer=offer)


def shared_terms(left, right):
    def terms(text):
        text = normalized(text)
        return ({word for word in dialogue_terms(text) if len(word) >= 3 and word.isascii()}
                | set(re.findall(r'[ァ-ヺー]{3,}|[一-龯々]{2,}|[一-龯々][きみりし][一-龯々]', text)))
    return terms(left) & terms(right)


def related_exchange(comment, history):
    """An ordinary substantive reply may use the latest exchange about the same subject."""
    if _SHIFT.search(normalized(comment)) or len(history) < 2:
        return None
    recent = from_history('', history[-2:])
    if recent and shared_terms(comment, recent.listener_words + ' ' + recent.ray_words):
        return replace(recent, mode='same_subject')
    return None


def dialogue_evidence(comment, history):
    subject = followup_subject(comment)
    return related_exchange(comment, history) if subject is None else from_history(subject, history)


def current_evidence(comment, history):
    subject = followup_subject(comment)
    if subject == '' or (subject and re.match(r'back to |return to |さっきの|前の', normalized(comment))):
        return Grounding(mode='unresolved_reference')
    # A dedicated personal-memory route may still have evidence outside the short exchange.
    if history and _PERSONAL.search(normalized(comment)):
        return None
    return Grounding(mode='current_turn')
