"""日本語の参加企画。進行と画面の書き込みは LiveProgram の送出スレッドだけが行う。"""
from collections import Counter, deque
from dataclasses import dataclass
import logging
import sqlite3
import re
import time
import unicodedata

from ravora.desk_decision import Cue, Decision, DeskTurn, RANKS, VERDICTS, eligible
from ravora.desk_bank import DB_NAME, History, lineup, plan
from ravora.japanese_speech import style_marks
from ravora.ray_character import CharacterOpening
from ravora.settings import SettingsError

# 全角記号は viewer で正規化する。日常の報告や「でも」だけでは案件にしない。
JUDGE_REQUEST = re.compile(r'(?:!judge\s+|(?:判定|相談|ジャッジ)\s*:\s*)(.+)', re.I)
APPEAL = re.compile(r'(?:控訴|再審)(?:します)?(?:[!。]|\s*:\s*.+)?')
ADD = re.compile(r'([\wー・＋+]{1,12}?)(?:も|を)(?:入れて|追加して|追加|入れよう)[!。?]*')
RANK = re.compile(r'(?<![a-zA-Z])([SABCF])(?![a-zA-Z])', re.I)
QUESTIONS = ('みんななら、これを許す？', 'この判決に異議ある？', 'どこまでならセーフだと思う？', 'みんななら何て判決を出す？')
NEWS_MINUTES = 50
JUDGE_MINUTES = 10
ARTICLE_GRACE = 180
NEWS_WAIT = 45
SIGNOFF_SECONDS = 24
LAST_ITEM_SECONDS = 22  # 終盤は短い常備判定だけを使う。
TIER_GUIDE = '異議は「それは絶対S」みたいにチャットで教えてね。'
JUDGE_GUIDE = 'AIジャッジは「相談」、コロン、相談内容の順で送ってね。'


def program_mode(config, language='ja'):
    if language != 'ja':
        return None
    mode = config.get('twitch_live', {}).get('ja_program', 'news')
    if mode not in ('news', 'judge', 'tier', 'hybrid', 'news_tier'):
        raise SettingsError('INVALID_JA_PROGRAM')
    return None if mode == 'news' else mode


@dataclass(frozen=True)
class DeskOpening(CharacterOpening):
    desk_turn: DeskTurn = None

    @property
    def message(self):
        return 'Ray is presenting a desk segment. There is no new viewer message.'


@dataclass(frozen=True)
class Card:
    kind: str
    title: str
    item: str
    label: str
    result: str = ''
    board: tuple[tuple[str, str], ...] = ()
    total: int = 0
    rule: str = ''
    music: bool = False
    question: str = ''
    accepting_cases: bool = True


@dataclass(frozen=True)
class Move:
    item: str
    before: str
    after: str
    kind: str


def grade_options(items, placed, item):
    # 持ち込みを消しても、元の10件だけでSとFが一つ以上残るようにする。
    others = {k: v for k, v in placed.items() if k != item}
    left = len(items.keys() - others.keys() - {item})
    counts = Counter(others.values())
    base = {v for k, v in others.items() if k in items}
    options = []
    for rank in RANKS:
        missing = {'S', 'F'} - base
        if item in items:
            missing.discard(rank)
        if len(missing) > left:
            continue
        if counts[rank] >= 4 or (rank in 'AB' and counts['A'] + counts['B'] >= 6):
            continue
        options.append(rank)
    return tuple(options)


def editorial_options(items, placed, item, options):
    """通常判定が予備判定から三段以上逆転するのを防ぐ。異議・持ち込みは別に審議する。"""
    # S と F を最後に無理やり付けずに済むよう、残りの品で両端を埋められるかも見る。
    def fits(name, rank):
        return abs(RANKS.index(items[name][0]) - RANKS.index(rank)) <= 2

    missing = {'S','F'} - {v for k,v in placed.items() if k in items}
    remaining = items.keys() - placed.keys() - {item}
    possible = {r for r in missing if any(fits(k,r) for k in remaining)}
    nearby = tuple(r for r in options if fits(item,r))
    return tuple(r for r in nearby if missing - {r} <= possible) or nearby or options


