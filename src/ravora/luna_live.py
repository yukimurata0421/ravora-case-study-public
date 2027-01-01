"""Twitchの自動Tier表、番組進行、視聴者・共演者への返信。"""
import asyncio
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass
import json
import logging
from pathlib import Path
import threading
import time

from ravora import luna_board, luna_budget, luna_desk, luna_english, luna_phrasing, luna_viewer, twitch_privacy
from ravora.luna_request import request
from ravora.luna_tier import program_outputs
from ravora.luna_transport import WebSocket
from ravora.openai_voice import load_key
from ravora.adapters.errors import ProviderError


LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class Settings:
    key_file: Path
    limits: luna_budget.Limits
    tier: bool
    viewer: bool
    public_board: bool = False
    public_interactions: bool = False
    judge_public_features: bool = False
    # JSON からは読まない。スケジュールと原稿の許可を照合した入口でのみ変更する。
    arm: str = 'ja-19'
    allow_live_host_text: bool = False
    article_reference_model: Path | None = None

    @classmethod
    def read(cls, path):
        data = json.loads(path.read_bytes())
        board = data.pop('public_board', False)
        public = data.pop('public_interactions', False)
        judge = data.pop('judge_public_features', False)
        host = data.pop('allow_live_host_text', False)
        article_model = data.pop('article_reference_model', None)
        if article_model is not None and (public is not True or not isinstance(article_model, str)
                                          or not Path(article_model).is_absolute()):
            raise ValueError('LUNA_ARTICLE_MODEL')
        development = data.pop('development_sha256', None)
        if set(data) != {'key_file', 'tier', 'viewer', 'hour_microusd', 'day_microusd', 'total_microusd'}:
            raise ValueError('LUNA_CONFIG_FIELDS')
        key_file = Path(data['key_file'])
        limits = luna_budget.Limits(data['total_microusd'], data['hour_microusd'], data['day_microusd'],
                                   development_sha256=development)
        if (not key_file.is_absolute() or type(data['tier']) is not bool or type(data['viewer']) is not bool
                or limits.hour > luna_budget.HOUR or limits.day > luna_budget.DAY
                or type(board) is not bool or type(public) is not bool or type(judge) is not bool
                or type(host) is not bool or (host and not public)
                or (public and not data['viewer']) or (board and not (data['tier'] and data['viewer']))):
            raise ValueError('LUNA_CONFIG_LIMITS')
        return cls(key_file, limits, data['tier'], data['viewer'], board, public, judge,allow_live_host_text=host,
                   article_reference_model=Path(article_model) if article_model else None)


def bound_source(db, session, turn, *, viewer, strict_session=False, host=False):
    """受信・選定・発話の三者を突合。削除や期限、本人の拒否は予約の直前にも見る。"""
    source = 'live-host' if host else ('twitch' if viewer else 'ray-initiative')
    now = time.time()
    row = db.execute("""SELECT b.display_name,b.published,i.reply_kind,c.reply_parent,c.group_of,
            s.binding_source,s.stream_id,c.claimed_at
        FROM conversation_turns t
        JOIN comment_inbox b ON b.receipt=t.source_event_id AND b.turn_id=t.turn_id
        JOIN source_events e ON e.id=b.receipt AND e.platform=b.source AND e.stream_id=b.stream_id
            AND e.external_event_id=b.message_id AND e.viewer_key=b.viewer AND e.text=b.text
        JOIN studio_inputs i ON i.receipt=b.receipt AND i.session=b.session AND i.source=b.source
            AND i.turn_id=b.turn_id AND i.viewer=b.viewer AND i.status=b.status
        JOIN studio_sessions s ON s.session=i.session
        LEFT JOIN chat_candidates c ON c.receipt=b.receipt
        WHERE t.turn_id=? AND t.status='running' AND b.session=? AND b.source=? AND b.viewer=?
          AND t.viewer='cloud:'||b.viewer AND t.comment=b.text AND b.text=?
          AND b.status='processing' AND b.expires>? AND e.expires_at>? AND e.is_deleted=0
          AND e.raw_purged_at IS NULL AND i.test=0 AND s.platform='twitch' AND s.mode='cloud'
          AND s.chat_source='twitch' AND s.identity_conflict=0 AND s.stopped IS NULL
          AND (?=0 OR (e.viewer_id='host' AND e.stream_id=i.session))
          AND (?=0 OR (t.usage_session=i.session AND b.published BETWEEN s.started AND ?))""",
        (turn.turn_id, session, source, turn.viewer, turn.comment, now, now, int(host), int(strict_session), now)).fetchone()
    return row


