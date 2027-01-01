"""Luna Fast の送信直前の上限。1ドル = 1,000,000 µUSD。"""
from dataclasses import dataclass
import hashlib
import json
import re
import time

from ravora.luna_transport import PROFILE, OWNER_LOW, TIER_PROFILE, EXTENSION_PROFILE, REVIEW_PROFILE
from ravora import voice_db_trace
from ravora.adapters.errors import ProviderError


HOUR = 250_000
DAY = 1_500_000
TOTAL = 10_000_000
CONSOLE_TOTAL = 1_000_000
LIMITS = frozenset(('LOCAL_LUNA_HOUR_LIMIT','LOCAL_LUNA_DAY_LIMIT','LOCAL_LUNA_TOTAL_LIMIT'))
PROFILES = {'desk_tier': TIER_PROFILE, 'desk_tier_review': TIER_PROFILE, 'viewer_reply': PROFILE}
DESK_ACTIONS = ('desk_add', 'desk_objection', 'desk_judge', 'desk_appeal')
ON_AIR_ACTIONS = ('initiative','topic_composition','topic_thought_check')
INTERACTION_ACTIONS = (*DESK_ACTIONS, *ON_AIR_ACTIONS, 'live_host_reply', 'public_reply_extension', 'twitch_review')
PROFILES.update({name: PROFILE for name in DESK_ACTIONS})
PROFILES.update(initiative=PROFILE,topic_composition=TIER_PROFILE,topic_thought_check=REVIEW_PROFILE,
                live_host_reply=PROFILE)
PROFILES.update(public_reply_extension=EXTENSION_PROFILE, twitch_review=REVIEW_PROFILE)
VOICE_ACTIONS = ('voice_draft', 'voice_reply')
PROFILES.update({name: PROFILE for name in VOICE_ACTIONS})
SENT_TURN = """SELECT 1 FROM provider_calls WHERE turn_id=? AND attempted=1
    AND provider='openai' AND json_extract(summary,'$.purpose')=? LIMIT 1"""
SENT_NEWS = """SELECT 1 FROM provider_calls WHERE provider='openai' AND attempted=1
    AND json_extract(summary,'$.luna_slot')=? AND json_extract(summary,'$.luna_request_sha256')=?
    LIMIT 1"""


@dataclass(frozen=True)
class Limits:
    total: int
    hour: int = HOUR
    day: int = DAY
    development_sha256: str | None = None

    def __post_init__(self):
        ceiling = CONSOLE_TOTAL if type(self) is ConsoleLimits else TOTAL
        if (type(self.total) is not int or not 0 <= self.total <= ceiling
                or not all(type(n) is int and 0 <= n <= TOTAL for n in (self.hour, self.day))):
            raise ValueError('INVALID_LUNA_LIMITS')
        if self.development_sha256 is not None and (
                type(self.development_sha256) is not str or
                not re.fullmatch('[0-9a-f]{64}', self.development_sha256)):
            raise ValueError('INVALID_LUNA_DEVELOPMENT')


@dataclass(frozen=True)
class ConsoleLimits(Limits):
    """One independent allowance for the owner console, across turns and restarts."""

    def __post_init__(self):
        super().__post_init__()
        if (self.development_sha256 is not None or not 0 < self.total <= CONSOLE_TOTAL
                or not 0 < self.hour <= HOUR or not 0 < self.day <= DAY):
            raise ValueError('INVALID_CONSOLE_ALLOWANCE')


_CONSOLE = """(COALESCE(json_extract(summary,'$.luna_account'),'')='owner_voice_v1'
               AND operation='stream_generate'
               AND COALESCE(json_extract(summary,'$.purpose'),'') IN ('voice_reply','voice_draft'))"""


