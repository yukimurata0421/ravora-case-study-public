"""公開済みの自動Tier表から、現在の話題・基準・発表済み順位だけを答える。"""
from copy import deepcopy
from dataclasses import asdict, dataclass
from functools import cache
import json
import re
import time

from ravora import luna_desk, luna_viewer
from ravora.luna_transport import encode
from ravora.ray_character import PUBLIC_OUTPUT_SCHEMA

_THEME = re.compile(r'(?:今|いま)(?:は|、)?(?:何の話(?:してる|なの)?|何のランキング|何のティア表|何のテーマ|何を決めてる)'
                    r'(?:ですか|の|なの|かな)?|(?:今の|今回の|今日の)?テーマ(?:って|は)?(?:何|なに)?(?:ですか)?')
_RULE = re.compile(r'(?:何|なに)を基準に(?:決めてる|選んでる)(?:の|んですか)?|'
                   r'(?:今回の|今の|評価の|判定の)?基準(?:って|は)(?:何|なに)?(?:ですか)?')
_RANK = re.compile(r'(?:(今の|さっきの|直前の品|それ|今のやつ|[^、。！？\s]{1,18}?)(?:って|は|の)?'
                   r'(?:何ランク|どのランク|ランクは|評価は)|何ランクにした)(?:ですか|なの|だった|だったの|の)?')


@cache
def _items():
    return frozenset().union(*luna_desk.topics().values())


def intent(text, name=''):
    if (not isinstance(text, str) or not 3 <= len(text) <= 48 or not luna_viewer.readable(text, 'ja')
            or luna_viewer.private_message(text) or not luna_viewer.safe_text(text)
            or luna_viewer.mode_for(text) != 'chat'
            or luna_viewer.contains_personal_details(text, display_name=name)):
        return None
    plain = text.rstrip('。！？!?')
    if _THEME.fullmatch(plain):
        return 'theme', ''
    if _RULE.fullmatch(plain):
        return 'criterion', ''
    match = _RANK.fullmatch(plain)
    if match:
        subject = match[1] or ''
        if subject in ('今の', 'さっきの', '直前の品', 'それ', '今のやつ', ''):
            return 'rank', ''
        if subject in _items():
            return 'rank', subject
    return None


def mark(outputs, desk, report):
    """完走時に候補を記録する。送出済みの判定は読取り側で行う。"""
    yield from outputs
    cue = desk.cue
    if (luna_desk.automatic(cue) and desk.decision and report.get('kind') == 'tier'
            and report.get('decision') == desk.decision.value and desk.decision.value in cue.allowed):
        report['public_tier'] = dict(theme=cue.theme, criterion=cue.rule, item=cue.item, rank=desk.decision.value)


@dataclass(frozen=True)
class Board:
    theme: str
    criterion: str
    item: str
    rank: str


@dataclass(frozen=True)
class Reference:
    turn: str  # 端末内照合専用
    board: Board
    query: str

    def _phrases(self):
        b = self.board
        if self.query == 'theme':
            return [f'今は「{b.theme}」のティア表を作っているの。',
                    f'今のテーマは「{b.theme}」です。', f'「{b.theme}」の話をしているわ。']
        if self.query == 'criterion':
            return [f'「{b.criterion}」を基準にしているの。', f'基準は「{b.criterion}」です。',
                    f'今回は「{b.criterion}」で比べているわ。']
        return [f'{b.item}は{b.rank}ランクにしたの。', f'{b.item}は{b.rank}ランクです。',
                f'今の{b.item}は{b.rank}ランクに決めたわ。']

    def answers(self):
        # 番組の題名や基準でも、視聴者への発話で使えない表現がある。
        # 出力で拒否する候補を送信前に除き、全滅なら予約もしない。
        options = []
        for speech in self._phrases():
            try:
                checked = luna_viewer.viewer_output(dict(
                    public_output=dict(speech=speech, expression='joy', motion='nod')))
            except ValueError:
                continue
            if checked.speech == speech:
                options.append(speech)
        return options

    def wire(self, text, direction):
        schema = deepcopy(PUBLIC_OUTPUT_SCHEMA)
        choices = self.answers()
        if not choices:
            raise ValueError('LUNA_BOARD_NO_SAFE_ANSWER')
        schema['properties']['public_output']['properties']['speech']['enum'] = choices
        prompt = ('レイの日本語の生放送です。公開済みの結果への質問に対応する台詞と表情を選んでください。'
                  '聞き返しには短く答えてください。順位やテーマの変更、追加の判定はできません。' + direction)
        # 前の原稿、視聴者情報や会話履歴は参照データに入れない。
        names = ('item', 'rank') if self.query == 'rank' else (self.query,)
        facts = {'program': {k: getattr(self.board, k) for k in names}, 'comment': text}
        return encode('ws', prompt, [json.dumps(facts, ensure_ascii=False, separators=(',', ':'))], schema)


def reference(db, session, current, text, name=''):
    request = intent(text, name)
    if not request:
        return None
    # 最後の番組発話が準備中、送出途中、別題、未確認なら、過去に戻って穴埋めしない。
    row = db.execute("""WITH last AS (
        SELECT turn_id, status, test, first_written, last_written, played_at FROM studio_inputs
        WHERE session=? AND source='ray-initiative' AND first_written IS NOT NULL
        ORDER BY first_written DESC, received DESC LIMIT 1)
        SELECT t.turn_id, json_extract(t.metrics,'$.desk.public_tier'),
               json_extract(t.metrics,'$.desk.decision'), i.last_written, v.published, v.received
        FROM last i JOIN conversation_turns t ON t.turn_id=i.turn_id
        JOIN studio_program_units j ON j.turn_id=i.turn_id AND j.session=t.usage_session
        JOIN studio_inputs v ON v.turn_id=? AND v.session=j.session
        WHERE t.usage_session=? AND i.status='played' AND i.test=0 AND i.played_at IS NOT NULL
          AND i.last_written>i.first_written AND t.played=1 AND t.status='completed'
          AND j.phase='desk_tier' AND j.completed=1 AND j.clip_samples>0
          AND v.source='twitch' AND v.test=0 AND v.status='processing'
          AND json_extract(t.metrics,'$.desk.kind')='tier'
          AND json_extract(t.metrics,'$.desk.writer')='luna_fast'""",
        (session, current, session)).fetchone()
    if not row:
        return None
    turn, raw, decision, last, published, received = row
    if not raw or not last <= published <= received <= time.time() or time.time()-last > 60:
        return None
    try:
        board = Board(**json.loads(raw))
    except (ValueError, TypeError):
        return None
    if (not all(type(v) is str for v in asdict(board).values())
            or board.item not in luna_desk.topics().get((board.theme, board.criterion), ())
            or board.rank != decision or board.rank not in ('S', 'A', 'B', 'C', 'F')
            or request[1] and board.item != request[1]):
        return None
    # 判定の台詞そのものの再生完了も必要。
    ack = db.execute("""SELECT COUNT(*), SUM(text=?),SUM(CASE
        WHEN status='playback_acknowledged' AND duration_seconds>0 AND playback_ack_at IS NOT NULL
        THEN 1 ELSE 0 END) FROM utterances WHERE turn_id=?""",
        (f'{board.rank}ランクに決定！',turn)).fetchone()
    if ack[0] < 2 or ack[1] != 1 or ack[2] != ack[0]:
        return None
    ref = Reference(turn, board, request[0])
    return ref if ref.answers() else None
