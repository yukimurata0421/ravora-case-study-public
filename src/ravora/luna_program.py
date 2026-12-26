"""配信枠ごとの生成元と共通台帳。既存の起動設定では専用モードにしない。"""
from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime
from functools import partial
import math
import os
from pathlib import Path
import time
import tomllib
from types import SimpleNamespace

from ravora import luna_budget, luna_desk
from ravora.conversation import MemoryStore
from ravora.llm.ledger import LunaDispatch
from ravora.luna_live import LiveLuna, Settings
from ravora.luna_news import LunaBank, NewsModel
from ravora.luna_transport import WebSocket, require_websocket
from ravora.openai_voice import load_key
from ravora.providers import GeminiStreamConnection, GeminiText
from ravora.settings import SettingsError
from ravora.twitch_schedule import JST, slots_on


# 開発用の新規DBだけで検査する索引。通常起動・配備済みスキーマには追加しない。
PILOT_INDEXES = (
    """CREATE INDEX luna_turn_sent ON provider_calls(turn_id,json_extract(summary,'$.purpose'),
        COALESCE(json_extract(summary,'$.luna_sent_at'),prepared),
        json_extract(summary,'$.openai_reserved_microusd'),
        CASE WHEN state='accepted' THEN json_extract(summary,'$.luna_settled_microusd') END)
        WHERE provider='openai' AND attempted=1""",
    """CREATE INDEX luna_news_sent ON provider_calls(json_extract(summary,'$.luna_slot'),
        json_extract(summary,'$.luna_request_sha256')) WHERE provider='openai' AND attempted=1
        AND json_extract(summary,'$.luna_slot') IS NOT NULL""",
    """CREATE INDEX ja_news_bookings ON provider_calls(json_extract(summary,'$.ja_news_prep_slot'),
        json_extract(summary,'$.purpose'),json_extract(summary,'$.reply_reserved_microusd'))
        WHERE attempted=1 AND json_extract(summary,'$.ja_news_prep_slot') IS NOT NULL""",
)


class LunaOnlyStore(LunaDispatch, MemoryStore):
    """従来の予約入口を通ってもGeminiには送らせない。"""
    scheduled_budget = True

    def news_bank(self, slot, *, judge=None):
        return LunaBank(self,slot,perspective_judge=judge,learn_failures=judge is not None,
                        speech_store=getattr(self,'news_history',None))

    def extra_turn(self, slot, original):
        """一時的な時間上限で送信前に止まった編集だけ、後の準備回で再度予約できる。"""
        turn = original
        with self.connect() as db:
            while True:
                rows = db.execute("""SELECT t.status,t.viewer,t.usage_session,p.provider,p.state,
                          p.attempted,p.code,a.status,a.attempted,p.id
                    FROM conversation_turns t LEFT JOIN provider_calls p ON p.turn_id=t.turn_id
                    LEFT JOIN api_usage a ON a.id=p.id AND a.provider=p.provider AND a.turn_id=t.turn_id
                    WHERE t.turn_id=?""",(turn,)).fetchall()
                if not rows:
                    return turn
                # 予約後の通信エラー、処理中、応答不明、台帳欠損は一切再送しない。
                if (len(rows) != 1 or rows[0][:6] != ('held','series-preparation:ja',f'ja-news-prep-{slot}',
                          'openai','cancelled_before_send',0) or rows[0][6] not in (
                          'LOCAL_LUNA_HOUR_LIMIT','LOCAL_LUNA_DAY_LIMIT')
                        or rows[0][7:9] != ('cancelled_before_send',0)):
                    raise LookupError('PREVIOUS_NEWS_CALL')
                turn = original+'-deferred-'+rows[0][9]

    @classmethod
    def create_trial(cls, path):
        from ravora.llm.ledger import prepare_indexes
        os.close(os.open(path,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o600))
        store = cls(path)
        prepare_indexes(store,PILOT_INDEXES)
        return store


