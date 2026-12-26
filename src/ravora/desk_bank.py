"""日本語参加企画の候補と反応集計。外部の文字列を発話や判定の入力に使わない。"""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime
import json
import logging
from random import Random
import sqlite3

from ravora.database import Connection
from ravora.desk_catalog import SPECIALS, catalog, specials
from ravora.twitch_schedule import JST
from ravora.world_sources import key

LOG = logging.getLogger(__name__)
DAY = 86400
COOLDOWN = {'tier': 14, 'judge': 30}
DB_NAME = 'desk_topics.sqlite3'
# 順に、身近さ（25）、意見の割れやすさ（25）、参加しやすさ（20）。編集時の初期値。
# 外部からは完全一致した話題だけを使う。数字、固有名詞、投稿本文を追加しない。
GROUPS = {
    '交流': (25,25,20,'既読スルー 既読無視 スタンプ 返信 LINE グループLINE 待ち合わせ 遅刻'),
    '菓子': (24,23,20,'お菓子 チョコ チョコレート バレンタイン ホワイトデー ポテチ アイス プリン'),
    '主食': (25,22,20,'新米 お米 米 おにぎり お弁当 カップ麺 ラーメン 夜食 パン 朝ごはん'),
    '総菜': (23,23,19,'コンビニ 半額 おでん 肉まん 餃子 からあげ 焼き鳥 おかず 惣菜'),
    '飲料': (24,23,19,'コーヒー 紅茶 麦茶 炭酸水 ココア 喫茶店 カフェ 飲み物'),
    '外食': (23,24,20,'ランチ 寿司 焼肉 回転寿司 外食 うどん 出前 食べ放題'),
    '休日': (25,22,20,'休日 三連休 3連休 連休 大型連休 ゴールデンウィーク 夏休み 日曜日 週末 映画'),
    '趣味': (22,23,19,'趣味 読書 ゲーム実況 ギター 筋トレ 散歩 編み物 カメラ 釣り 語学'),
    '睡眠': (25,23,20,'二度寝 寝坊 睡眠 目覚まし 月曜日 眠い お昼寝 早起き'),
    '家事': (25,24,20,'家事 洗濯 大掃除 洗い物 洗濯物 引っ越し 新生活 掃除'),
    '移動': (24,21,19,'旅行 通勤 帰省 新幹線 待ち時間 電車 旅行準備'),
    '買物': (25,24,20,'ブラックフライデー セール ポイント 福袋 初売り 買い物 ボーナス 給料日 サブスク'),
    '机': (22,22,19,'在宅勤務 テレワーク キーボード イヤホン デスク モニター マウス'),
    '開発': (19,24,18,'プログラミング アップデート 仕様変更 バグ ショートカットキー 通知'),
    '遊び': (23,22,20,'ゲーム カラオケ 夏祭り ボードゲーム トランプ お祭り'),
    '音': (23,22,18,'音楽 BGM 作業用BGM 雨音 アラーム ヘッドホン'),
    '小物': (23,21,19,'文房具 充電器 財布 忘れ物 マイバッグ ホテル'),
    '天気': (24,21,20,'初雪 雪 梅雨 梅雨入り 梅雨明け 雨 花粉 花粉症 衣替え 真夏日 こたつ'),
    '季節': (25,21,20,'年末 年始 年末調整 正月 年末年始 お正月 花見 お花見 桜 春休み 紅葉'),
    '空想': (20,25,20,'無人島 超能力 未来 猫の日 タイムマシン 魔法'),
}
ALIASES = {key(word): group for group, (*_, words) in GROUPS.items() for word in words.split()}
FEATURES = {key(word): line.split()[1] for words, line, _ in SPECIALS for word in words.split()}
ALIASES.update({word: specials()[title][0].group for word, title in FEATURES.items()})
SEASONS = ('正月 初雪 冬','バレンタイン こたつ 冬','花粉 春 新生活','新生活 花見 春',
           '連休 旅行','梅雨 雨','夏 真夏','夏 帰省','月見 秋','秋 読書','セール 紅葉','年末 大掃除 冬')

