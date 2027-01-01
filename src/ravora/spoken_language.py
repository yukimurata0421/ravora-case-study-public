"""Validate an entire spoken reply before the studio releases any PCM or caption."""
import array
import hashlib
import io
from pathlib import Path
import re
import tempfile
import unicodedata
import wave


from .viewer_recall import CLARIFICATIONS


# Recognize an explicit manner attached to a request for speech. Ambiguous
# descriptions, quoted words and reported preferences stay with the semantic route.
_JA_PACE_MODIFIER = re.compile(
    r'^(?:いつもより|もう|もっと|少し|ちょっと|できれば|できたら|[ 　])*'
    r'(?P<pace>ゆっくり|ゆっくりめに|速く|速めに|早口で)[、,]\s*'
    r'[^。！？!?「」]+(?:教えて|説明して|読んで|答えて|聞かせて|言って)'
    r'(?:ください|くれる|ほしい|もらえる|くれますか|もらえますか)?[ねよ?？。！! 　]*$')
_EN_PACE_MODIFIER = re.compile(
    r'^(?:(?:please|(?:could|would|can) you)\s+)*(?:tell|explain|read|answer|describe|say)\b'
    r'(?!(?:[^.!?]*\b(?:why|how|when|whether|if|who|that|to)\b))'
    r'[^.!?"“”]+?\s+(?:(?:a little|a bit|more|much|slightly)\s+)*'
    r'(?P<pace>slowly|slower|quickly|faster)(?:,?\s+please)?[.!? ]*$', re.I)


def explicit_content_pace(comment):
    """A directly addressed content request with an unambiguous delivery modifier."""
    text = unicodedata.normalize('NFKC', comment).strip()
    match = _JA_PACE_MODIFIER.fullmatch(text) or _EN_PACE_MODIFIER.fullmatch(text)
    if not match:
        return None
    slower = match['pace'].casefold() in ('ゆっくり', 'ゆっくりめに', 'slowly', 'slower')
    return 'slower_and_answer' if slower else 'faster_and_answer'


PACE_FACTORS = {'slower': .82, 'faster': 1.15}


def supports_pace(voice, pace=None):
    for adapter in (voice, getattr(voice, 'fallback_voice', None)):
        if adapter is None:
            continue
        if not callable(getattr(type(adapter), 'with_pace', None)):
            return False
        if pace and hasattr(type(adapter), 'adjusted_rate'):
            if adapter.adjusted_rate(PACE_FACTORS[pace]) == adapter.s.speaking_rate:
                return False
    return voice is not None


def voice_at_pace(voice, pace):
    """Keep this reply's chunks and its possible failover at the selected pace."""
    factor = PACE_FACTORS[pace]
    tuned = voice.with_pace(factor)
    backup = getattr(voice, 'fallback_voice', None)
    if backup is not None:
        tuned.fallback_voice = backup.with_pace(factor)
    return tuned


JAPANESE = re.compile(r'[ぁ-ヿ㐀-鿿々ｦ-ﾟ]')
# Recognize direct Russian requests even if the model omits its optional intent.
_RUSSIAN_REQUEST = re.compile(
    r'^\s*(?:пожалуйста[, ]+)?(?:(?:ты\s+|вы\s+)?(?:можешь|можете)\s+|можно\s+)?'
    r'(?:говор(?:и|ить|ишь|ите)|поговор(?:им|ить)|отве(?:ть|тить|чай)|напиши|'
    r'перей(?:ди|ти|д[её]м))\s+(?:(?:со мной|пожалуйста)\s+)?'
    r'(?:по[\s-]*русски|на\s+русском)(?:\s*[,;.!?]?\s*я не понимаю на других языках)?[?!. ]*', re.I)