def local_settings(settings, *, arm='ja-19'):
    """返信・原稿以外にモデルを送る設定と別モデルの鍵を引き継がない。"""
    limit = settings.monthly_reply_llm_usd
    if (settings.mode != 'cloud' or settings.comment_source != 'twitch'
            or arm not in ('ja-19','en-11') or settings.language[:2] not in ('ja',arm[:2])
            or not settings.api_enabled
            or type(limit) not in (int,float) or not math.isfinite(limit) or limit <= 0):
        raise ValueError('LUNA_JAPANESE_SLOT_REQUIRED')
    return replace(settings, gemini_key='', memory_api_enabled=False,
                   memory_extractor='local_rules', semantic_memory_mode='off')


def selected(config, slot, root):
    """準備・事前検査・通常起動・再開で共通。未設定の版は従来の部分移行を維持。"""
    if getattr(slot, 'arm', None) not in ('ja-19', 'en-11'):
        return None
    live = config.get('twitch_live', {})
    english = slot.arm == 'en-11'
    method = live.get('en_generation' if english else 'ja_generation', 'mixed')
    if method == 'mixed':
        return None
    consent = 'allow_luna_english_articles' if english else 'allow_luna_public_articles'
    if (method != 'luna_only' or (not english and live.get('ja_program') != 'news_tier')
            or live.get(consent) is not True
            or slot not in slots_on(datetime.fromtimestamp(slot.start,JST).date())):
        raise SettingsError('INVALID_LUNA_PROGRAM')
    try:
        policy = Settings.read(Path(root)/'luna.json')
    except (ValueError, OSError, TypeError, AttributeError):
        raise SettingsError('LUNA_CONFIG_UNAVAILABLE') from None
    caps = policy.limits
    if not policy.viewer or not min(caps.total,caps.hour,caps.day):
        raise SettingsError('INVALID_LUNA_PROGRAM')
    if english:
        if not policy.public_interactions:
            raise SettingsError('INVALID_LUNA_PROGRAM')
        return replace(policy, arm=slot.arm, tier=False, public_board=False, judge_public_features=False)
    if not policy.tier or (policy.public_interactions and not policy.public_board):
        raise SettingsError('INVALID_LUNA_PROGRAM')
    return policy


def readiness(settings, policy, *, google_tts):
    """Luna専用でも、音声・表情の起動条件を従来どおり検査する。"""
    missing = settings.missing(google_tts=google_tts)
    if policy is None:
        return missing
    missing = [name for name in missing if name != 'GEMINI_API_KEY']
    try:
        load_key(policy.key_file)
    except (OSError,ValueError):
        missing.append('OPENAI_API_KEY')
    return missing


def schedule_store(root, slot, account):
    """スケジューラが枠を予約する前に既存の台帳を検査する。専用起動で初期化しない。"""
    from ravora.database import Database
    path = Path(root) / 'config.toml'
    config = tomllib.loads(path.read_text()) if path.exists() else {}
    policy = selected(config, slot, root)
    if policy is None:
        return Database(account)
    cls = JapaneseProgram if policy.arm == 'ja-19' else EnglishProgram
    return cls.open(Path(root)/'state',slot,policy,account=account).store


def check_launch(state, slot, policy):
    """接続・予約なしで、選択した枠の実台帳と残高を調べる。"""
    from ravora.llm import ledger
    cls = JapaneseProgram if slot.arm == 'ja-19' else EnglishProgram
    program = cls.open(state,slot,policy,readonly=True)
    with program.store.connect() as db:
        db.execute('BEGIN')
        return dict(schema=ledger.inspect(db), budget=luna_budget.status(db,policy.limits,time.time()),
                    public_interactions=policy.public_interactions,
                    allow_live_host_text=policy.allow_live_host_text,
                    judge_public_features=policy.judge_public_features)


def live_settings(settings, policy, *, google_tts):
    if policy is None:
        settings.require_ready(google_tts=google_tts)
        return settings
    clean = local_settings(settings,arm=policy.arm).validate()
    missing = readiness(clean, policy, google_tts=google_tts)
    if missing:
        raise SettingsError('MISSING_SETTINGS: '+', '.join(missing))
    return clean


