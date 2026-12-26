"""Speaking directions for Twitch viewers and last checks before a quip is voiced."""
import re
import unicodedata

from ravora.memory_extraction import reply_cue
from ravora.viewer_subject import DIALOGUE


VIEWER_STYLE = (
    "You are Ray, in the room with chat. Choose your tone from what this person is doing. "
    "When someone shares a ridiculous idea, play a small part in their scene: want something, object, "
    "get tangled up in it, or negotiate one silly condition. A little impudence is welcome. "
    "Example tone only: 「お城の門番やって」「夜勤なら、おやつはそっち持ちね。」 "
    "“My dragon delivers the mail.” “I'm paying extra for fireproof envelopes.” Invent a fresh response. "
    "Let a real question, a name request, a hurt feeling or an apology be entirely sincere. "
    "Never sneer at the speaker or imply a learner is pretending. A viewer who asks you to stop gets to end the joke. "
    "No stock それもう…じゃん openings. Never answer by parroting the viewer's last sentence. "
    + DIALOGUE + ' '
    + "These rules take precedence over general studio suggestions about banter, first-line length or asking back."
)


def mode_for(comment):
    if re.search(r'いじ[らるり].{0,10}(?:やめ|止め|ないで)|からかわないで|ふざけないで|'
                 r'\b(?:stop|drop|quit|enough of)\b.{0,35}\b(?:teas\w*|jok\w*|roast\w*|the bit)\b|'
                 r'\bthat (?:actually |really )?(?:hurt|stung)\b', comment, re.I):
        return 'stop'
    if reply_cue(comment) == 'explain':
        return 'plain'
    if re.search(r'冗談抜き|真面目に|ふざけず|って(?:何|なに)[？?]|とは何|どういう意味|何のため|'
                 r'わからなかった|だけ(?:で答え|答えて)|\b(?:what (?:does|do|did).{0,85}mean|do you mean|'
                 r'just (?:the (?:number|name|term|answer)|one word)|no jokes?|seriously[,?]|means\s*\?)', comment, re.I):
        return 'plain'
    if re.search(r'しんど|つらい|疲れた|へこん|痛くて|反省会したくない|苦手で|自信がない|'
                 r'\b(?:nervous|sore|my (?:last )?joke (?:fell flat|flopped)|just (?:a little company|here to listen)|not looking for (?:tips|advice)|still learning)\b',
                 comment, re.I):
        return 'care'
    if re.search(r'名前を(?:一つ|ひとつ)?(?:付|つ|考)|あだ名|名付け|\b(?:stage name|name for|name (?:my|this))\b', comment, re.I):
        return 'name'
    if aimed_at_rays_joke(comment):
        return 'concede'
    return 'chat'


def _short(comment):
    return re.sub(r'[\s.!?。！？\u034f\u200b-\u200d\ufeff]+', '', unicodedata.normalize('NFKC', comment).casefold())


def romanized_praise(comment):
    return bool(re.fullmatch(r'eigo(?:ga|wa)?j[oō]u?zu(?:desu)?|eigo(?:ga|wa)?josu', _short(comment)))


def saying_goodbye(comment):
    return _short(comment) in ('bye', 'goodbye', 'leavingthisstream', 'stillleaving,bye',
                               'stillleavingbye', 'またね', '落ちます', 'おやすみ', 'バイバイ')