_ENGLISH_REQUEST = re.compile(
    r'(?:can|could|would) you (?:please )?(?:speak|reply|answer|talk)(?: to me)? (?:in )?'
    r'(?:Russian|Spanish|French|German|Chinese|Korean|Italian|Portuguese|Arabic|Hindi)[?!. ]*', re.I)
_JAPANESE_REQUEST = re.compile(
    r'(?:ロシア|フランス|ドイツ|スペイン|イタリア|ポルトガル|韓国|中国|アラビア)語で'
    r'(?:話して(?:くれる|ください)?|話せ(?:る|ますか)|答えて(?:くれる|ください)?)[？?！!。 ]*')


def explicit_unsupported_request(comment):
    # Full requests only. Mentions, quotations and mixed requests still go to Gemini.
    text = comment.strip()
    return bool(_ENGLISH_REQUEST.fullmatch(text) or _RUSSIAN_REQUEST.fullmatch(text)
                or _JAPANESE_REQUEST.fullmatch(text))

FIXED = {
    'voice_error': {'en': "Sorry, I couldn't read my reply out loud.", 'ja': 'ごめんね、今の返事、うまく声にできなかったよ。'},
    'recall': {'en': 'Could you remind me which detail you mean?', 'ja': 'どの話か、もう一度教えて？'},
    'available': {'en': 'I can speak English or Japanese.', 'ja': '英語か日本語で話せるよ。'},
    'clarify': {'en': 'Could you put that another way?', 'ja': '別の言い方で聞いてもらえる？'},
}
ASSETS = Path(__file__).resolve().parents[2] / 'state/tts/language-replies'

# A name or acronym alone is common in chat. Pin only positive language cues.
_ENGLISH_CUES = frozenset(
    'ah are can could did do does how is it my not that the this what when where which who why would you your'.split())
_LANGUAGE_CONTEXT = re.compile(
    r'\bspeak\b(?!\s+(?:(?:a (?:little|bit)|more|less|much|slightly|very|too)\s+)*'
    r'(?:slowly|slower|quickly|quicker|faster|loudly|louder|softly|clearly)\b)'
    r'|\b(?:language|translate|translation|english|japanese|russian|spanish|french|german|chinese|korean)\b'
    r'|\b(?:reply|answer|respond|write|say)\b.{0,40}\bin\b|語|翻訳|通訳|[「」『』“”"\x60@#<>]'
    r'|https?://|www\.|(?:^|\s)\x27|\x27(?:$|\s)', re.I)
_JAPANESE_CUE = re.compile(r'です|ます|ません|だった|だよ|だね|教えて|ありがとう|こんにちは|こんばんは|'
                          r'おはよう|なぜ|なんで|どう(?:し|だ|な)|[ぁ-ゖ].+[はをが]\s*[?？]$')
_JP_NAME = re.compile(JAPANESE.pattern + '+')
_VOICE_NAMES = {'花音': 'Kanon', 'アイビススピーチ': 'AivisSpeech'}


def _english_words(text):
    if any(ch.isalpha() and not ch.isascii() for ch in text):
        return False
    words = re.findall(r'\b[A-Za-z]+\b', text)
    return any(w.islower() for w in words) and len({w.lower() for w in words} & _ENGLISH_CUES) >= 2


def clear_reply_language(comment):
    text = unicodedata.normalize('NFKC', comment)
    if _LANGUAGE_CONTEXT.search(text):
        return None
    if _JAPANESE_CUE.search(text) and all(JAPANESE.fullmatch(ch) for ch in text if ch.isalpha()):
        return 'ja'
    return 'en' if _english_words(text) else None


def normalize_voice_name(text, language):
    if language != 'en' or text.isascii():
        return text
    names = list(_JP_NAME.finditer(text))
    if len(names) != 1 or names[0][0] not in _VOICE_NAMES:
        return text
    start, end = names[0].span()
    before, after = text[:start], text[end:]
    if before[-1:].isalnum() or after[:1].isalnum():
        return text
    if not _english_words(before + ' ' + after):
        return text
    return before + _VOICE_NAMES[names[0][0]] + after