def public_source(db, store, session, turn, *, viewer, board=None, slot=None):
    if slot is not None:
        from ravora.llm import public
        if not public.current_slot(db, session, slot):
            return False
    row = bound_source(db, session, turn, viewer=viewer, strict_session=slot is not None)
    if not row:
        return False
    if not viewer:
        return turn.initiative and turn.desk and not turn.desk.local and luna_desk.automatic(turn.desk.cue)
    name, published, kind, parent, group, binding, stream, claimed = row
    if kind != 'individual' or parent or group or not claimed or binding != 'twitch_helix' or not stream:
        return False
    if slot is not None and not public.permitted(turn.comment, name=name, language=turn.fallback):
        return False
    if getattr(turn,'fallback',None) == 'en':
        if (getattr(store,'luna_only',False) is not True or board is not None
                or not luna_english.eligible(turn.comment,display_name=name)):
            return False
    elif board is not None:
        if board != luna_board.reference(db, session, turn.turn_id, turn.comment, name):
            return False
    elif not luna_viewer.eligible(turn.comment, display_name=name):
        return False
    pref = twitch_privacy.preferences_for(store, (turn.viewer,)).get(turn.viewer)
    return not pref or (not pref[0] and published > pref[1])


class LiveLuna:
    """接続は1枠で共有。先読みした返信が原稿校正に並ばないよう用途ごとに持つ。"""
    def __init__(self, store, session, slot, settings, key, *, transport=None, preconnect=True,
                 writer=luna_desk, english_viewer=False):
        dedicated = (getattr(store,'luna_only',False) is True and slot.arm == settings.arm
                     and slot.arm in ('ja-19','en-11'))
        self.public_interactions = settings.public_interactions and dedicated
        self.allow_live_host_text = self.public_interactions and settings.allow_live_host_text is True
        self.english_viewer = (english_viewer is True or self.public_interactions) and dedicated
        self.store = store
        self.session = session
        self.slot = slot
        self.limits = settings.limits
        self.public_board = settings.public_board
        self.writer = writer
        self.article_index = None
        self.sockets = {name: (transport or WebSocket)(key) for name in ('viewer','tier') if getattr(settings, name)}
        if self.public_interactions:
            self.sockets['review'] = (transport or WebSocket)(key)
            self.sockets['program'] = (transport or WebSocket)(key)
        self.closed = threading.Event()
        self.loop = asyncio.new_event_loop()
        self.worker = threading.Thread(target=self._serve, name='ray-luna', daemon=True)
        self.worker.start()
        self.warm = {k: asyncio.run_coroutine_threadsafe(ws.connect(),self.loop)
                     for k,ws in self.sockets.items() if preconnect and k in ('viewer','tier')}

    def _serve(self):
        try:
            asyncio.set_event_loop(self.loop)
            self.loop.run_forever()
        finally:
            async def stop():
                pending = asyncio.all_tasks() - {asyncio.current_task()}
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending,return_exceptions=True)
                await asyncio.gather(*(ws.close() for ws in self.sockets.values()),return_exceptions=True)
            self.loop.run_until_complete(stop())
            self.loop.close()

    def close(self):
        if not self.closed.is_set():
            self.closed.set()
            if self.article_index is not None:
                self.article_index.close()
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.worker.join(timeout=12)
            if self.worker.is_alive():
                LOG.warning('LUNA_CLOSE_PENDING')

    def active(self, turn):
        c = turn.controller
        language = c.s.language[:2]
        if language == 'en':
            if (not self.english_viewer or turn.fallback != 'en'
                    or not (turn.twitch_viewer or (self.allow_live_host_text and turn.live_host)
                            or (self.public_interactions and self.slot.language=='en' and turn.initiative))):
                return False
        elif language != 'ja' or getattr(turn,'fallback','ja') != 'ja':
            return False
        return (not self.closed.is_set() and turn.current() and self.slot.start <= time.time() < self.slot.end
                and c.store is self.store and self.store.scheduled_budget and c.s.mode=='cloud'
                and c.s.api_enabled and c.s.monthly_reply_llm_usd)

    def _source(self, db, turn, *, viewer, board=None):
        return public_source(db, self.store, self.session, turn, viewer=viewer, board=board,
                             slot=self.slot if self.public_interactions else None)

    def _send(self, turn, stage, wire, info, *, board=None, source=None):
        viewer = stage in ('viewer_reply', 'public_reply_extension')
        name = 'viewer' if viewer else 'tier'
        if stage in luna_budget.ON_AIR_ACTIONS or stage == 'live_host_reply':
            name = 'program'

        def check(db, target, purpose, amount):
            if not self.active(turn) or turn.turn_id!=target or purpose!=stage:
                raise ProviderError('LUNA_SOURCE_UNAVAILABLE')
            if source is None:
                ok = self._source(db, turn, viewer=viewer, board=board)
            else:
                ok = self.public_interactions and source(db)
            if not ok:
                raise ProviderError('LUNA_SOURCE_UNAVAILABLE')

        async def send():
            warm = self.warm.pop(name,None)
            if warm is not None:
                try:
                    await asyncio.wrap_future(warm)
                except Exception:
                    # 接続だけの失敗。生成要求を送るのはこの下の1回だけ。
                    LOG.warning('LUNA_PRECONNECT_FAILED route=%s', name)
            if not self.active(turn):
                raise ProviderError('TURN_CANCELLED')
            return await request(self.store, self.sockets[name], self.limits, turn.turn_id, stage, wire,
                                 check=check, info=info, settle=True, current=lambda: self.active(turn))

        if not self.active(turn):
            raise ProviderError('TURN_CANCELLED')
        future = asyncio.run_coroutine_threadsafe(send(),self.loop)
        try:
            while not future.done():
                try:
                    return future.result(timeout=.05)
                except FutureTimeout:
                    if not self.active(turn):
                        future.cancel()
                        raise ProviderError('TURN_CANCELLED') from None
            return future.result()
        finally:
            if 'reserved' in info:
                turn.calls.count_request()
            metrics = {k:info[k] for k in ('reserved','first_ms','full_ms','failure') if k in info}
            if info.get('usage',{}).get('cost_nanousd'):
                metrics['cost_nanousd'] = info['usage']['cost_nanousd']
            turn.metrics.setdefault('luna',{})[stage] = metrics

    def tier(self, turn):
        if (self.public_interactions and 'tier' in self.sockets and not turn.desk.local
                and not turn.desk.closing and not luna_desk.automatic(turn.desk.cue) and self.active(turn)):
            from ravora.llm.openai.desk import program
            return program(self, turn)
        if ('tier' not in self.sockets or not turn.initiative or turn.desk.local
                or not luna_desk.automatic(turn.desk.cue) or not self.active(turn)):
            return None
        report = turn.metrics['desk']
        report['writer'] = 'luna_fast'
        cue = turn.desk.cue

        def valid(db):
            return turn.desk.cue == cue and self.active(turn) and self._source(db, turn, viewer=False)

        def generate(stage, wire):
            result = self._send(turn, stage, wire, {}, source=valid if self.public_interactions else None)
            if self.public_interactions:
                with self.store.connect() as db:
                    if not valid(db):
                        raise ProviderError('LUNA_SOURCE_UNAVAILABLE')
            return result

        # 送信できなければDeskTurnが手元の判定を読む。途中の校正だけを再送しない。
        choice = None
        if self.writer is luna_desk:
            from ravora.ray_speech import conversation_choice
            with self.store.connect() as db:
                choice = conversation_choice(db, store=self.store)
        outputs = program_outputs(turn.desk,generate,report,writer=self.writer,max_chunks=turn.controller.s.max_chunks,
                                  speech_choice=choice)
        return luna_board.mark(outputs, turn.desk, report) if self.public_board else outputs

    def asks_board(self, turn):
        return bool(self.public_board and luna_board.intent(turn.comment))

    def standalone_choice(self, turn):
        # 初対面で「海と山ならどっちにする？」のように二品を明記した場合。
        # 明示の想起要求や、以前の発言に対する比較には適用しない。
        if ('viewer' not in self.sockets or not turn.twitch_viewer or turn.ram_rows or turn.history
                or turn.desk or turn.public_ground or turn.claimed_role or turn.followup
                or getattr(turn.controller,'on_air_cue',None) or not self.active(turn)
                or turn.comment.startswith(('私','僕')) or not ('どっち' in turn.comment or 'どちら' in turn.comment)):
            return False
        with self.store.connect() as db:
            return self._source(db, turn, viewer=True)

    def viewer(self, turn):
        program = self.asks_board(turn)
        if self.public_interactions and not program:
            from ravora.llm.openai.chat import reply
            return reply(self, turn)
        english = self.english_viewer and turn.fallback == 'en'
        policy = luna_english if english else luna_viewer
        if ('viewer' not in self.sockets or not turn.twitch_viewer or not turn.voices
                or (turn.ground and turn.ground.mode != 'current_turn') or turn.take or turn.followup
                or getattr(turn,'eligible',False) or turn.candidates or turn.claimed_role
                or turn.taste or turn.viewer_tone != 'chat' or turn.content_pace
                or (not program and (turn.public_ground or turn.generation_decision.get('grounding_notes')))
                or not self.active(turn)
                or not (program or policy.eligible(turn.comment))):
            return None
        if ((turn.ram_rows or turn.history or turn.generation_decision.get('recent'))
                and not (program or english or luna_viewer.independent(turn.comment))):
            return None
        info = {}
        try:
            with self.store.connect() as db:
                board = luna_board.reference(db,self.session,turn.turn_id,turn.comment) if program else None
                if (program and not board) or not self._source(db, turn, viewer=True, board=board):
                    return None
                recent = [] if english else luna_phrasing.played_replies(db,self.session)
                style = luna_phrasing.choose(recent)
                from ravora.ray_speech import conversation_choice
                choice = None if english else conversation_choice(db, store=self.store)
            if english:
                wire = luna_english.viewer_request(turn.comment)
                data = self._send(turn,'viewer_reply',wire,info)
            elif board:
                wire = board.wire(turn.comment,choice.delivery() if choice else luna_phrasing.direction(style))
                data = self._send(turn,'viewer_reply',wire,info,board=board)
            else:
                wire = luna_viewer.viewer_request(turn.comment,style=style,speech_choice=choice)
                data = self._send(turn,'viewer_reply',wire,info)
            output = (luna_english.viewer_output(data,turn.comment) if english
                      else luna_viewer.viewer_output(data,comment=turn.comment,recent=recent))
            if board and output.speech not in board.answers():
                raise ValueError('LUNA_BOARD_MISMATCH')
            with self.store.connect() as db:
                if self.active(turn) and self._source(db, turn, viewer=True, board=board):
                    if board:
                        turn.metrics['luna_public_board'] = board.query
                    return output
        except Exception as exc:
            if (not info.get('reserved') and self.active(turn)
                    and info.get('failure') not in luna_budget.LIMITS
                    and info.get('failure') not in ('LUNA_SOURCE_UNAVAILABLE','DUPLICATE_LUNA_DISPATCH',
                                                    'INVALID_LUNA_RESERVATION')
                    and (not turn.controller.reply_playable or turn.controller.reply_playable())):
                # 一度も送っていない場合だけ、既存の返信処理に戻せる。
                LOG.warning('LUNA_VIEWER_NOT_SENT reason=%s',type(exc).__name__)
                return None
        raise ProviderError('LUNA_VIEWER_HELD')


