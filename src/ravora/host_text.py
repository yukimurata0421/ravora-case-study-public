"""Answer public character questions and attach the spoken referent of host follow-ups."""
import hashlib
import re
import tempfile
import unicodedata
from pathlib import Path

from . import ray_self_disclosure as persona
from . import spoken_language as voice_assets

KANON = 'ja-JP-Aivis-Kanon-Normal'
COMPETITION_ACTION = '外したところを見返すよ。次に試す手がかりを一つ変えたいんだ。'
TEXT_INPUT = '今は文字で届いてるよ。声は聞いてないよ。'
ENGINE = persona.VOICE_JA + 'だよ。'
FORMAT = re.compile(r'(?:短い?)?(?:一|1)文(?:だけ)?で')
FOLLOW = re.compile(
    r'(?:(?:それは|そう思うのは)?(?:なんで|なぜ|どうして)(?:なの|そう思うの|その相手なの)?|'
    r'理由(?:は|を教えて)|何がそんなに(?:楽しいの|好きなの)|'
    r'(?:たとえば|例えば)(?:[、, ]*(?:どんな(?:時|場面|とき)|どういうこと))?|'
    r'(?:それが分かる|具体的な)場面を(?:一つ|ひとつ)?(?:想像して|教えて)|具体的には)')
_ACTION = re.compile(r'(?:レイは)?負けた(?:直後|とき|時)(?:に|は)?(?:まず|最初に)?何を(?:する|したい)(?:の)?|'
                     r'(?:レイは)?負けた(?:とき|時|直後)に(?:まず|最初に)(?:やりたくなる|する)ことは')
_HEAR = re.compile(r'(?:画面越しに)?(?:今の|いまの)?(?:私の|僕の|ぼくの)?声(?:は|が)?聞こえ(?:る|てる|ている)(?:の)?'
                   r'(?:[?。!、\s]+(?:今は)?(?:文字|テキスト)で(?:送ってる|送っている|送った)(?:よ)?)?')
_ENGINE = re.compile(r'(?:Ray|レイ)の日本語の声を作っている(?:音声)?合成エンジンの名前は', re.I)


def clean(question):
    return unicodedata.normalize('NFKC', question).strip().rstrip('？！?!。! ').strip()


def single_sentence(question):
    return bool(FORMAT.search(question) and not re.search(r'から|その後|続けて|前に', question))


def first_sentence(text):
    depth = 0
    for index, char in enumerate(text):
        if char in '「『（(':
            depth += 1
        elif char in '」』）)':
            depth = max(0, depth-1)
        elif not depth and char in '。！？!?':
            return text[:index+1]
    return text


def character_answer(question, recent, *, luna=False):
    """Only exact, unambiguous public requests can release a stored answer."""
    q = clean(question)
    if single_sentence(q):
        q = FORMAT.sub('', q, count=1)
    if _ACTION.fullmatch(q):
        return COMPETITION_ACTION
    if _HEAR.fullmatch(q):
        return TEXT_INPUT
    if _ENGINE.fullmatch(q):
        return ENGINE
    if not voice_assets.JAPANESE.search(q):
        return ''
    _, lines = persona.disclosure(q, recent, 'ja',luna=luna)
    return lines[0] if lines else ''


def anchored_history(question, recent):
    """Walk back through consecutive follow-ups to the answer that started them."""
    if not FOLLOW.fullmatch(clean(question)):
        return []
    start = len(recent)
    while start >= 2:
        (q_role, q), (a_role, answer) = recent[start-2:start]
        if (q_role, a_role) != ('user', 'model') or not q or not answer:
            return []
        start -= 2
        if not FOLLOW.fullmatch(clean(q)):
            return recent[start:]
    return []


def direction(question, anchor):
    if single_sentence(question):
        return ('Reply in exactly one complete Japanese sentence containing the requested answer. '
                'Do not append a separate reason or a question.')
    if anchor:
        return ('The supplied dialogue starts with the original question and the answer the host heard. '
                'Resolve this follow-up against that answer and its selected subject. Begin immediately with '
                'one new specific cause or an imagined scene, as requested. Keep the subject through successive follow-ups.')
    if '負けず嫌い' in question:
        return persona._CARDS['competition'] + ' Answer the actual question, including whom if requested.'
    return ('Begin with a useful answer; a short lead is welcome if it carries the answer. '
            'For an invention, give a playable rule using the requested objects. '
            'If asked for an example, supply an actual example. Add at most one detail when it helps.')


def public_lines():
    lines = [COMPETITION_ACTION, TEXT_INPUT, ENGINE]
    for languages in persona._OPENINGS.values():
        lines.extend(languages.get('ja', ()))
    for details in persona._DETAILS.values():
        for pairs in details.values():
            lines.extend(pair[0] for pair in pairs)
    return tuple(dict.fromkeys(lines))


def recording_path(voice, text):
    digest = hashlib.sha256(text.encode()).hexdigest()
    return voice_assets.ASSETS / f'{voice.voice}-host-{digest}.wav'


def recorded(voice, text):
    from .irodori_speech import IrodoriSpeech
    if isinstance(voice, IrodoriSpeech):
        return voice.recorded(text) if text in public_lines() else voice
    if not getattr(voice, 'local', False) or voice.voice != KANON or text not in public_lines():
        return voice
    if getattr(voice,'ray_v2',False):
        return voice_assets.ray_v2_recording(voice,text)
    return voice_assets.read_recording(voice, text, recording_path(voice, text))


def prepare(voice):
    """Prepare the finite public character catalog on a local voice worker before use."""
    if voice.voice != KANON or not getattr(voice, 'local', False):
        raise ValueError('LOCAL_KANON_REQUIRED')
    voice_assets.ASSETS.mkdir(parents=True, exist_ok=True)
    for line in public_lines():
        if recorded(voice, line) is not voice:
            continue
        with tempfile.TemporaryDirectory(dir=voice_assets.ASSETS) as temp:
            path = Path(temp)/'line.wav'
            voice.create(line, path)
            if voice_assets.read_recording(voice, line, path) is voice:
                raise ValueError('INVALID_HOST_RECORDING')
            path.replace(recording_path(voice, line))
