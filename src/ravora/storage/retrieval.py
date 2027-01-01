"""記憶の検索と、プロンプト用の出典付き候補の選別。外部モデルへの送信は行わない。"""

import json
import re

from ravora.context_prompt import context_text
from ravora.developer_identity import memory_source_filter
from ravora.memory_extraction import acknowledgment, session_recap


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def bounded(items, limit, max_chars):
    selected = []
    for item in items:
        if len(selected) >= limit:
            break
        if len(encoded(selected + [item])) <= max_chars:
            selected.append(item)
    return selected


def find_episodes(connect, viewer, query, *, scope, limit, max_chars, clock):
    """語句、継続中の話、直近の話を同じ所有者・公開範囲・有効期限で検索する。"""
    if (
        scope not in ('offline', 'cloud')
        or type(limit) is not int
        or not 1 <= limit <= 12
        or not 800 <= max_chars <= 8000
    ):
        raise ValueError('INVALID_EPISODE_LIMITS')
    if session_recap(query) or acknowledgment(query):
        return []
    now = clock()
    where = """m.viewer_key=? AND m.scope=? AND m.review_state='approved'
        AND m.sensitivity='non_sensitive' AND m.deleted_at IS NULL AND m.expires_at>?
        AND NOT EXISTS(SELECT 1 FROM memory_sources x JOIN source_events s ON s.id=x.event_id
            WHERE x.memory_id=m.memory_id AND (s.is_deleted=1 OR s.viewer_key!=m.viewer_key))
        AND NOT EXISTS(SELECT 1 FROM memory_episodes next JOIN memory_items n ON n.memory_id=next.memory_id
            WHERE next.previous_memory_id=m.memory_id AND next.link_state='confirmed'
              )"""
    where += memory_source_filter(viewer)
    columns = 'm.memory_id,m.summary,m.tags,m.created_at,e.episode_id,e.subject_quote,e.event_state,e.state_quote,e.time_quote,e.previous_memory_id,e.relation,e.link_state'
    base = ' FROM memory_items m INDEXED BY memory_owner_recent JOIN memory_episodes e ON e.memory_id=m.memory_id'
    lexical_base = ' FROM memory_fts CROSS JOIN memory_items m ON m.rowid=memory_fts.rowid JOIN memory_episodes e ON e.memory_id=m.memory_id'
    params = (viewer, scope, now)
    words = re.findall(r'[^\W_]+', query[:1000])[:16]
    match = ' OR '.join('"' + w + '"' for w in words)
    with connect() as db:
        lexical = (
            db.execute(
                'SELECT '
                + columns
                + lexical_base
                + ' WHERE '
                + where
                + ' AND memory_fts MATCH ? ORDER BY bm25(memory_fts),m.created_at DESC LIMIT 12',
                (*params, match),
            ).fetchall()
            if match
            else []
        )
        opened = db.execute(
            'SELECT '
            + columns
            + base
            + ' WHERE '
            + where
            + " AND e.event_state IN ('unknown','ongoing','waiting') ORDER BY m.created_at DESC LIMIT 12",
            params,
        ).fetchall()
        recent = db.execute(
            'SELECT ' + columns + base + ' WHERE ' + where + ' ORDER BY m.created_at DESC LIMIT 12', params
        ).fetchall()
    # Interleave, so stopword FTS hits cannot starve nonlexical open events.
    rows = []
    seen = set()
    for i in range(12):
        for group in (lexical, opened, recent):
            if i >= len(group) or group[i][0] in seen:
                continue
            row = group[i]
            seen.add(row[0])
            names = (
                'memory_id',
                'summary',
                'tags',
                'created_at',
                'episode_id',
                'subject_quote',
                'event_state',
                'state_quote',
                'time_quote',
                'previous_memory_id',
                'relation',
                'link_state',
            )
            entry = dict(zip(names, row))
            entry['tags'] = json.loads(entry['tags'])
            entry['claim_kind'] = 'viewer_report'
            entry['state_kind'] = 'model_interpretation'
            rows.append(entry)
    return bounded(rows, limit, max_chars)


def select_context(groups, limit, max_chars):
    """許可済みの候補を階層ごとに配分し、過去の返答の重複と送信量を抑える。"""
    # Reserve room for every tier; higher tiers get more space. Bound the
    # actual serialized provider payload, including provenance and labels.
    limits = {1: (limit - 1) // 2, 2: max(1, (limit - (limit - 1) // 2) // 2)}
    limits[3] = limit - limits[1] - limits[2]
    budgets = {
        1: max_chars // 2,
        2: max_chars * 3 // 10,
        3: max_chars - max_chars // 2 - max_chars * 3 // 10,
    }
    selected = []
    turns = set()
    for tier in (1, 2, 3):
        used = 0
        count = 0
        for original in groups[tier]:
            if count >= limits[tier]:
                break
            if tier == 3 and original.get('source_turn_id') in turns:
                continue
            entry = dict(original)
            entry['text'] = ''
            overhead = len(json.dumps(entry, ensure_ascii=False, separators=(',', ':'))) + 1
            room = min(800, budgets[tier] - used - overhead)
            if room < 40:
                break
            entry['text'] = original['text'][:room]
            if len(context_text(selected + [entry])) > max_chars:
                break
            selected.append(entry)
            count += 1
            used += len(json.dumps(entry, ensure_ascii=False, separators=(',', ':'))) + 1
            if entry.get('source_turn_id'):
                turns.add(entry['source_turn_id'])
    return selected