def comparison_balance(db, now):
    """共有台帳に既にある開発試験。専用の親行、送信と利用記録が揃ったものに限定する。"""
    rows = db.execute("""SELECT p.id,p.turn_id,t.usage_session,p.state,p.prepared,
               json_extract(p.summary,'$.openai_reserved_microusd'),
               json_extract(p.summary,'$.luna_settled_microusd')
        FROM provider_calls p JOIN conversation_turns t ON t.turn_id=p.turn_id
        JOIN api_usage a ON a.id=p.id AND a.turn_id=p.turn_id AND a.provider=p.provider
        WHERE p.provider='openai' AND p.attempted=1 AND p.operation='news_comparison'
          AND t.viewer='billing:development' AND t.status='accounting' AND t.state='ACCOUNTING'
          AND t.comment='' AND t.reply='' AND t.source_event_id IS NULL AND t.played=0
          AND t.usage_session=json_extract(p.summary,'$.study')
          AND p.prepared=json_extract(p.summary,'$.luna_sent_at')
          AND json_extract(p.summary,'$.luna_slot') IS NULL
          AND json_extract(p.summary,'$.ja_news_prep_slot') IS NULL
          AND a.attempted=1 AND a.status=p.state AND a.mode='cloud' ORDER BY p.id""").fetchall()
    if not rows:
        raise ProviderError('INVALID_LUNA_DEVELOPMENT')
    costs = []
    for _,_,_,state,sent,held,settled in rows:
        if (type(held) is not int or held <= 0 or type(sent) not in (int,float) or sent <= 0
                or not ((state == 'accepted' and type(settled) is int and 0 < settled <= held)
                        or (state in ('failed','outcome_unknown') and settled is None))):
            raise ProviderError('INVALID_LUNA_DEVELOPMENT')
        costs.append((sent,settled or held))
    raw = json.dumps(list(map(tuple,rows)), separators=(',',':'), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest(), dict(
        hour=sum(v for t,v in costs if t>now-3600), day=sum(v for t,v in costs if t>now-86400),
        total=sum(v for _,v in costs), reserved=sum(r[5] for r in rows))


_BOOKINGS = """
        SELECT COALESCE(json_extract(summary,'$.luna_sent_at'),prepared) AS sent,
               json_extract(summary,'$.openai_reserved_microusd') AS held,
               CASE WHEN state='accepted' THEN json_extract(summary,'$.luna_settled_microusd') END AS charged
        FROM provider_calls WHERE provider='openai' AND attempted=1"""


@voice_db_trace.stage(9)
def _rollup(db, now, bookings, params=()):
    row = db.execute(f"""WITH bookings AS ({bookings})
        SELECT COALESCE(SUM(COALESCE(charged,held)) FILTER (WHERE sent>?),0),
             COALESCE(SUM(COALESCE(charged,held)) FILTER (WHERE sent>?),0),
             COALESCE(SUM(COALESCE(charged,held)),0), COALESCE(SUM(held),0),
             COUNT(*) FILTER (WHERE typeof(held)!='integer' OR held<=0
                  OR typeof(sent) NOT IN ('real','integer') OR sent<=0
                  OR (charged IS NOT NULL AND (typeof(charged)!='integer' OR charged NOT BETWEEN 1 AND held)))
        FROM bookings""", (*params,now-3600,now-86400)).fetchone()
    if row[4]:
        raise ProviderError('INVALID_LUNA_LEDGER')
    return row[:4]


def usage(db, now, limits=None, *, history=None):
    """前準備・別枠・失敗も含む。送信時刻を固定し、日付や起動単位でリセットしない。"""
    # PostgreSQLは同じ行の生成列を参照する。時間窓と精算条件は両DBで共通。
    bookings = getattr(type(db),'luna_bookings',_BOOKINGS)
    prefix = None
    if history is not None and isinstance(limits,ConsoleLimits):
        from ravora.llm.openai.voice import VoiceHistory
        if type(history) is not VoiceHistory:
            raise ProviderError('INVALID_LUNA_LEDGER')
        prefix = history.read(db,now)
        if prefix is None:
            bookings = getattr(type(db), 'voice_bookings', bookings)
    # The all-accounts audit keeps every row. A named limit excludes only new
    # voice reservations explicitly tagged by the dispatch transaction below.
    if limits is not None:
        bookings += (' AND ' if isinstance(limits, ConsoleLimits) else ' AND NOT ') + _CONSOLE
    if prefix is None:
        row = _rollup(db,now,bookings)
    else:
        row = _rollup(db,now,bookings+' AND luna_sent>=?',(prefix.cutoff,))
        row = (*row[:2],row[2]+prefix.total,row[3]+prefix.reserved)
    spent = dict(hour=row[0], day=row[1], total=row[2], reserved=row[3])
    # 分離を指定した場合だけ、開発枠へ引き継いだ明細と完全に一致する分を分ける。
    # 追加・欠落・事後精算のいずれでも照合が外れるため、無条件に振り替えない。
    if limits is not None and limits.development_sha256 is not None:
        fingerprint, study = comparison_balance(db,now)
        if fingerprint != limits.development_sha256 or any(study[k]>spent[k] for k in spent):
            raise ProviderError('INVALID_LUNA_DEVELOPMENT')
        return {k:v-study[k] for k,v in spent.items()}
    return spent


def reserve(store, key, size, output, attempts, limits, *, check=None, news=None, history=None, owner_low=False):
    """同一DBの書き込みトランザクションで対象、残額、重複を検査し予約してから返す。"""
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute("""SELECT a.model, json_extract(p.summary,'$.service_tier'),
                json_extract(p.summary,'$.effort'),json_extract(p.summary,'$.route'),
                json_extract(p.summary,'$.purpose'),p.turn_id
            FROM provider_calls p JOIN api_usage a ON p.id=a.id AND a.turn_id=p.turn_id
            JOIN conversation_turns t ON t.turn_id=p.turn_id
            WHERE p.id=? AND p.provider='openai' AND a.provider=p.provider AND a.mode='cloud'
                AND p.state='prepared' AND a.status=p.state AND t.status='running'
                AND json_extract(p.summary,'$.luna_account') IS NULL
                AND p.operation='stream_generate' AND p.attempted=0 AND a.attempted=0""", (key,)).fetchone()
        profile = PROFILES.get(row[4]) if row else None
        console = isinstance(limits, ConsoleLimits)
        account = getattr(store, 'console_allowance', None)
        if (console or account is not None) and (
                not console or account != limits or not row or row[4] not in VOICE_ACTIONS
                or not getattr(store, 'console_owner', None)):
            raise ProviderError('INVALID_CONSOLE_ALLOWANCE')
        if row and row[4] in VOICE_ACTIONS and (not callable(check) or store.scheduled_budget
                                               or getattr(store,'luna_only',False) is not True):
            raise ProviderError('LUNA_SOURCE_UNAVAILABLE')
        if row and row[4] in INTERACTION_ACTIONS and (
                not callable(check) or getattr(store, 'luna_only', False) is not True
                or not store.scheduled_budget or not getattr(store, 'luna_public_interactions', False)):
            raise ProviderError('LUNA_SOURCE_UNAVAILABLE')
        if owner_low:
            if (not console or news is not None or not row or row[4] not in VOICE_ACTIONS
                    or getattr(store,'owner_settlement',None) is not None):
                raise ProviderError('INVALID_LUNA_RESERVATION')
            profile = OWNER_LOW
        if news is not None:
            from ravora.luna_news import NewsRequest, profile_for
            if (type(news) is not NewsRequest or not row or row[4:] != (news.purpose, news.turn)
                    or check is None or not store.scheduled_budget):
                raise ProviderError('INVALID_LUNA_NEWS_SOURCE')
            profile = profile_for(news.purpose, news.tokens)
        if (not profile or row[:4] != (profile.model, profile.tier, profile.effort, 'ws')
                or attempts != 1 or output != profile.output_limit or type(size) is not int):
            raise ProviderError('INVALID_LUNA_RESERVATION')
        if db.execute(SENT_TURN, (row[5],row[4])).fetchone():
            raise ProviderError('DUPLICATE_LUNA_DISPATCH')
        hold = profile.reserve(size)
        now = time.time()
        spent = usage(db, now, limits, history=history)
        for window in ('hour', 'day', 'total'):
            if spent[window]+hold > getattr(limits, window):
                raise ProviderError('LOCAL_LUNA_'+window.upper()+'_LIMIT')
        program = getattr(store, 'program_window', None) if console else None
        before = program.ledger_start(db) if program is not None else None
        if check:
            check(db, row[5], row[4], hold)
        if news is not None:
            news.admit(db, key, hold, now)
        if console:
            db.execute("UPDATE provider_calls SET summary=json_set(summary,'$.luna_account',?) WHERE id=?",
                       ('owner_voice_v1', key))
        db.execute("""UPDATE provider_calls SET summary=json_set(summary,
                '$.openai_reserved_microusd',?,'$.luna_sent_at',?) WHERE id=?""", (hold,now,key))
        store._call_state(db, key, 'dispatched', attempted=True)
        if program is not None:
            receipt = program.ledger_write(db, before)
    if program is not None:
        program.committed(receipt)
    return hold


def accept(store, key, stats, *, settle=False, news_answer=None):
    """料金明細がそろった1回の成功に限り本番の枠を精算。元予約は保持する。"""
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute("""SELECT json_extract(p.summary,'$.purpose'),
                json_extract(p.summary,'$.openai_reserved_microusd'),
                a.response_model,a.input_tokens,a.cached_input_tokens,a.output_tokens,a.total_tokens,
                json_extract(p.summary,'$.luna_output_limit'),json_extract(p.summary,'$.ja_news_prep_slot'),
                json_extract(p.summary,'$.effort'),json_extract(p.summary,'$.luna_account')
            FROM provider_calls p JOIN api_usage a USING(id)
            WHERE p.id=? AND p.attempted=1 AND p.provider='openai' AND a.provider=p.provider
                AND p.state='response_received' AND a.status=p.state""", (key,)).fetchone()
        profile = PROFILES.get(row[0]) if row else None
        if row and row[0] in VOICE_ACTIONS and row[9]=='low':
            if row[10]!='owner_voice_v1' or row[7] is not None:
                raise ProviderError('LUNA_USAGE_UNCONFIRMED')
            profile = OWNER_LOW
        if row and row[7] is not None:
            from ravora.luna_news import profile_for
            profile = profile_for(row[0], row[7])
            if not settle or not isinstance(news_answer,str) or not re.fullmatch(r'[0-9a-f]{64}',news_answer):
                raise ProviderError('LUNA_USAGE_UNCONFIRMED')
        elif news_answer is not None:
            raise ProviderError('INVALID_LUNA_NEWS_SOURCE')
        if not profile or stats.get('rpc_attempts') != 1 or stats.get('cache_write_reported') is not True:
            raise ProviderError('LUNA_USAGE_UNCONFIRMED')
        cost = profile.price(stats)
        charged = (cost+999)//1000
        if (not 0 < charged <= row[1] or cost != stats.get('cost_nanousd')
                or not re.fullmatch(re.escape(profile.model)+r'(?:-\d{4}-\d{2}-\d{2})?', row[2] or '')
                or stats.get('service_tier') not in (profile.tier,'priority')
                or row[2:7] != tuple(stats[k] for k in ('response_model','input_tokens','cached_input_tokens',
                                                       'output_tokens','total_tokens'))
                or row[3]+row[5] != row[6] or row[5] > profile.output_limit):
            raise ProviderError('LUNA_USAGE_MISMATCH')
        db.execute("""UPDATE provider_calls SET summary=json_set(summary,
            '$.luna_cache_write_tokens',?,'$.luna_cost_nanousd',?,
            '$.luna_settled_microusd',?) WHERE id=?""",
            (stats['cache_write_tokens'],cost,charged if settle else None,key))
        if news_answer is not None:
            db.execute("""UPDATE provider_calls SET summary=json_set(summary,
                '$.luna_answer_sha256',?) WHERE id=?""", (news_answer, key))
        if settle and row[8] is not None:
            # 同じ枠に別の生成元があっても、準備費の合計は共通のまま。
            db.execute("""UPDATE provider_calls SET summary=json_set(summary,
                '$.reply_reserved_microusd',?) WHERE id=?""", (charged, key))
        db.execute('UPDATE api_usage SET cost_estimate=? WHERE id=?',(cost/1e9,key))
        store._call_state(db,key,'accepted')


def status(db, limits, now):
    spent = usage(db,now,limits)
    report = {}
    for window in ('hour','day','total'):
        limit = getattr(limits,window)
        report[window] = dict(limit_usd=limit/1e6,used_usd=spent[window]/1e6,
                              remaining_usd=max(0,limit-spent[window])/1e6)
    return report


def main():
    import argparse
    import json
    from pathlib import Path
    from ravora.luna_live import Settings

    parser = argparse.ArgumentParser(description='Luna Fast の送信台帳と残枠を読み取り専用で表示')
    parser.add_argument('--db',type=Path,default=Path('state/conversation.sqlite3'))
    parser.add_argument('--config',type=Path,default=Path('luna.json'))
    args = parser.parse_args()
    config = Settings.read(args.config)
    from ravora.database import reader
    with reader(args.db) as db:
        info = status(db,config.limits,time.time())
    print(json.dumps(dict(tier=config.tier, viewer=config.viewer, **info),indent=2))


if __name__=='__main__':
    main()