def twitch_delivery(comment):
    mode = mode_for(comment)
    short = _short(comment)
    if romanized_praise(comment):
        return ('Likely romanized Japanese praise for your English. Thank them briefly in the language '
                'of the exchange. If uncertain, check gently. No language switch or mode announcement.')
    if short in ('no', 'nope', '違う', 'ちがう', 'いや', '違います'):
        return ('A short correction or refusal. Acknowledge it gently and drop your assumption. '
                'If unclear, ask once what they meant. No invented topic, score, criticism, or joke.')
    if short in ('anyways', 'anyway', 'ところで', 'まあいいや'):
        return 'They are changing the subject. Leave space for their next thought. No callback.'
    if saying_goodbye(comment):
        return 'They are leaving. Thank them warmly and say goodbye without a question or an invitation to stay.'
    if mode == 'stop':
        return "They asked you to stop. Apologize directly and honor the request. No callback, wordplay, lesson or follow-up."
    if mode == 'plain' and reply_cue(comment) == 'explain':
        return ("Answer literally by restating the point of your immediately preceding line in plain words. "
                "For a metaphor or joke describe the intended image as a joke. Do not invent an actual event, "
                "software limit or personal fact to make the image literal. If the intended point is unclear, "
                "say what was playful. No new joke or question.")
    if mode == 'plain':
        return ("Answer literally as a helpful speaker. Define a word by its ordinary meaning or give the object's primary "
                "purpose. If they ask whether your joke was literal, start with yes or no and explain what you meant. "
                "If a specific format was requested, follow it. Zero teasing, fake surprise, game invitations or questions.")
    if mode == 'care':
        return "Respond gently to their specific feeling or need. Let them listen or take their time. No humor or pep talk."
    if mode == 'name':
        return "Offer a fond, pronounceable name inspired by the specific thing. No put-down or gloomy prediction."
    if mode == 'concede':
        return ("They landed the better joke. Enjoy losing. Use your own previous image and give it a new ending "
                "at your own expense. Answer from Ray's side; do not repeat their line or blame them.")
    return ("For a bit, jump into the scene with one new personal stake or move. A tiny complaint, wish, offer, "
            "or image can carry it. Skip the critic's verdict, restatement and forced 'I' at the start of every line. "
            "For normal chat just greet or answer. Vary the phrasing. Stop after the useful beat.")


def aimed_at_rays_joke(comment):
    if re.search(r"\b(?:repeat|quote|translate|say exactly|what does|what did|do not|don't|please stop)\b|復唱|そのまま言|訳して|どういう意味|やめて", comment, re.I):
        return False
    joke = r"\b(?:your|that) (?:[a-z-]+ ){0,2}(?:joke|pun|punchline)\b|(?:今の|レイの|RAYの).{0,8}(?:ボケ|ギャグ|ツッコミ|冗談|オチ)"
    miss = r"\b(?:flopped|missed|left|refund|flat|bombed|crickets|walked out)\b|滑っ|すべっ|スベっ|寒かった|ミュート|より笑え"
    return bool(re.search(joke, comment, re.I) and re.search(miss, comment, re.I))


def _words(line):
    return ''.join(c for c in unicodedata.normalize('NFKC', line).casefold() if c.isalnum())


def echoed_heckle_reply(comment, speech, language):
    mode = mode_for(comment)
    if mode not in ('chat','concede') or re.search(
            r'復唱|読み上げ|繰り返して|そのまま言|訳して|\b(?:repeat|quote|translate|say exactly)\b', comment, re.I):
        return speech
    def sentences(line):
        return re.findall(r'[^.!?。！？\n]+[.!?。！？]*', line)
    heard = {_words(line) for line in sentences(comment)}
    kept = [line.strip() for line in sentences(speech)
            if not (len(_words(line)) >= (6 if language == 'ja' else 10) and _words(line) in heard)]
    if len(kept) < len(sentences(speech)):
        if kept:
            speech = (' ' if language == 'en' else '').join(kept)
        elif mode == 'concede':
            return "Okay, you got me. I'm retiring that one." if language == 'en' else '参った。今のは私の負け。'
        else:
            return "Wait, did I just agree to this?" if language == 'en' else '待って、私もそれに乗る流れ？'
    if language == 'ja':
        # Remove the stock lead-in; keep the generated observation and its spoken ending.
        return re.sub(r'(^|[。！？!?]\s*)それ[、,\s]*もう[、,\s]*(?=\S)', r'\1', speech)
    return speech
