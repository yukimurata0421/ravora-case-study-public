"""返答の送信・合成・再生前に発話元を毎回読み直す。確認結果は使い回さない。"""

from ravora import voice_db_trace


def status_row(db, turn):
    return db.execute(
        'SELECT t.status,s.is_deleted,s.raw_purged_at FROM conversation_turns t '
        'JOIN source_events s ON s.id=t.source_event_id WHERE t.turn_id=?', (turn,)
    ).fetchone()


def available(store, turn):
    with voice_db_trace.stage(6), store.connect() as db:
        select = getattr(db, 'voice_source_status', None) if getattr(store, 'console_allowance', None) else None
        row = select(turn) if select else status_row(db, turn)
    return bool(row and row[0] not in ('cancelled', 'source_removed', 'source_expired')
                and row[1] == 0 and row[2] is None)