def readable(text, language):
    """Check scripts the selected phonemizer can read, preserving Latin model names."""
    if language == 'en' and text.isascii():
        return True
    has_japanese = bool(JAPANESE.search(text))
    if language == 'en' and has_japanese:
        return False
    for ch in text:
        if ch.isascii() or not ch.isalpha() or JAPANESE.fullmatch(ch):
            continue
        if 'LATIN' not in unicodedata.name(ch, ''):
            return False
    if language == 'en' or has_japanese:
        return True
    # A number, acronym or model ID can be a complete Japanese answer.
    token = text.strip(' .!?。！？')
    return (' ' not in token and (any(ch.isdigit() for ch in token) or token.isupper()))


def can_stream_reply_parts(parts, render_ratio):
    """Allow 20% headroom for synthesis when estimating each audio handoff."""
    if len(parts) < 2 or render_ratio is None:
        return False
    playable_chars = upcoming_chars = 0
    for previous, following in zip(parts, parts[1:]):
        playable_chars += len(previous)
        upcoming_chars += len(following)
        if render_ratio * upcoming_chars > 0.8 * playable_chars:
            return False
    return True


def first_spoken_clause(text, *, partial=False):
    """読点の前後が確かめられる先頭句。後続が引用・逆接なら全文で合成し直す。"""
    from ravora.voice_clauses import owner_clause_enabled
    head, comma, rest = text.partition('、')
    if (not comma or not 6 <= len(head) <= 20
            or re.search(r'[。！？!?「」『』“”"（）()〈〉【】…：:]', head)
            or re.match(r'(?:なるほど|そうだね|ええと|そうですね|そうなんだ|そうなのね)', head)):
        return None
    tail = rest.lstrip()
    if not re.search(r'(?:だね|だよね?|でしょ|かな|です(?:ね|よ)?|ます(?:ね|よ)?|'
                     r'よさそうね|いいわね?|にするね|好きよ|たいな|たいね|ないよ|ないわ|なのよ|なのね)$', head):
        # 本人用B3では語の途中を切らず、後続の内容が見えてから話題・条件の
        # まとまりもローカル合成へ渡す。確定文と別の分割になれば採用しない。
        if (not owner_clause_enabled() or text != head + comma + tail
                or len(tail.rstrip('。！？!?')) < (3 if partial else 4) or len(tail) > 72
                or not re.search(r'[一-龯ァ-ヶ]', head)
                or not re.search(r'(?:は|も|なら|とき|だと|だって|として|だったら|だったのに|から|たら|けど|のに|より|だし|ても|ので|よ|ね|わ)$', head)
                or re.search(r'[0-9０-９]|例えば|たとえば|それとも|もしくは|あるいは|まずは|最初に|ごめん|ありがとう', head)
                or re.match(r'[「『（(“"、。！？]', tail)):
            return None
    if (not partial and len(tail.rstrip('。！？!?')) < 4) or re.match(
            r'(?:って|と(?:い|言|思)|なんて|という|ではな|じゃな|けど|でも|ただし|いや|が[、。])', tail):
        return None
    return head + comma, tail


