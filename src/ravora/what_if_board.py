"""Interactive What-If Notebook board, dynamic stream headers, and zero-API CTA prompts."""
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import re
import threading

JST = timezone(timedelta(hours=9))


@dataclass(frozen=True)
class TopicPrompt:
    topic_id: str
    category: str
    title_ja: str
    title_en: str
    prompt_ja: str
    prompt_en: str
    starters_ja: tuple[str, str, str]
    starters_en: tuple[str, str, str]


PROMPTS: tuple[TopicPrompt, ...] = (
    TopicPrompt(
        topic_id='extra-key',
        category='technology',
        title_ja='キーボードに1個だけ謎キーを足すなら？',
        title_en='Add 1 magic key to your keyboard?',
        prompt_ja='「言い間違い取り消し」や「即コーヒー」など、1個だけ足せるなら何のキーにする？',
        prompt_en='If your keyboard had one extra magic key, what would it do?',
        starters_ja=('こんにちは！', '〇〇キーがほしい', '自己紹介して'),
        starters_en=('Hi Ray!', 'My magic key is...', 'Tell me about your tech'),
    ),
    TopicPrompt(
        topic_id='night-snack',
        category='food',
        title_ja='夜食は甘い派？しょっぱい派？',
        title_en='Late snack: sweet or savory?',
        prompt_ja='小腹がすいた時、つい手が伸びるのは甘いもの？しょっぱいもの？おすすめも教えて！',
        prompt_en='When hunger hits, do you go sweet or savory? Drop your go-to pick!',
        starters_ja=('甘い派！', 'しょっぱい派！', 'おすすめは〇〇'),
        starters_en=('Team Sweet!', 'Team Savory!', 'My go-to snack is...'),
    ),
    TopicPrompt(
        topic_id='undo-life',
        category='games',
        title_ja='現実世界に「1回だけやり直しボタン」があったら？',
        title_en='One real-life Undo button — when do you press it?',
        prompt_ja='1日1回だけ10秒前に戻れるボタン、どんな瞬間に使いたい？',
        prompt_en='You get one 10-second rewind per day. What do you save it for?',
        starters_ja=('こんにちは', '言い間違いに使う', 'ゲーム感覚で使う'),
        starters_en=('Hey Ray!', 'For awkward typos', 'For dropped food'),
    ),
    TopicPrompt(
        topic_id='dream-gadget',
        category='technology',
        title_ja='日常の道具に1つだけ新機能を足すなら？',
        title_en='Upgrade one everyday object?',
        prompt_ja='エレベーターの取り消しボタンや、温度が分かるマグカップ…何があったら嬉しい？',
        prompt_en='An elevator cancel button, a self-stirring mug... what tiny upgrade do you want?',
        starters_ja=('〇〇を改造したい', '2Dなの？3Dなの？', 'こんにちは！'),
        starters_en=('Upgrade my...', '2D or 3D avatar?', 'What TTS do you use?'),
    ),
    TopicPrompt(
        topic_id='boss-rule',
        category='games',
        title_ja='負けてる側だけ使える必殺ルールを考えよう',
        title_en='Invent a comeback rule for losing players',
        prompt_ja='ゲームでピンチの時に1回だけ使える逆転ルール、どんなのが面白いかな？',
        prompt_en='Design one fun comeback mechanic for whoever is behind in a game!',
        starters_ja=('〇〇ルールどう？', '好きなゲームは？', 'こんにちは！'),
        starters_en=('How about...', 'Hi Ray!', 'What games do you like?'),
    ),
    TopicPrompt(
        topic_id='weather-sound',
        category='music',
        title_ja='いちばん落ち着く環境音はどれ？',
        title_en='Best cozy background sound?',
        prompt_ja='雨音・焚き火・カフェのざわめき・キーボードの音…作業やリラックスに合うのは？',
        prompt_en='Rain, fireplace, cafe chatter, or mechanical keyboards — which sound calms you most?',
        starters_ja=('雨音が好き', 'キーボード音！', 'BGMの曲名は？'),
        starters_en=('Rain sounds!', 'Keyboard clicks', 'What is this BGM?'),
    ),
    TopicPrompt(
        topic_id='constellation',
        category='stargazing',
        title_ja='新しい星座を勝手に名付けるなら？',
        title_en='Name a brand-new constellation!',
        prompt_ja='夜空に自分だけの星座を1つ追加できるなら、どんな形と名前にする？',
        prompt_en='If you could draw one new constellation tonight, what shape and name would it have?',
        starters_ja=('〇〇座！', 'レイの自己紹介して', '初見です！'),
        starters_en=('The ... constellation!', 'First time here!', 'Hello Ray!'),
    ),
    TopicPrompt(
        topic_id='mini-habit',
        category='learning',
        title_ja='最近ちょっとハマってること・試したこと',
        title_en='One small thing you tried recently?',
        prompt_ja='飲み物、ゲーム、ツール、習慣…最近「これ良かった！」ってものはある？',
        prompt_en='A drink, game, tool, or tiny habit — what is one thing you enjoyed recently?',
        starters_ja=('最近〇〇にハマってる', 'こんにちは！', 'おすすめの話題ある？'),
        starters_en=('Lately I tried...', 'Hi from chat!', 'How fast do you reply?'),
    ),
)