# 行事や季節を明示する回は時期が合うものから出す。
CALENDAR = {
    '正月': (12,1), '福袋': (12,1), '年末': (12,), '初雪': (11,12,1,2,3),
    '冬': (11,12,1,2), '春': (2,3,4,5), '新生活': (2,3,4),
    '梅雨': (5,6,7), '夏': (6,7,8,9), '秋': (9,10,11), '花見': (3,4,5),
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS judge_airtime (slot INTEGER PRIMARY KEY, seconds REAL NOT NULL);
CREATE TABLE IF NOT EXISTS topics (
 title TEXT PRIMARY KEY, kind TEXT, genre TEXT, family TEXT, source TEXT, content TEXT,
 base INTEGER, freshness INTEGER, response REAL, score REAL, calculated INTEGER
);
CREATE TABLE IF NOT EXISTS plays (
 slot INTEGER, title TEXT, participants INTEGER DEFAULT 0, objections INTEGER DEFAULT 0,
 additions INTEGER DEFAULT 0, submissions INTEGER DEFAULT 0, appeals INTEGER DEFAULT 0,
 PRIMARY KEY(slot,title)
);
CREATE TABLE IF NOT EXISTS signals (
 slot INTEGER, source TEXT, genre TEXT, feature TEXT, expires INTEGER, PRIMARY KEY(source, genre, feature)
);
"""


@dataclass(frozen=True)
class Lineup:
    themes: tuple
    cases: tuple
    relaxed: tuple
    extra_themes: tuple = ()
    extra_cases: tuple = ()
    judge_seconds: float = 0.
    tier_started: bool = False


def lineup(slot, mode, hot=(), plays=(), features=()):
    """使用済みの再登場までの日数、同系の連続、得点の順で選ぶ。"""
    previous = {}
    response = {}
    for title, last, count, points in plays:
        previous[title] = last
        # 反応がないテーマを冷遇しない。1人の連投を除いた反応を1回あたり15点で打ち切る。
        response[title] = min(15, points/count)
    month = datetime.fromtimestamp(slot, JST).month
    season = SEASONS[month-1].split()
    rng = Random(int(slot))
    rows, scores = [], {}
    topics = list(catalog())
    for title in sorted(set(features) & specials().keys()):
        topics.extend(specials()[title])
    rng.shuffle(topics)
    rated = any(response.values())
    for t in topics:
        base = sum(GROUPS[t.group][:3])
        if t.source == 'special':
            fresh = 15
        elif t.group in hot:
            fresh = 12
        else:
            fresh = 8 if any(w in t.title for w in season) else 0
        feedback = response.get(t.title, 0)
        # 初回は全件を同じ尺度で換算。反応が集まり始めたら未登場分は加点なし。
        score = base + fresh + feedback if rated else (base + fresh)*100/85
        scores[t.title] = score
        rows.append((t.title, t.kind, t.group, t.family, t.source, json.dumps(t.data, ensure_ascii=False),
                     base, fresh, feedback, score, slot))
    recent = {(t.kind, t.family) for t in topics if previous.get(t.title, slot-90*DAY) > slot-3*DAY}
    deferred = {t.title for t in topics if t.source != 'special' and
                any(word in t.title and month not in months for word, months in CALENDAR.items())}
    relaxed = []

    def choose(kind, limit):
        available = [t for t in topics if t.kind == kind]
        picked = []
        counts, families = Counter(), Counter()

        def order(t):
            last = previous.get(t.title)
            held = last is not None and slot-last < COOLDOWN[kind]*DAY
            repeat = (kind, t.family) in recent and t.group not in hot
            return (held, last if held else 0, t.title in deferred, families[t.family],
                    bool(picked and picked[-1].group == t.group), counts[t.group], repeat, -scores[t.title])
        for _ in range(min(limit, len(available))):
            best = min(available, key=order)
            if order(best)[0]:
                relaxed.append(best.title)
            picked.append(best)
            counts[best.group] += 1
            families[best.family] += 1
            available.remove(best)
        # 尺が短い日は控えから補充する。既登場分を先頭から再利用しない。
        reserve = sorted(available, key=order)
        return tuple(t.data for t in picked), tuple(t.data for t in reserve)

    themes, extra_themes = choose('tier', 5 if mode in ('tier', 'news_tier') else 4)
    cases, extra_cases = choose('judge', 144 if mode == 'judge' else 8)
    return rows, Lineup(themes, cases, tuple(relaxed), extra_themes, extra_cases)


def plan(state, slot, mode, *, refresh=None, now=None):
    """候補の正本は同梱の辞書。DBが壊れても再生成や削除をせず、今回だけメモリで選ぶ。"""
    path = state/DB_NAME
    with Connection(path, timeout=.2) as db:
        if isinstance(db,sqlite3.Connection):
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript(SCHEMA)
        db.execute('BEGIN IMMEDIATE')
        if refresh is not None:
            db.execute('DELETE FROM signals')
            db.executemany('INSERT INTO signals VALUES(?,?,?,?,?)', ((slot, *r) for r in refresh))
        live = db.execute('SELECT genre,feature FROM signals WHERE slot=? AND expires>?',
                          (slot, max(slot, now or slot))).fetchall()
        hot = {g for g, _ in live}
        features = {title for _, title in live if title}
        history = db.execute("""
            SELECT title, max(slot), count(*),
                   sum(min(15,participants*3+objections*2+additions*2+submissions+appeals*2))
            FROM plays WHERE slot BETWEEN ? AND ? GROUP BY title""", (slot-90*DAY,slot))
        rows, selected = lineup(slot, mode, hot, history, features)
        if mode == 'news_tier':
            row = db.execute('SELECT seconds FROM judge_airtime WHERE slot=?', (slot,)).fetchone()
            aired = db.execute('SELECT 1 FROM plays WHERE slot=? LIMIT 1', (slot,)).fetchone()
            selected = replace(selected, judge_seconds=row[0] if row else 0., tier_started=bool(row or aired))
        db.execute('DELETE FROM topics')
        db.executemany('INSERT INTO topics VALUES(?,?,?,?,?,?,?,?,?,?,?)', rows)
    return selected


class History:
    """送出スレッドでは同じ参加者をまとめるだけ。DBへ渡すのは既製のお題と増分のみ。"""
    def __init__(self, path, slot):
        self.path, self.slot = path, slot
        self.seen = set()
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='desk-history')

    def record(self, title, action='', owner=''):
        if not title or (title, action, owner) in self.seen:
            return
        first = bool(owner and (title, 'participant', owner) not in self.seen)
        self.seen.add((title, action, owner))
        if first:
            self.seen.add((title, 'participant', owner))
        try:
            self.worker.submit(self._write, title, int(first), action)
        except RuntimeError as exc:
            LOG.warning('DESK_HISTORY_UNAVAILABLE %s', type(exc).__name__)

    def _write(self, title, first, action):
        try:
            with Connection(self.path, timeout=.2) as db:
                db.execute("""INSERT INTO plays VALUES(?,?,?,?,?,?,?)
                    ON CONFLICT(slot,title) DO UPDATE SET
                    participants=plays.participants+excluded.participants, objections=plays.objections+excluded.objections,
                    additions=plays.additions+excluded.additions, submissions=plays.submissions+excluded.submissions,
                    appeals=plays.appeals+excluded.appeals""",
                    (self.slot, title, first, int(action == 'objection'), int(action == 'add'),
                     int(action == 'judge'), int(action == 'appeal')))
        except sqlite3.Error as exc:
            LOG.warning('DESK_HISTORY_UNAVAILABLE %s', type(exc).__name__)

    def judged(self, seconds):
        def write():
            try:
                with Connection(self.path, timeout=.2) as db:
                    db.execute('''INSERT INTO judge_airtime VALUES(?,?) ON CONFLICT(slot)
                                  DO UPDATE SET seconds=judge_airtime.seconds+excluded.seconds''', (self.slot, seconds))
            except sqlite3.Error as exc:
                LOG.warning('DESK_HISTORY_UNAVAILABLE %s', type(exc).__name__)
        self.worker.submit(write)

    def close(self):
        self.worker.shutdown()
        self.seen.clear()