def japanese_reply_parts(text, *, spoken_host=False):
    """Keep quotations intact and join an introductory filler to its answer."""
    if spoken_host:
        from ravora.voice_clauses import short_lead_enabled
        if short_lead_enabled() and (parts := first_spoken_clause(text)):
            return list(parts)
    closing = {'「':'」', '『':'』', '（':'）', '(':')', '“':'”'}
    stack = []
    clause_start = 0
    for boundary in re.finditer(r'[「『（(“]|[」』）)”]|、|[。！？]+[」』）)”]*', text):
        token = boundary.group()
        if token in closing:
            stack.append(closing[token])
            continue
        for ch in token:
            if stack and ch == stack[-1]:
                stack.pop()
        if not stack and token == '、':
            # Coordinated subject/value phrases can stand on their own. Leave
            # introductory conditions, quotations and simple noun lists intact.
            lead = text[:boundary.end()]
            tail = text[boundary.end():].lstrip()
            # Keep the entire reply for validation. Only divide a complete, meaningful
            # clause once the host can hear it while the following clip is synthesized.
            if (spoken_host and len(text) >= 16 and 5 <= len(lead) <= 24 and len(tail) >= 5
                    and not re.search(r'[。！？「」『』（）]', lead)
                    and re.search(r'(?:じゃん|だね|だよ|だな|でしょ|だろう|だよね|かな|です|ます|だってば)、$', lead)
                    and not re.match(r'(?:って|と(?:い|言|思)|なんて|という)', tail)):
                return [lead, tail]
            if (re.fullmatch(r'[^、。！？「」『』（）]{1,10}[はが][^、。！？「」『』（）]{1,12}(?:で|だし|ですし)、', lead)
                    and re.match(r'[^、。！？「」『』（）]{1,10}[はが]', tail)):
                return [lead, tail]
        if stack or token[0] not in '。！？':
            continue
        lead = text[:boundary.end()]
        tail = text[boundary.end():].lstrip()
        if token[-1] in closing.values() and tail.startswith(('と','って','の','に','が','を','は')):
            continue
        sentence = text[clause_start:boundary.start()].strip()
        clause_start = boundary.end()
        if tail and sentence not in ('うん','はい','そうだね','なるほど','えっと'):
            return [lead, tail]
    return [text]


class RecordedReply:
    local = True

    def __init__(self, voice, text, wav, duration, mouth_plan=()):
        self.voice, self.text, self.wav, self.duration = voice, text, wav, duration
        self.mouth_plan = mouth_plan

    def create(self, text, output):
        if text != self.text:
            raise ValueError('WRONG_RECORDED_REPLY')
        Path(output).write_bytes(self.wav)
        return {'source': 'recorded-language-reply', 'duration': self.duration, 'mouth_plan': self.mouth_plan}


def _recording_path(reason, language, voice, text):
    if reason in CLARIFICATIONS or reason == 'voice_error':
        # A wording change must never reuse the old recording with a new caption.
        digest = hashlib.sha256(text.encode('utf-8')).hexdigest()[:16]
        return ASSETS / f'{voice}-{language}-{reason}-{digest}.wav'
    return ASSETS / f'{voice}-{reason}.wav'


def ray_v2_recording(voice, text):
    from .ray_v2_voice import recorded
    try:
        data, plan = recorded(text)
        with wave.open(io.BytesIO(data)) as wav:
            return RecordedReply(voice.voice,text,data,wav.getnframes()/wav.getframerate(),plan)
    except (OSError,ValueError,KeyError,EOFError,wave.Error):
        return voice


def fixed_reply(reason, language, original_voice):
    from .irodori_speech import IrodoriSpeech
    if language == 'ja' and isinstance(original_voice, IrodoriSpeech):
        text = (CLARIFICATIONS if reason in CLARIFICATIONS else FIXED)[reason][language]
        return text, original_voice.recorded(text)
    if reason in CLARIFICATIONS:
        text = CLARIFICATIONS[reason][language]
        if language != 'ja' or getattr(original_voice, 'voice', None) != 'ja-JP-Aivis-Kanon-Normal':
            return text, original_voice
    else:
        text = FIXED[reason][language]
    voice = original_voice.voice
    if language == 'ja' and getattr(original_voice,'ray_v2',False):
        clip = ray_v2_recording(original_voice,text)
        if isinstance(clip,RecordedReply):
            return text,clip
        # The previous clarification is still useful if the archive is missing.
    if getattr(original_voice, 'local', False) and re.fullmatch(r'[A-Za-z0-9_-]+', voice):
        return text, read_recording(original_voice, text, _recording_path(reason, language, voice, text))
    return text, original_voice


