"""専用モードで使う既存台帳の版と索引。通常起動で移行や修復は行わない。"""
from hashlib import sha256

from ravora.database import MIGRATIONS, SCHEMA_VERSION
from ravora.adapters.errors import ProviderError
from ravora.settings import SettingsError


class LunaDispatch:
    """配信と高速会話の両方で、既存の送信処理からGeminiへ戻ることを防ぐ。"""
    luna_only = True

    def dispatch_budgeted_reply(self, key, input_bytes, output_tokens, attempts, monthly_usd):
        raise ProviderError('LUNA_NO_EXTERNAL_FALLBACK')

    def dispatch_memory_call(self, job, key):
        raise ProviderError('LUNA_NO_EXTERNAL_FALLBACK')

    @classmethod
    def _call_state(cls, db, key, state, *, attempted=False, code=None):
        if attempted and db.execute("SELECT 1 FROM provider_calls WHERE id=? AND provider='gemini'",
                                    (key,)).fetchone():
            raise ProviderError('LUNA_NO_EXTERNAL_FALLBACK')
        super()._call_state(db, key, state, attempted=attempted, code=code)


def definitions(directory):
    return [(int(p.name[:3]),p.name,sha256(p.read_text().encode()).hexdigest())
            for p in sorted(directory.glob('[0-9][0-9][0-9]_*.sql'))]


def inspect(db):
    version, = db.execute('PRAGMA user_version').fetchone()
    rows = db.execute('SELECT version,name,sha256 FROM schema_migrations ORDER BY version').fetchall()
    expected = definitions(MIGRATIONS)
    if [v for v,_,_ in expected] != list(range(1,SCHEMA_VERSION+1)) or not expected:
        raise SettingsError('LUNA_MIGRATIONS_INVALID')
    same = version == len(rows) and rows == expected[:version]
    return dict(installed=version,required=SCHEMA_VERSION,matched=same,
                pending=[row[1] for row in expected[version:]] if same else None)


def require_current(db):
    state = inspect(db)
    if not state['matched']:
        raise SettingsError('LUNA_LEDGER_MIGRATION_MISMATCH')
    if state['pending']:
        raise SettingsError('LUNA_LEDGER_UPGRADE_REQUIRED')


def japanese_history(account):
    """共有台帳を40に固定した日本語配備版では、口調・審査履歴は既存の42版、再生確認は40版から読む。"""
    from ravora.database import Database
    if SCHEMA_VERSION >= 42:
        return account
    directory = MIGRATIONS.with_name('feature_migrations')
    expected = definitions(directory)
    if (SCHEMA_VERSION != 40 or directory.is_symlink()
            or expected[:40] != definitions(MIGRATIONS)
            or [row[:2] for row in expected[40:]] != [
                (41, '041_ray_speech.sql'), (42, '042_ray_news_failures.sql')]):
        raise SettingsError('LUNA_HISTORY_DEFINITIONS')
    path = account.path.parent / 'ja-features' / 'speech.sqlite3'
    if path.parent.is_symlink() or path.is_symlink():
        raise SettingsError('LUNA_HISTORY_PATH')
    history = Database.existing(path, readonly=account.readonly)
    with history.connect() as db:
        db.execute('BEGIN')
        applied = db.execute('SELECT version,name,sha256 FROM schema_migrations ORDER BY version').fetchall()
        if db.execute('PRAGMA user_version').fetchone() != (42,) or applied != expected:
            raise SettingsError('LUNA_HISTORY_MISMATCH')
        for table in ('ray_news_plans', 'ray_news_failures', 'ray_speech_profile', 'ray_speech_history'):
            db.execute(f'SELECT 1 FROM {table} LIMIT 0')
    history.broadcast_source = Database.existing(account.path, readonly=True)
    return history


def index_state(db, statements):
    missing = []
    for statement in statements:
        name = statement.split()[2]
        if hasattr(type(db), 'ledger_index'):
            from ravora.luna_program import PILOT_INDEXES
            if statement not in PILOT_INDEXES:
                raise SettingsError('LUNA_LEDGER_INDEX_MISMATCH')
            valid = db.ledger_index(name)
            if valid is None:
                missing.append(name)
            elif not valid:
                raise SettingsError('LUNA_LEDGER_INDEX_MISMATCH')
            continue
        row = db.execute("SELECT sql FROM sqlite_master WHERE type='index' AND name=?",(name,)).fetchone()
        if not row:
            missing.append(name)
        elif row[0].split() != statement.split():
            raise SettingsError('LUNA_LEDGER_INDEX_MISMATCH')
    return missing


def prepare_indexes(store, statements):
    """明示的に準備したコピーでのみ呼ぶ。同名で定義の異なる索引を上書きしない。"""
    with store.connect() as db:
        if hasattr(type(db), 'ledger_index'):
            raise SettingsError('LUNA_INDEX_SETUP_SQLITE_TRIAL_ONLY')
        db.execute('BEGIN IMMEDIATE')
        require_current(db)
        missing = index_state(db,statements)
        for statement in statements:
            if statement.split()[2] in missing:
                db.execute(statement)
        if index_state(db,statements):
            raise SettingsError('LUNA_LEDGER_INDEX_MISMATCH')
    return missing