def isolated_profiles(profiles, local):
    """既存の音声と構造化応答のデコーダを使い、両言語の旧通信路を閉じる。"""
    disabled = GeminiStreamConnection(replace(local,api_enabled=False))
    for language, (s, _, voice) in tuple(profiles.items()):
        if s.gemini_key or s.memory_api_enabled:
            raise ValueError('LUNA_PROGRAM_BINDING')
        profiles[language] = (s,GeminiText(s,disabled),voice)
    return profiles


class SlotProgram:
    """既存の原稿準備・ライブ進行がそれぞれ所有する接続を一つの台帳に結ぶ。

    接続は呼び出し元で用意する。APIキーを読んだり本番の設定を探したりしない。
    本文の送信可否はTier表や返信の有効化とは独立している。
    """
    def __init__(self, store, slot, settings, *, allow_article_text=False):
        if (not isinstance(store, LunaOnlyStore) or not store.scheduled_budget or slot.arm != self.arm
                or settings.arm != slot.arm or not settings.viewer
                or (settings.public_interactions and slot not in slots_on(datetime.fromtimestamp(slot.start,JST).date()))
                or (slot.arm == 'ja-19' and not settings.tier)
                or (slot.arm == 'en-11' and (not settings.public_interactions or settings.tier
                                            or settings.public_board or settings.judge_public_features))):
            raise ValueError('LUNA_PROGRAM_BINDING')
        self.store, self.slot, self.settings = store, slot, settings
        self.store.luna_public_interactions = settings.public_interactions is True
        self.store.judge_public_features = settings.judge_public_features is True
        self.allow_article_text = allow_article_text is True

    @classmethod
    def open(cls, state, slot, policy, *, account=None, readonly=False):
        """指定された既存の共有台帳を使う。別の空台帳で上限を再開しない。"""
        require_websocket()
        path = Path(state)/'conversation.sqlite3'
        from ravora.database import route
        backend = route(path)
        if backend is not None:
            if cls.arm != 'ja-19' or (account is not None and route(account) is not backend):
                raise SettingsError('LUNA_LEDGER_MISMATCH')
            return backend.japanese(slot,policy,readonly=readonly)
        if path.is_symlink():
            raise SettingsError('LUNA_LEDGER_MISMATCH')
        ledger = path.resolve(strict=True)
        if account is not None and Path(account).resolve(strict=True) != ledger:
            raise SettingsError('LUNA_LEDGER_MISMATCH')
        from ravora.luna_brief import brief
        store = LunaOnlyStore.existing(ledger,readonly=readonly)
        if cls.arm == 'ja-19':
            store.news_encoder = brief
        with store.connect() as db:
            if policy.public_interactions or policy.judge_public_features:
                from ravora.llm.ledger import require_current
                require_current(db)
            luna_budget.usage(db,time.time(),policy.limits)
        if cls.arm == 'ja-19' and (policy.public_interactions or policy.judge_public_features):
            from ravora.llm.ledger import japanese_history
            history = japanese_history(store)
            if history is not store:
                store.news_history = history
        return cls(store,slot,policy,allow_article_text=True)

    def preparation(self, stack):
        if self.arm != 'ja-19':
            raise SettingsError('LUNA_JAPANESE_SLOT_REQUIRED')
        return self.news(stack,WebSocket(load_key(self.settings.key_file)))

    def preparation_bank(self, local):
        """JEV は明示した場合だけ審査に使う。生成と再生は別々に根拠を照合する。"""
        if self.arm != 'ja-19':
            raise SettingsError('LUNA_JAPANESE_SLOT_REQUIRED')
        if not self.settings.judge_public_features:
            return self.store.news_bank(self.slot)
        if (not self.allow_article_text or not local.jev_key or not local.api_enabled
                or local.mode != 'cloud' or getattr(self.store,'readonly',False)):
            raise SettingsError('LUNA_FEATURE_REVIEW_UNAVAILABLE')
        from ravora.jev_news import JevNews
        from ravora.llm.jev.features import Ledger
        slot = self.slot.start
        ledger = Ledger(self.store,slot,lambda: slot-6*3600 <= time.time() < slot-240)
        return self.store.news_bank(self.slot,judge=JevNews(ledger,local.jev_key))

    def attach_live(self, stack, pipeline, *, launch_stop=None):
        """不在時の他社への再送をしない。ニュースは視聴者返信と接続を共有しない。"""
        with self.store.connect() as db:
            spent = luna_budget.usage(db,time.time(),self.settings.limits)
        key = load_key(self.settings.key_file)
        warm = all(spent[k] < getattr(self.settings.limits,k) for k in ('hour','day','total'))
        self.attach(stack,pipeline,transport=WebSocket,key=key,preconnect=warm)
        session = pipeline.inbox.session
        pipeline.luna_news = self.news(stack,WebSocket(key),session=session,opening=launch_stop is not None,
            current=lambda: pipeline.inbox.session == session and not pipeline.stop.is_set()
            and (launch_stop is None or not launch_stop.is_set()))

    def news(self, stack, connection, *, session=None, current=lambda: True, opening=False):
        return stack.enter_context(NewsModel(
            self.store, self.slot.start, self.settings.limits, connection, session=session,
            allow_article_text=self.allow_article_text, current=current,language=self.slot.language,opening=opening))

    def build(self, stack, settings, config, audio, *, program_profiles, make_pipeline,
              transport, news_connection, key=None, named_order=False, english_viewer=False):
        """配信開始前の構成を作る。接続・番組送出・外部審査は開始しない。"""
        local = local_settings(settings,arm=self.arm).validate()
        profiles = isolated_profiles(program_profiles(local, config, twitch=True),local)
        local = profiles[self.slot.language][0]
        with ExitStack() as resources:
            pipeline = make_pipeline(local,self.store,audio,profiles=profiles)
            try:
                self.attach(resources,pipeline,transport=transport,key=key,named_order=named_order,
                            english_viewer=english_viewer)
                pipeline.luna_news = self.news(resources,news_connection,
                    session=pipeline.inbox.session,current=lambda: not pipeline.stop.is_set())
            finally:
                # 先に委譲したワーカーを止めてから、使用していた接続を閉じる。
                resources.callback(pipeline.close)
            stack.enter_context(resources.pop_all())
        return pipeline, profiles

    def attach(self, stack, pipeline, *, transport, key=None, preconnect=False, named_order=False,
               english_viewer=False):
        controller = pipeline.bridge.controller
        if (controller.store is not self.store or pipeline.inbox.store is not self.store
                or getattr(controller,'luna_live',None) is not None
                or controller.s.language[:2] != self.slot.language
                or controller.s != local_settings(controller.s,arm=self.arm)
                or controller.memory_worker.remote or not self.store.scheduled_budget):
            raise ValueError('LUNA_PROGRAM_BINDING')
        writer = luna_desk
        if named_order:
            writer = SimpleNamespace(draft_request=luna_desk.draft_request, finish_text=luna_desk.finish_text,
                                     proof_request=partial(luna_desk.proof_request, explicit=True),
                                     final_check=luna_desk.final_check)
        provider = LiveLuna(self.store, pipeline.inbox.session, self.slot, self.settings,
                            key, transport=transport, preconnect=preconnect, writer=writer,
                            english_viewer=english_viewer)
        stack.callback(provider.close)
        if (self.arm=='ja-19' and self.allow_article_text and provider.public_interactions
                and self.settings.article_reference_model is not None):
            provider.article_index = self.article_index(self.settings.article_reference_model)
        controller.luna_live = provider
        stack.callback(delattr,controller,'luna_live')
        return provider

    def article_index(self, folder):
        from ravora.air_reference import Index
        return Index(folder)


class JapaneseProgram(SlotProgram):
    arm = 'ja-19'


class EnglishProgram(SlotProgram):
    """英語枠は記事と視聴者返信だけ。日本語の事前原稿・Tier表を開かない。"""
    arm = 'en-11'
