"""開発版の本人用セッション。永続支出の処理はSTTの起動・終了から独立させる。"""
from contextlib import contextmanager

from ravora.llm.openai.voice import VoiceHistory
from ravora.luna_settlement import FileReceipts, RedisReceipts, Settlement, require


@contextmanager
def accounting(store, pending, *, monthly=None):
    """受け付け前に開始し、全生成が終了してから閉じる。再起動でも同じ領域・鍵を使う。"""
    require(type(pending) in (FileReceipts, RedisReceipts), 'PRIVATE_OUTBOX_REQUIRED')
    require(not hasattr(store, 'owner_settlement') and not hasattr(store, 'owner_history'),
            'DUPLICATE_OWNER_LEDGER')
    history = VoiceHistory(monthly)
    worker = Settlement(store, pending)
    with worker:
        history.prime(store)
        store.owner_settlement = worker
        store.owner_history = history
        try:
            yield worker, history
        finally:
            del store.owner_history
            del store.owner_settlement
    require(worker.health()['pending'] == 0, 'UNSETTLED_OWNER_USAGE')


def articles(store, directory, *, view_only=False):
    """既存の限定ビューで候補を再確認する。索引が作れなければ従来の語句検索を維持。"""
    from ravora.article_semantic import attach
    if attach(store, directory, view_only=view_only):
        store.article_candidates.view_only = view_only
        return True
    return False


class _ViewOnly:
    """索引用SQLを持たない限定ビュー。従来の全文照会を変更しない。"""
    cache = None
    view_only = True
    # 意味検索だけを持ち、語句検索には専用の索引がない接続。
    unindexed_documents = True

    def select(self, db, condition, *, current=None):
        return None


def prepare_articles(store, directory):
    """開発用の入口。本人の接続以外に候補や索引を付けない。"""
    from ravora.luna_budget import ConsoleLimits
    require(isinstance(getattr(store, 'console_allowance', None), ConsoleLimits)
            and store.console_owner and store.luna_only and not store.scheduled_budget,
            'OWNER_LEDGER_REQUIRED')
    original = getattr(store, 'article_candidates', None)
    if original is None:
        store.article_candidates = _ViewOnly()
    use_views = original is None or getattr(original, 'window', None) is None
    if articles(store, directory, view_only=use_views):
        return dict(store.article_candidates.semantic.stats)
    if original is None:
        del store.article_candidates
    return {}


def journal(directory):
    """開発用の専用領域でだけ作成。鍵の欠落・破損時は既存明細を別鍵で上書きしない。"""
    import fcntl
    import os
    import stat
    directory = directory.resolve(strict=True)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        attrs = os.fstat(fd)
        require(attrs.st_uid == os.getuid() and not attrs.st_mode & 0o077, 'PRIVATE_DIRECTORY_REQUIRED')
        fcntl.flock(fd, fcntl.LOCK_EX)
        name = 'owner.key'
        if name not in os.listdir(fd):
            require(not os.listdir(fd), 'MISSING_RECEIPT_KEY')
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            with os.fdopen(os.open(name, flags, 0o600, dir_fd=fd), 'wb') as stream:
                stream.write(os.urandom(32))
                stream.flush()
                os.fsync(stream.fileno())
            os.fsync(fd)
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(name, flags, dir_fd=fd), 'rb') as stream:
            info = os.fstat(stream.fileno())
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid()
                    and not info.st_mode & 0o077 and info.st_size == 32, 'INVALID_RECEIPT_KEY')
            secret = stream.read(33)
            require(len(secret) == 32, 'INVALID_RECEIPT_KEY')
    finally:
        os.close(fd)
    pending = FileReceipts(directory, secret)
    for key, raw in pending.items():
        pending.open(key, raw)
    return pending
