"""日本語枠での台帳、視聴者設定、セッション専用のキャッシュ。"""

from contextlib import contextmanager, nullcontext
from pathlib import Path
import logging
import threading

from ravora import luna_budget, luna_program
from ravora.postgres.client import Client, Target, Session
from ravora.postgres.migration import schema_digest

__all__ = ['Target', 'Session', 'Store', 'JapaneseProgram']


class _PostgresBackend(Client):
    """移行済みスキーマのみ使用する。pathは会話台帳の論理パス。"""

    def __init__(self, target, path, *, readonly=False, transient=None):
        self.path = Path(path)
        self.transient = transient
        self._privacy_blocked = threading.Event()
        if self._privacy_conflict():
            raise ValueError('SEPARATE_POSTGRES_PRIVACY_REQUIRED')
        if transient is not None:
            self.window = transient.window
        super().__init__(target, schema_digest(), readonly=readonly)

    @classmethod
    def existing(cls, *args, **kwargs):
        raise ValueError('EXPLICIT_POSTGRES_TARGET_REQUIRED')

    @classmethod
    def create_trial(cls, *args, **kwargs):
        raise ValueError('EXPLICIT_POSTGRES_TARGET_REQUIRED')

    def _privacy_conflict(self):
        # 移行元と開発用作業先は分離する。起動後に旧設定が現れた場合も、
        # 消えた直後に未移行の拒否を見落とさないよう、この枠では再許可しない。
        from ravora.twitch_privacy import preferences_path

        if self._privacy_blocked.is_set():
            return True
        try:
            preferences_path(self).lstat()
        except FileNotFoundError:
            return False
        except OSError:
            pass
        self._privacy_blocked.set()
        logging.getLogger(__name__).error('POSTGRES_PRIVACY_CONFLICT')
        return True

    def privacy_preferences(self, viewers):
        if not viewers:
            return {}
        if self._privacy_conflict():
            return {viewer: (1, 0.0) for viewer in viewers}
        current = getattr(self._sessions, 'current', None)
        with nullcontext(current) if current else self.connect() as db:
            rows = db.execute(
                """SELECT viewer,disabled,published FROM privacy_preferences
                              WHERE viewer=ANY(?::text[])""",
                (list(viewers),),
            )
            return {viewer: (disabled, stamp) for viewer, disabled, stamp in rows}

    def privacy_command(self, owner, channel, command, published, received):
        # 受信処理が後で失敗しても、保存拒否と削除依頼は別トランザクションで確定済みにする。
        # 自分の受信ロックを再取得せず、同じ視聴者の行と未処理依頼の一意制約で競合を解決する。
        from ravora.twitch_privacy import COMMANDS

        if command not in COMMANDS:
            raise ValueError('UNKNOWN_PRIVACY_COMMAND')
        # 競合中に再許可は受け付けない。保存拒否と削除依頼は引き続き記録する。
        if self._privacy_conflict() and command == '!ray-on':
            return (1, published)
        with self.connect() as db:
            if command == '!ray-delete':
                db.execute(
                    """INSERT INTO privacy_requests(viewer,channel,requested,received)
                    VALUES(?,?,?,?) ON CONFLICT DO NOTHING""",
                    (owner, channel, published, received),
                )
            db.execute(
                """INSERT INTO privacy_preferences VALUES(?,?,?)
                ON CONFLICT(viewer) DO UPDATE SET disabled=excluded.disabled,published=excluded.published
                WHERE excluded.published>privacy_preferences.published OR
                    (excluded.published=privacy_preferences.published AND excluded.disabled=1)""",
                (owner, int(command != '!ray-on'), published),
            )
            disabled, stamp = db.execute(
                'SELECT disabled,published FROM privacy_preferences WHERE viewer=?', (owner,)
            ).fetchone()
            # 遅着した古い拒否の結果で、同じバッチに適用中の全面保留を解除しない。
            return (1 if self._privacy_blocked.is_set() else disabled, stamp)

    def record_reaction(self, turn_id, value):
        super().record_reaction(turn_id, value)
        if self.transient is not None:
            self.transient.state(turn_id, emotion=value.get('reaction', ''))

    def finish(self, turn_id, reply, status, metrics):
        super().finish(turn_id, reply, status, metrics)
        if self.transient is not None:
            self.transient.state(turn_id, 'generated' if status == 'completed' else 'stopped')

    def played(self, turn_id, **kwargs):
        played = super().played(turn_id, **kwargs)
        if played and self.transient is not None:
            self.transient.state(turn_id, 'played')
        return played

    def cancel_turn(self, turn_id):
        super().cancel_turn(turn_id)
        if self.transient is not None:
            self.transient.state(turn_id, 'cancelled', 'neutral')

    def article_index(self, folder):
        from ravora.air_reference import Index
        from ravora.postgres.vectors import Vectors

        return Index(folder, vectors=lambda: Vectors(self.target, cache=self.transient))

    def backup(self, destination):
        from .backup import backup

        return backup(self, destination)

    def migrate(self, *args):
        raise ValueError('USE_POSTGRES_MIGRATIONS')


class Store(_PostgresBackend, luna_program.LunaOnlyStore):
    """日本語枠のモデル制約、送信前検査、履歴を通常のLuna専用ストアと共有する。"""

    def news_bank(self, slot, *, judge=None):
        from ravora.postgres.news import NewsBank

        return NewsBank(self, slot, perspective_judge=judge, learn_failures=judge is not None)


class JapaneseProgram(luna_program.JapaneseProgram):
    def article_index(self, folder):
        return self.store.article_index(folder)

    @classmethod
    @contextmanager
    def session(cls, target, cache_socket, state, slot, policy, *, readonly=False):
        """枠を抜けたときに台帳のプールと、その枠の一時状態だけを閉じる。"""
        from contextlib import closing
        from ravora.postgres.transient import Runtime

        with closing(Runtime(cache_socket)) as runtime:
            program = cls.open(target, state, slot, policy, readonly=readonly, transient=runtime)
            try:
                yield program
            finally:
                program.store.close()

    @classmethod
    def open(cls, target, state, slot, policy, *, readonly=False, transient=None):
        from ravora.luna_brief import brief
        from ravora.luna_transport import require_websocket
        import time

        require_websocket()
        anchor = Path(state) / 'conversation.sqlite3'
        if anchor.is_symlink() or anchor.exists():
            raise ValueError('SEPARATE_POSTGRES_RUNTIME_DIRECTORY_REQUIRED')
        store = Store(target, anchor, readonly=readonly, transient=transient)
        try:
            store.news_encoder = brief
            from ravora.postgres.migration import check_auxiliary
            from ravora.llm.ledger import require_current

            with store.connect() as db:
                require_current(db)
                check_auxiliary(db)
                luna_budget.usage(db, time.time(), policy.limits)
            return cls(store, slot, policy, allow_article_text=True)
        except BaseException:
            store.close()
            raise
