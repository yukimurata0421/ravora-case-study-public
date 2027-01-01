"""持ち込み・異議・相談を当該投稿と突き合わせ、発表時の既存検査に通す。"""
from dataclasses import replace
from functools import cache
import time
import unicodedata

from ravora import luna_budget, luna_desk
from ravora.desk_catalog import catalog, specials
from ravora.desk_decision import DeskTurn, RANKS, VERDICTS
from ravora.desk_show import ADD, APPEAL, JUDGE_REQUEST
from ravora.llm import public
from ravora.luna_live import bound_source
from ravora.luna_tier import program_outputs
from ravora.luna_transport import structured
from ravora.adapters.errors import ProviderError
from ravora.ray_register import register


@cache
def stock_cases():
    return frozenset(t.data[0] for t in (*catalog(), *(s[1] for s in specials().values()))
                     if t.kind == 'judge')


def public_board(cue):
    """他の投稿に由来する品名や理由を次の生成への入力にしない。"""
    names = luna_desk.topics().get((cue.theme, cue.rule), frozenset())
    placed = tuple((item, rank) for item, rank in cue.board if item in names and rank in RANKS)
    return replace(cue, board=placed, remaining=tuple(x for x in cue.remaining if x in names),
                   recent=(), recent_style=(), owner='', origin='')


def prior(db, service, turn, cue, stamp):
    """控訴元は同じ本人の送出済み相談に限る。撤回後は使わない。"""
    row = db.execute("""SELECT b.text,b.display_name,b.published,json_extract(t.metrics,'$.desk.decision')
        FROM conversation_turns t JOIN comment_inbox b ON t.source_event_id=b.receipt AND t.turn_id=b.turn_id
        JOIN source_events e ON e.id=b.receipt AND e.text=b.text AND e.viewer_key=b.viewer
        JOIN studio_inputs i ON i.receipt=b.receipt AND i.turn_id=t.turn_id AND i.session=b.session
        WHERE b.session=? AND b.viewer=? AND b.source='twitch' AND b.status='played' AND t.turn_id=?
        AND t.usage_session=b.session AND t.status='completed' AND t.played=1 AND t.comment=b.text
        AND i.test=0 AND i.status='played'
        AND i.last_written BETWEEN ? AND ? AND json_extract(t.metrics,'$.desk.kind')='judge'
        AND e.raw_purged_at IS NULL AND e.is_deleted=0 AND e.expires_at>?""",
        (service.session, turn.viewer, cue.origin, stamp-120, stamp, time.time())).fetchone()
    if not row or not public.opted_in(service.store, turn.viewer, row[2]):
        return False
    match = JUDGE_REQUEST.fullmatch(unicodedata.normalize('NFKC', row[0]).strip())
    return (public.permitted(row[0], name=row[1]) and match and match[1].strip() == cue.item
            and row[3] == cue.before)


def approved(db, service, turn, cue):
    if (turn.desk.cue != cue or not service.active(turn) or not public.current_slot(db, service.session, service.slot)
            or not public.permitted(cue.item, limit=80) or not cue.allowed or not cue.fallback):
        return False
    if cue.judge:
        if not set(cue.allowed) <= VERDICTS.keys():
            return False
    elif not set(cue.allowed) <= set(RANKS) or (cue.theme, cue.rule) not in luna_desk.topics():
        return False
    if turn.initiative:
        if (cue.owner or cue.comment or cue.origin or cue.before
                or not bound_source(db, service.session, turn, viewer=False, strict_session=True)):
            return False
        return ((cue.kind == 'judge' and cue.item in stock_cases())
                or (cue.kind == 'tier' and luna_desk.automatic(public_board(cue))))
    author = public.source(db, service, turn)
    if not author or author.parent or cue.owner != turn.viewer:
        return False
    text = unicodedata.normalize('NFKC', turn.comment).strip()
    if cue.kind == 'appeal':
        return (APPEAL.fullmatch(text) and cue.comment == text and cue.before in VERDICTS
                and prior(db, service, turn, cue, author.published))
    if cue.kind == 'objection':
        return (cue.comment == text and cue.item in luna_desk.topics()[(cue.theme,cue.rule)]
                and cue.before in RANKS and not cue.origin)
    pattern = {'add': ADD, 'judge': JUDGE_REQUEST}.get(cue.kind)
    match = pattern.fullmatch(text) if pattern else None
    return bool(match and match[1].strip() == cue.item and not cue.comment and not cue.origin)


def wire_for(cue):
    stage = 'desk_' + cue.kind
    prompt, data, form = public_board(cue).request()
    prompt += ('\n自然な女性の話し言葉を優先し、次にですます調。だ、んだ、だよで結ばない。'
               '代名詞で済ませず、具体的な品名や相談の中の行動を一つ使う。')
    return structured(luna_budget.PROFILES[stage], prompt, data, form)


def program(service, turn):
    desk, cue, report = turn.desk, turn.desk.cue, turn.metrics['desk']

    def valid(db):
        return approved(db, service, turn, cue)

    with service.store.connect() as db:
        allowed = valid(db)
    if not allowed:
        yield from desk.outputs(None, report)
        return
    report['writer'] = 'luna_fast'

    def send(stage, wire):
        result = service._send(turn, stage, wire, {}, source=valid)
        with service.store.connect() as db:
            if not valid(db):
                raise ProviderError('LUNA_SOURCE_UNAVAILABLE')
        return result

    maximum = turn.controller.s.max_chunks
    if cue.kind == 'tier':
        from ravora import luna_board
        # 持ち込み後の自動進行にも、通常と同じ下書き・校正の両方を適用する。
        staged = DeskTurn(public_board(cue))
        from ravora.ray_speech import conversation_choice
        with service.store.connect() as db:
            choice = conversation_choice(db, store=service.store)
        stream = program_outputs(staged, send, report, max_chunks=maximum, writer=service.writer,
                                 speech_choice=choice)
        if service.public_board:
            stream = luna_board.mark(stream, staged, report)
        yield next(stream)
        rest = list(stream)
        desk.decision = staged.decision
        yield from rest
        return

    def generate(*_):
        result = send('desk_'+cue.kind, wire_for(cue))
        if any(register(str(result.get(k,''))) == 'blunt' for k in cue.fields):
            raise ValueError('LUNA_DESK_REGISTER')
        return result

    yield from desk.outputs(generate, report, max_chunks=maximum)