class DeskShow:
    @classmethod
    def for_slot(cls, stack, state, mode, window):
        try:
            selected = plan(state, window.start, mode, now=time.time())
        except (sqlite3.Error, OSError) as exc:
            logging.warning('DESK_BANK_LOCAL %s', type(exc).__name__)
            return cls(mode, window.start, window.end)
        if selected.relaxed:
            logging.warning('DESK_STOCK_COOLDOWN_RELAXED count=%d', len(selected.relaxed))
        history = History(state/DB_NAME, window.start)
        stack.callback(history.close)
        return cls(mode, window.start, window.end, selected=selected, records=history)

    def __init__(self, mode, start, end, *, clock=None, selected=None, records=None):
        if mode not in ('judge', 'tier', 'hybrid', 'news_tier') or end <= start:
            raise ValueError('INVALID_DESK_SHOW')
        self.mode, self.start, self.duration, self.clock = mode, start, end-start, clock or time.time
        self.board_index = 0
        self.last_board_seconds = 0
        deck = selected or lineup(start, mode)[1]
        self.themes, self.cases = deck.themes, deck.cases
        self.extra_themes, self.extra_cases = deck.extra_themes, deck.extra_cases
        self.records = records
        self.tier_started = deck.tier_started
        self.judge_seconds = deck.judge_seconds
        self.judge_started = None
        self.news_waiting = None
        self.last_reply = self.last_question = -float('inf')
        self.styles = deque(maxlen=3)
        self.closing = False
        self.case_index = 0
        self.appeals = {}
        self.last_case = None
        self.wait_until = 0
        self.music_at = float('inf')
        self.offered = None
        self.removal_revision = 0
        self._start('judge' if mode == 'judge' else 'tier')

    @property
    def now(self):
        return max(0., self.clock() - self.start)

    @property
    def participating(self):
        return self.now - self.last_reply < 180

    def wants_question(self, *, news=False):
        if self.mode != 'news_tier':
            return True
        # 一問ごとに自己回答と待ち時間が伴う。反応のない間も参加の入口は定期的に残す。
        interval = (60 if news else 45) if self.participating else (180 if news else 120)
        return self.now - self.last_question >= interval

    def question_played(self):
        self.last_question = self.now
        return 15 if self.participating else 6

    def news_end_reason(self, series, *, preparing=False):
        """送出中の発話は切らない。読み始めた記事には最大3分の猶予をとる。"""
        now = self.now
        if not series:
            if not preparing or now >= NEWS_MINUTES * 60:
                return 'no_series'
            if self.news_waiting is None:
                self.news_waiting = now
            return 'news_wait' if now - self.news_waiting >= NEWS_WAIT else ''
        if now >= NEWS_MINUTES * 60:
            if not series.reading or not series.read_index:
                return 'article_boundary'
            if now >= NEWS_MINUTES * 60 + ARTICLE_GRACE:
                return 'paragraph_boundary'
        if self.news_waiting is not None and now - self.news_waiting >= NEWS_WAIT:
            return 'news_wait'
        return ''

    @property
    def accepting_cases(self):
        return self.mode != 'news_tier' or (self.judge_seconds < JUDGE_MINUTES * 60
                                           and not self.closing and self.duration - self.now > SIGNOFF_SECONDS)

    def sync(self):
        """最後の発話と質問待ちが終わるまで、同じ表で異議・持ち込みを受ける。"""
        if self.now < max(self.next_auto, self.wait_until) or self.now >= self.duration:
            return
        if self.kind == 'tier' and not self.remaining:
            if self.mode == 'news_tier' and self.duration - self.now < SIGNOFF_SECONDS + 2 * LAST_ITEM_SECONDS:
                return
            self.board_index += 1
            self.last_board_seconds = self.now - self.began
            if self.mode == 'hybrid' and (self.board_index % 2 or self._short_tail()):
                self._start('judge')
            else:
                self._start('tier')
        elif (self.kind == 'judge' and self.mode == 'hybrid' and self.stock_count >= 4
              and not self._short_tail()):
            self._start('tier')

    def _short_tail(self):
        return self.duration - self.now < self.last_board_seconds

    def _start(self, kind):
        self.kind, self.began = kind, self.now
        if self.board_index >= len(self.themes) and self.extra_themes:
            self.themes = (*self.themes,*self.extra_themes)
            self.extra_themes = ()
        self.theme, self.rule, entries = self.themes[self.board_index % len(self.themes)]
        self.recent = {}
        self.question = ''
        self.items = {item: (rank, reason) for item, rank, reason in entries}
        self.placed = {}
        self.history = []
        self.current_stock = None
        self.additions = {}
        self.last_case = self.focus = self.offered = None
        self.next_auto = self.now
        self.music_at = float('inf')
        self.stock_count = 0
        self.appeals = {owner: entry for owner, entry in self.appeals.items() if entry[3] >= self.now}

    @property
    def remaining(self):
        return tuple(item for item in self.items if item not in self.placed)

    def remove_deleted(self, inbox):
        # 一度確定したチャットのお題も削除通知後には持ち越さない。
        if self.removal_revision == inbox.removal_revision:
            return
        self.removal_revision = inbox.removal_revision
        for owner, (_, _, origin, _, _) in tuple(self.appeals.items()):
            if inbox.removed_turn(origin):
                del self.appeals[owner]
        if self.last_case and any(inbox.removed_turn(t) for t in self.last_case[1]):
            self.last_case = None
        for item, origin in tuple(self.additions.items()):
            if inbox.removed_turn(origin):
                del self.additions[item], self.placed[item]
                self.recent.clear()
                self.styles.clear()
                self.question = ''
                self.history = [move for move in self.history if move.item != item]
                if self.focus == item:
                    self.focus = None

    def _tier(self, item, *, kind='tier', owner='', comment='', proposed=''):
        before = self.placed.get(item, '')
        options = grade_options(self.items, self.placed, item)
        if kind == 'tier':
            options = editorial_options(self.items, self.placed, item, options)
        rank, reason = self.items.get(item, ('B', '途中からでもこの表に割り込める意外性は好き'))
        if kind == 'objection':
            rank = proposed or before or rank
            if item in self.items and rank != self.items[item][0]:
                reason = f'「{item}」の見方を、{self.rule}という点でもう一度考えたよ'
        if rank not in options:
            rank = before or min(options, key=lambda r: abs(RANKS.index(r) - RANKS.index(rank)))
            reason = f'「{item}」は今の顔ぶれで、{self.rule}を重視して考えたよ'
        if kind == 'objection':
            options = tuple(r for r in options if r in (rank, before)) if proposed else options
            lead = f'{item}の異議、聞こう！'
            second = 'その一押しで見方が変わったよ。' if rank != before else 'そこは譲れないよ。'
        else:
            first = not self.placed
            lead = (f'勝手にティア表、{self.theme}！まずは{item}。' if first and not owner
                    else f'持ち込みの{item}、いくよ！' if owner else f'次は、{item}！')
            if (first and not owner and self.mode == 'news_tier' and self.offered != item
                    and self.duration - self.now >= SIGNOFF_SECONDS + 2 * LAST_ITEM_SECONDS):
                guide = TIER_GUIDE + (JUDGE_GUIDE if self.accepting_cases else '')
                lead = f'勝手にティア表、{self.theme}！{guide}まずは{item}。'
            second = f'決め手は、{self.rule}ってところ。'
        if rank == before and item not in self.items:
            reason = '今の並びを動かすほどの決め手がまだ足りない'
        remaining = tuple(k for k in self.remaining if k != item)
        question = ('これで表が完成！一番動かしたいのはどれ？' if not remaining and item in self.remaining
                    else 'みんななら何ランクにする？' if kind == 'tier' else '')
        ask_listener = kind == 'tier' and self.wants_question()
        return Cue(kind, item, lead, options, Decision(rank, (reason+'。', second)),
                   theme=self.theme, rule=self.rule, board=tuple(self.placed.items()), remaining=remaining,
                   before=before, comment=comment, owner=owner, origin=self.additions.get(item, ''),
                   question=question if ask_listener else '', ask_listener=ask_listener,
                   recent_style=tuple(mark for marks in self.styles for mark in marks),
                   recent=tuple((key, self.placed[key], remark) for key, remark in list(self.recent.items())[-3:]))

    def _case(self, item, verdict, reason, tip, *, owner='', appeal='', origin=''):
        if appeal:
            lead = '控訴は一度だけ、聞くよ。'
            verdict = 'GRAY_SAFE' if '疲れ' in appeal and verdict in ('GUILTY', 'REJECT') else verdict
        else:
            lead = 'その件、私が裁くよ！' if owner else '本日の相談。' + item
        lines = (reason+'。', {
            'GUILTY': 'そこを見逃したら次も同じ言い訳が通っちゃうよ。',
            'NOT_GUILTY': 'ここで罪にしたら、楽しむ余地まで消えちゃうよ。',
            'GRAY_SAFE': 'もう一歩先まで許すつもりはないからね。',
            'REJECT': 'その理屈で押し切ろうとしたところは見逃せないよ。',
        }[verdict], tip+'。')
        return Cue('appeal' if appeal else 'judge', item, lead, tuple(VERDICTS), Decision(verdict, lines),
                   before=self.appeals[owner][1] if appeal else '', comment=appeal, owner=owner, origin=origin,
                   question='' if appeal else QUESTIONS[self.case_index % len(QUESTIONS)])

    def _signoff(self, left):
        # 読み直すのは実際に発表した常備項目だけ。投稿や未確定の候補は使わない。
        if left < 5:
            return None
        text = 'ありがとう、またね！'
        if left >= 10:
            text = '今夜はここまで。最後まで聞いてくれてありがとう。またね！'
        if left >= 18:
            placed = [item for item in self.items if item in self.placed]
            if placed:
                best = min(placed, key=lambda item: RANKS.index(self.placed[item]))
                recap = f'「{self.theme}」では、{best}が{self.placed[best]}ランクだったね。'
                text = recap + text
        return DeskOpening('human_emotions', desk_turn=DeskTurn(Cue('closing', '', text, (), None), local=True))

    def offer(self):
        now = self.now
        if self.mode == 'news_tier':
            if self.closing:
                return None
            left = self.duration - now
            if left <= SIGNOFF_SECONDS:
                return self._signoff(left)
            if left < SIGNOFF_SECONDS + LAST_ITEM_SECONDS:
                return None
        if now < max(self.next_auto, self.wait_until) or now + 40 > self.duration:
            return None
        if self.kind == 'judge':
            if self.case_index >= len(self.cases) and self.extra_cases:
                self.cases = (*self.cases,*self.extra_cases)
                self.extra_cases = ()
            cue = self._case(*self.cases[self.case_index % len(self.cases)])
        elif self.remaining:
            cue = self._tier(self.remaining[0])
        else:
            return None
        # A cancelled or uncertain stock request never causes another model dispatch for this item.
        turn = DeskTurn(cue, local=self.offered == cue.item or (not cue.judge and now+100 > self.duration))
        return DeskOpening('human_emotions', desk_turn=turn)

    def viewer(self, row):
        if self.closing or row['source'] != 'twitch' or row.get('reply_kind') == 'group':
            return None
        owner = row['viewer']
        if not owner:
            return None
        text = unicodedata.normalize('NFKC', row['comment']).strip()
        if not eligible(text):
            return None
        if match := JUDGE_REQUEST.fullmatch(text):
            return self._viewer_case(owner, match[1].strip()) if self.accepting_cases else None
        if APPEAL.fullmatch(text):
            if owner not in self.appeals:
                return None
            item, verdict, origin, expires, _ = self.appeals[owner]
            if expires >= self.now:
                why = ('疲れていた事情は一回分の猶予に入れよう' if '疲れ' in text and verdict in ('GUILTY', 'REJECT')
                       else 'その反論だけでは、最初の決め手までは変わらない')
                return DeskTurn(self._case(item, verdict, why, 'この一件はこれでおしまい', owner=owner,
                                           appeal=text, origin=origin))
            return None
        if self.kind == 'tier':
            if match := ADD.fullmatch(text):
                item = match[1]
                if (item.casefold() in {k.casefold() for k in (*self.items, *self.placed)}
                        or not eligible(item) or len(self.additions) >= 2):
                    return None
                return DeskTurn(self._tier(item, kind='add', owner=owner))
            ranks = RANK.findall(text.upper())
            if ranks or re.search('異議|おかしい|上げて|下げて|低すぎ|高すぎ', text):
                candidates = set(self.placed)
                if self.focus:
                    candidates.add(self.focus)
                targets = [k for k in candidates if k.casefold() in text.casefold()]
                if len(targets) == 1:
                    item = targets[0]
                elif not targets and re.match(r'^(?:それ|これ|今の|絶対|異議|[SABCF](?:だ|で|に|!|$))', text):
                    item = self.focus
                else:
                    return None
                if item:
                    proposed = ranks[-1] if ranks and ranks[-1] != self.placed.get(item) else ''
                    return DeskTurn(self._tier(item, kind='objection', owner=owner, comment=text, proposed=proposed))
        return None

    def _viewer_case(self, owner, item):
        if not eligible(item) or not re.search(r'[ぁ-んァ-ヶ一-龯]', item):
            return None
        verdict, reason, tip = next(((v, r, t) for key, v, r, t in (
            ('ポテチ2袋', 'GUILTY', '二袋目を開ける前に一旦止まる機会があったよね', '次は一袋をお皿に出そう'),
            ('放置', 'GUILTY', '待つ側にはいつ返事が来るか見えないよ', '先に短い一言だけ返そう'),
            ('買', 'GRAY_SAFE', '欲しい気持ちと今すぐ必要な理由は別々に数えるよ', '明日も欲しければ使い道を一つ決めよう'),
        ) if key in item), ('GRAY_SAFE', '一回の寄り道くらいは大目に見たい', '次の自分に手間だけは残さないでね'))
        return DeskTurn(self._case(item, verdict, reason, tip, owner=owner))

    def begin(self, turn):
        if turn and turn.closing:
            self.closing = True
            self.question = ''
            return
        if self.mode == 'news_tier' and turn and turn.cue.judge:
            self.judge_started = self.now
        if turn is None and self.kind == 'tier':
            # 雑談の字幕に前の判決を重ねない。本人の控訴権は期限まで残す。
            self.last_case = None
        if turn and not turn.cue.owner:
            self.offered = turn.cue.item
            self.next_auto = self.now + (50 if turn.cue.judge else 0 if self.mode == 'news_tier' else 12)
            self.music_at = float('inf')
        if turn and not turn.cue.judge:
            self.focus = turn.cue.item

    def announce(self, turn, turn_id):
        """Called only after the complete, matching decision clip was written."""
        if turn.announced or not turn.decision:
            return
        cue, value = turn.cue, turn.decision.value
        if value not in cue.allowed:
            return
        context = self.current_stock
        if cue.judge:
            appeal = cue.kind == 'appeal'
            if appeal:
                old = self.appeals.pop(cue.owner, None)
                if not old or old[2] != cue.origin:
                    return
                context = old[4]
            elif cue.owner:
                self.appeals[cue.owner] = cue.item, value, turn_id, self.now + 120, context
            else:
                self.stock_count += 1
                self.case_index += 1
            label = ('控訴棄却' if value == cue.before else '逆転判決') if appeal else '視聴者の相談' if cue.owner else '本日の相談'
            sources = tuple(x for x in (cue.origin, turn_id if cue.owner else '') if x)
            self.last_case = Card('judge', 'AIジャッジ', cue.item, label, VERDICTS[value]), sources, self.now
        else:
            if (cue.board != tuple(self.placed.items()) or cue.theme != self.theme
                    or value not in grade_options(self.items, self.placed, cue.item)):
                return
            if cue.kind == 'add':
                self.additions[cue.item] = turn_id
            self.placed[cue.item] = value
            self.history.append(Move(cue.item, cue.before, value, cue.kind))
            self.focus = cue.item
            self.last_case = None
            self.recent.pop(cue.item, None)
            if cue.kind == 'tier' and not self.additions:
                self.recent[cue.item] = ''.join(turn.decision.lines)
            self.question = ''
        turn.announced = True
        if not cue.owner:
            self.current_stock = cue.item if cue.judge else self.theme
        if self.records:
            if cue.owner:
                # 投稿本文・持ち込み語は保存しない。控訴は最初の相談時の話題に帰属させる。
                self.records.record(context, cue.kind, cue.owner)
            else:
                self.records.record(self.current_stock)

    def finish(self, turn, played):
        if turn and turn.closing:
            return
        if turn and turn.cue.judge and self.judge_started is not None:
            elapsed = max(0., self.now - self.judge_started)
            self.judge_started = None
            self.judge_seconds += elapsed
            if self.records:
                self.records.judged(elapsed)
        if turn and turn.announced:
            # 声の終端を起点にする。完走した表は少し長く残す。
            completed = not turn.cue.judge and not self.remaining
            pause = 30 if completed else 12
            asked = played and bool(turn.question)
            if not turn.cue.judge and self.mode == 'news_tier':
                if completed:
                    pause = 24 if self.participating else 10
                elif asked:
                    pause = 12 if self.participating else 6
                else:
                    pause = 6 if self.participating else 3
            self.wait_until = self.now + pause
            self.music_at = self.now + (12 if turn.cue.judge else 0)
            if not turn.cue.judge and played and turn.cue.item == self.focus:
                self.question = turn.question
                if asked:
                    self.question_played()
                if turn.cue.kind == 'tier' and not self.additions:
                    self.styles.append(style_marks(''.join((*turn.decision.lines, *turn.decision.after))))
        elif turn and not turn.cue.owner:
            self.next_auto = self.now + (12 if not played else 40)

    def snapshot(self, turn=None):
        cue = turn.cue if turn else None
        pending = bool(turn and not turn.announced)
        music = not cue and self.music_at <= self.now < max(self.next_auto,self.wait_until)
        if pending and cue.judge:
            label = '控訴審' if cue.kind == 'appeal' else '視聴者の相談' if cue.owner else '本日の相談'
            return Card('judge', 'AIジャッジ', cue.item, label)
        if self.last_case and (self.kind == 'judge' or (cue and cue.judge) or (not cue and self.now - self.last_case[2] < 25)):
            # 予定時刻を過ぎても、次の相談が実際に始まるまで前の判決に戻さない。
            if self.kind == 'judge' and not cue and self.music_at <= self.now:
                return Card('judge', 'AIジャッジ', '次に裁いてほしいこと、ある？', '相談受付中', music=True)
            return self.last_case[0]
        if self.kind == 'judge':
            return Card('judge', 'AIジャッジ', '日常の小さな言い訳、募集中。', '相談受付中')
        move = self.history[-1] if self.history else None
        item = cue.item if pending else move.item if move else self.remaining[0]
        label = '審議中' if pending else '次のお題' if not move else '表が完成' if not self.remaining else '判定'
        result = '' if pending or not move else move.after
        if pending and cue.kind != 'tier':
            label = '異議あり' if cue.kind == 'objection' else '持ち込み'
        elif not pending and move and move.before:
            label = '据え置き' if move.before == move.after else '再評価'
            result = move.before+' → '+move.after
        return Card('tier', self.theme, item, label, result, tuple(self.placed.items()),
                    len(self.items)+len(self.additions), self.rule, music, self.question if music else '',
                    self.accepting_cases)