def read_recording(original_voice, text, path):
    try:
        if path.stat().st_size <= 882_044:
            data = path.read_bytes()
            with wave.open(io.BytesIO(data)) as f:
                frames = f.getnframes()
                rate = f.getframerate()
                if (rate in (24000,44100) and (f.getnchannels(), f.getsampwidth()) == (1, 2)
                        and 0 < frames <= 10*rate):
                    pcm = array.array('h', f.readframes(frames))
                    if len(pcm) == frames and max(map(abs, pcm)) > 64:
                        return RecordedReply(original_voice.voice, text, data, frames / rate)
    except (OSError, EOFError, wave.Error):
        pass
    return original_voice


def prepare_recorded_replies(language, voice):
    """Create missing clips outside playout and replace each complete WAV atomically."""
    if getattr(voice,'ray_v2',False):
        return  # These clips ship with the release. Never overwrite the shared voice.
    if not getattr(voice, 'local', False) or not re.fullmatch(r'[A-Za-z0-9_-]+', voice.voice):
        return
    kinds = list(FIXED)
    if language == 'ja' and voice.voice == 'ja-JP-Aivis-Kanon-Normal':
        kinds.extend(CLARIFICATIONS)
    for kind in kinds:
        text, existing = fixed_reply(kind, language, voice)
        if isinstance(existing, RecordedReply):
            continue
        ASSETS.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=ASSETS) as directory:
            path = Path(directory) / 'prepared.wav'
            voice.create(text, path)
            with wave.open(str(path)) as f:
                frames = f.getnframes()
                rate = f.getframerate()
                if rate not in (24000,44100) or (f.getnchannels(), f.getsampwidth()) != (1,2) or not 0 < frames <= 10*rate:
                    raise ValueError('INVALID_LANGUAGE_REPLY')
                pcm = array.array('h', f.readframes(frames))
                if len(pcm) != frames or max(map(abs, pcm)) <= 64:
                    raise ValueError('SILENT_LANGUAGE_REPLY')
            path.replace(_recording_path(kind, language, voice.voice, text))


def split_reply_audio(text, output, render):
    """Retry a rejected Japanese sentence once, withholding both halves until complete."""
    from ravora.adapters.errors import ProviderError
    from .ray_v2_voice import join_plans

    middle = len(text) // 2
    pauses = (m.end() for m in re.finditer(r'[、。！？）」』\s]', text)
              if len(text) // 3 <= m.end() <= 2 * len(text) // 3)
    cut = min(pauses, key=lambda i: abs(i-middle), default=middle)
    pcm = bytearray()
    stamps = []
    rate = None
    with tempfile.TemporaryDirectory(dir=output.parent) as directory:
        for i, part in enumerate((text[:cut], text[cut:])):
            path = Path(directory) / f'{i}.wav'
            stamp = render(part, path)
            with wave.open(str(path)) as wav:
                n = wav.getnframes()
                rate = rate or wav.getframerate()
                if (rate not in (24000,44100,48000) or (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (1,2,rate)
                        or not n or len(pcm) + 2 * n > 60 * 2 * rate):
                    raise ProviderError('INVALID_TTS_RESULT')
                data = wav.readframes(n)
                if len(data) != n * 2 or max(map(abs, array.array('h', data))) <= 32:
                    raise ProviderError('INVALID_TTS_RESULT')
                pcm.extend(data)
                stamps.append(dict(stamp,duration=n/rate))
        joined = Path(directory) / 'reply.wav'
        with wave.open(str(joined), 'wb') as wav:
            wav.setparams((1,2,rate,0,'NONE','not compressed'))
            wav.writeframes(pcm)
        joined.replace(output)
    return {'source': 'local-split-reply', 'duration': len(pcm)/(2*rate),'mouth_plan':join_plans(stamps)}