_TRIVIAL = re.compile(
    r'^(?:hi+|hey+|hello+|yo+|sup|lol+|lmao|haha+|ok(?:ay)?|yes|no|gg|nice|cool|'
    r'こんにちは|こんばんは|おはよう|初見です|初見|やあ|おつ|わこつ|草+|笑+|うん|はい|なるほど)[!！。.?？\s]*$',
    re.I,
)


def dynamic_header(language='en', *, hour_jst=None, live=True):
    """Build a language- and time-appropriate stream header subtitle."""
    lang = 'ja' if str(language or '').startswith('ja') else 'en'
    if hour_jst is None:
        hour_jst = datetime.now(JST).hour
    if lang == 'ja':
        period = ('深夜雑談' if hour_jst < 5 or hour_jst >= 23
                  else '朝雑談' if hour_jst < 11
                  else 'お昼雑談' if hour_jst < 17
                  else '夜の雑談')
        return f'AI VTuber レイ · {period} · 声でお返事（日/英OK）'
    return 'AI VTuber Ray · Voice chat (EN/JP) · Say hi!'


def select_prompt(index=None, *, now=None):
    if index is not None:
        return PROMPTS[index % len(PROMPTS)]
    dt = datetime.fromtimestamp(now, JST) if now is not None else datetime.now(JST)
    # Rotate smoothly across 2-hour slots and days so adjacent slots have fresh topics.
    slot_index = (dt.toordinal() * 12 + (dt.hour // 2)) % len(PROMPTS)
    return PROMPTS[slot_index]


class WhatIfBoard:
    """Bounded, thread-safe on-air board for the active What-If prompt and viewer ideas."""

    def __init__(self, prompt=None, *, max_entries=3, now=None):
        self._lock = threading.Lock()
        self._prompt = prompt or select_prompt(now=now)
        self._entries: deque[tuple[str, str]] = deque(maxlen=max(1, max_entries))
        self._revision = 0

    @property
    def prompt(self) -> TopicPrompt:
        with self._lock:
            return self._prompt

    @property
    def revision(self) -> int:
        with self._lock:
            return self._revision

    def set_prompt(self, prompt: TopicPrompt):
        with self._lock:
            self._prompt = prompt
            self._entries.clear()
            self._revision += 1

    def rotate(self):
        with self._lock:
            idx = next((i for i, item in enumerate(PROMPTS) if item.topic_id == self._prompt.topic_id), -1)
            self._prompt = PROMPTS[(idx + 1) % len(PROMPTS)]
            self._entries.clear()
            self._revision += 1
            return self._prompt

    def record_viewer_idea(self, author: str, text: str) -> bool:
        """Accept a non-trivial viewer comment as a concise board entry."""
        cleaned = ' '.join((text or '').split()).strip()
        name = ' '.join((author or '').split()).strip()[:24] or 'Viewer'
        if len(cleaned) < 4 or _TRIVIAL.fullmatch(cleaned):
            return False
        if cleaned.endswith(('?', '？')) and len(cleaned) < 28:
            # Pure short questions to Ray are better left in chat than pinned as ideas.
            return False
        snippet = cleaned if len(cleaned) <= 56 else cleaned[:55].rstrip() + '…'
        with self._lock:
            if self._entries and self._entries[-1] == (name, snippet):
                return False
            self._entries.append((name, snippet))
            self._revision += 1
            return True

    def snapshot(self, language='en'):
        lang = 'ja' if str(language or '').startswith('ja') else 'en'
        with self._lock:
            p = self._prompt
            entries = tuple(self._entries)
        if lang == 'ja':
            return {
                'topic_id': p.topic_id,
                'category': p.category,
                'title': p.title_ja,
                'prompt': p.prompt_ja,
                'starters': p.starters_ja,
                'entries': entries,
            }
        return {
            'topic_id': p.topic_id,
            'category': p.category,
            'title': p.title_en,
            'prompt': p.prompt_en,
            'starters': p.starters_en,
            'entries': entries,
        }