def attach(stack, pipeline, slot, config_file):
    """明示設定のある定時枠だけ。鍵・設定に問題があっても配信は従来の経路で続ける。"""
    controller = pipeline.bridge.controller
    store = controller.store
    s = controller.s
    if (getattr(slot,'arm',None)!='ja-19' or not store.scheduled_budget or not s.api_enabled
            or not s.monthly_reply_llm_usd or s.mode!='cloud' or s.comment_source!='twitch'
            or not config_file.is_file()):
        return
    try:
        settings = Settings.read(config_file)
        caps = settings.limits
        if not (settings.tier or settings.viewer) or not min(caps.total,caps.hour,caps.day):
            return
        with store.connect() as db:
            spent = luna_budget.usage(db,time.time(),caps)
        key = load_key(settings.key_file)
        preconnect = all(spent[k] < getattr(caps,k) for k in ('hour','day','total'))
        service = LiveLuna(store, pipeline.inbox.session, slot, settings, key, preconnect=preconnect)
    except Exception as exc:
        LOG.warning('LUNA_DISABLED reason=%s',type(exc).__name__)
        return
    stack.callback(service.close)
    controller.luna_live = service
    LOG.info('LUNA_ENABLED tier=%s viewer=%s hour=%d day=%d total=%d',
             settings.tier,settings.viewer,caps.hour,caps.day,caps.total)
