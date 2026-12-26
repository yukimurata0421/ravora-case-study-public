#!/usr/bin/env python3
"""本人から受け付けた削除申請と対象件数を読み取る。本文、名前、アカウントIDは表示しない。"""
import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from ravora.twitch_privacy import request_id
from ravora.database import reader, route


def read(path):
    return reader(path, timeout=2)


def copies(archive, receipts, turns):
    result = {'chat_text': None, 'spoken_text': None}
    if archive is None:
        return result
    for key, name, ids, query in (
        ('chat_text', 'chat-history.sqlite3', receipts,
         'SELECT count(*) FROM chat_history WHERE receipt=? AND (comment_text IS NOT NULL OR spoken_reply IS NOT NULL)'),
        ('spoken_text', 'spoken.sqlite3', turns, 'SELECT count(*) FROM speech WHERE turn_id=?')):
        path = archive/name
        if path.is_file():
            with read(path) as db:
                result[key] = sum(db.execute(query, (x,)).fetchone()[0] for x in ids)
    return result


def pending(source, archive=None):
    queue = source.with_name(source.name + '.twitch-privacy.sqlite3')
    if route(queue) is None and not queue.exists():
        return []
    with read(queue) as private, read(source) as db:
        result = []
        for viewer, channel, posted, received in private.execute("""SELECT viewer,channel,requested,received
                FROM requests WHERE completed IS NULL ORDER BY received"""):
            keys = viewer, channel, posted
            item = dict(request=request_id(*keys),
                        received_jst=datetime.fromtimestamp(received, timezone(timedelta(hours=9))).isoformat(),
                        status='pending')
            where = "s.platform='twitch' AND s.viewer_key=? AND s.stream_id=? AND s.published_at<=?"
            item['sources'], item['not_removed'] = db.execute(
                'SELECT count(*),count(*) FILTER (WHERE is_deleted=0) FROM source_events s WHERE '+where, keys).fetchone()
            item['active_notes'] = db.execute("""SELECT count(DISTINCT m.memory_id) FROM source_events s
                JOIN memory_sources x ON x.event_id=s.id JOIN memory_items m USING(memory_id)
                WHERE m.deleted_at IS NULL AND """+where, keys).fetchone()[0]
            item['calls_by_provider'] = dict(db.execute("""SELECT p.provider,count(*) FROM source_events s
                JOIN conversation_turns t ON t.source_event_id=s.id JOIN provider_calls p ON p.turn_id=t.turn_id
                WHERE p.attempted=1 AND """+where+' GROUP BY p.provider', keys))
            rows = db.execute('''SELECT s.id,t.turn_id FROM source_events s
                LEFT JOIN conversation_turns t ON t.source_event_id=s.id WHERE '''+where, keys).fetchall()
            item['archives'] = copies(archive, {r[0] for r in rows}, {r[1] for r in rows if r[1]})
            result.append(item)
        return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', type=Path, default=ROOT/'state')
    parser.add_argument('--archive', type=Path, help='履歴DBと発話DBの保管ディレクトリ')
    args = parser.parse_args()
    print(json.dumps(pending(args.state/'conversation.sqlite3', args.archive), ensure_ascii=False, indent=2))
