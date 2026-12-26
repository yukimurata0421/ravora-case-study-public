#!/usr/bin/env python3
"""Twitch・YouTubeの会話と計測値を私有の履歴DBに転記する。"""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'src'))
from ravora.database import reader, route


APPLICATION_ID = 0x52415948  # RAYH
SCHEMA = """
CREATE TABLE chat_history (
    receipt TEXT PRIMARY KEY, platform TEXT NOT NULL, stream_id TEXT NOT NULL,
    published_at REAL, received_at REAL NOT NULL, session TEXT,
    turn_id TEXT, group_parent TEXT, comment_text TEXT, spoken_reply TEXT,
    outcome TEXT NOT NULL, reason TEXT, deleted INTEGER NOT NULL CHECK(deleted IN (0,1)),
    deleted_at REAL, turn_started_at REAL, public_output_ready_ms REAL, first_pcm_ms REAL,
    reaction_ms REAL, program_started_at REAL, program_start_method TEXT,
    last_program_audio_at REAL, playback_ack_at REAL, player_started_at REAL,
    player_evidence TEXT, reason_evidence TEXT,
    CHECK (deleted=0 OR (comment_text IS NULL AND spoken_reply IS NULL))
) WITHOUT ROWID
"""
TIMINGS = """
CREATE VIEW chat_latency AS SELECT receipt, platform, received_at, outcome,
    received_at-published_at AS arrival_s,
    turn_started_at-received_at AS wait_s, public_output_ready_ms/1000.0 AS text_s,
    (first_pcm_ms-public_output_ready_ms)/1000.0 AS tts_s,
    program_started_at-turn_started_at-first_pcm_ms/1000.0 AS playout_wait_s,
    program_started_at-received_at AS receive_to_speech_s,
    program_started_at-published_at AS event_to_speech_s,
    playback_ack_at-received_at AS receive_to_played_s,
    player_started_at-published_at AS event_to_player_s
FROM chat_history
"""

# The source's unique (platform,stream_id,external_event_id) index also pages old deletions.
SOURCE = """
SELECT s.id AS receipt, s.platform, s.stream_id, s.external_event_id, s.published_at,
       s.received_at, s.is_deleted, s.deleted_at,
       CASE WHEN s.is_deleted=0 AND s.raw_purged_at IS NULL THEN nullif(s.text,'') END AS comment_text,
       s.raw_purged_at, coalesce(o.session,i.session,t.usage_session) AS session,
       t.turn_id, c.group_of AS group_parent, t.status AS turn_status, t.played,
       t.created_at AS turn_started_at, t.metrics,
       coalesce(o.status,i.status) AS intake_status, coalesce(o.reason,i.reason,o.intake_reason) AS reason,
       o.first_written, o.last_written AS last_program_audio_at, o.played_at AS studio_played,
       o.player_at AS player_started_at,
       (SELECT max(u.playback_ack_at) FROM utterances u WHERE u.turn_id=t.turn_id) AS utterance_ack,
       CASE WHEN s.is_deleted=0 AND s.raw_purged_at IS NULL THEN
           (SELECT group_concat(text,' ') FROM
               (SELECT u.text FROM utterances u WHERE u.turn_id=t.turn_id AND
                u.playback_ack_at IS NOT NULL AND u.text!='' ORDER BY u.chunk_index))
       END AS spoken_reply
FROM source_events s
LEFT JOIN studio_inputs o ON o.receipt=s.id
LEFT JOIN comment_inbox i ON i.receipt=s.id
LEFT JOIN chat_candidates c ON c.receipt=s.id
LEFT JOIN conversation_turns t ON t.source_event_id=s.id AND t.turn_id=coalesce(
    o.turn_id,i.turn_id,(SELECT v.turn_id FROM conversation_turns v WHERE v.source_event_id=s.id
        ORDER BY EXISTS(SELECT 1 FROM utterances a WHERE a.turn_id=v.turn_id AND a.playback_ack_at IS NOT NULL) DESC,
                 v.created_at DESC,v.turn_id DESC LIMIT 1))
WHERE s.platform=? {after}
ORDER BY s.stream_id,s.external_event_id LIMIT 256
"""


def initialize(db):
    identity = db.execute('PRAGMA application_id').fetchone()[0]
    version = db.execute('PRAGMA user_version').fetchone()[0]
    if identity == APPLICATION_ID and version == 1:
        return
    if identity or version or db.execute('SELECT 1 FROM sqlite_master LIMIT 1').fetchone():
        raise ValueError('Destination is not a supported Ray history database')
    db.execute(SCHEMA)
    db.execute('CREATE INDEX history_platform_time ON chat_history(platform,received_at)')
    db.execute(TIMINGS)
    db.execute(f'PRAGMA application_id={APPLICATION_ID}')
    db.execute('PRAGMA user_version=1')


def read_pages(db):
    for platform in ('twitch', 'youtube'):
        key = ()
        while True:
            after = 'AND (s.stream_id,s.external_event_id)>(?,?)' if key else ''
            rows = db.execute(SOURCE.format(after=after), (platform, *key)).fetchall()
            if not rows:
                break
            yield from rows
            key = rows[-1]['stream_id'], rows[-1]['external_event_id']


def history_row(source, row):
    metrics = json.loads(row['metrics'] or '{}')
    data = {k: row[k] for k in (
        'receipt','platform','stream_id','published_at','received_at','session','turn_id','group_parent',
        'comment_text','spoken_reply','deleted_at','turn_started_at','last_program_audio_at','player_started_at')}
    for name in ('public_output_ready_ms','first_pcm_ms','reaction_ms'):
        data[name] = metrics.get(name)
    data['deleted'] = int(bool(row['is_deleted'] or row['intake_status']=='removed' or row['turn_status']=='source_removed'))
    data['player_evidence'] = 'studio_inputs.player_at' if row['player_started_at'] is not None else None
    data['program_started_at'] = row['first_written']
    data['program_start_method'] = 'first_written' if row['first_written'] is not None else None
    elapsed = metrics.get('live_program', {}).get('turn_to_program_signal_ms')
    if data['program_started_at'] is None and elapsed is not None and row['turn_started_at'] is not None:
        data['program_started_at'] = row['turn_started_at'] + elapsed / 1000.0
        data['program_start_method'] = 'turn_timer_estimate'
    data['playback_ack_at'] = row['utterance_ack'] or row['studio_played']
    status = row['intake_status']
    reason = row['reason']
    provenance = 'intake' if reason else None
    if status is None and (data['playback_ack_at'] is not None or row['played']):
        status = 'played'
    if not reason and row['turn_id'] and not data['playback_ack_at'] and row['turn_status'] in ('failed','source_expired'):
        # JEV can fail in parallel with a successful reply. Only a known blocking budget
        # code identifies the failure after source expiry has erased the terminal state.
        failure = source.execute("""SELECT code FROM provider_calls WHERE turn_id=?
            AND provider IN ('gemini','tts') AND code IS NOT NULL
            AND (?='failed' OR code IN ('LOCAL_MONTHLY_REPLY_LLM_LIMIT','LOCAL_MONTHLY_TTS_LIMIT'))
            ORDER BY updated DESC,id DESC LIMIT 1""", (row['turn_id'], row['turn_status'])).fetchone()
        if failure:
            reason, provenance = failure[0], 'provider_calls'
            status = status or 'failed'
    if status is None and row['turn_status'] not in ('source_expired','completed'):
        status = row['turn_status']
    data.update(outcome=status or 'unknown', reason=reason, reason_evidence=provenance)
    return data


def merge(db, data):
    old = db.execute('SELECT * FROM chat_history WHERE receipt=?', (data['receipt'],)).fetchone()
    if old:
        # A source TTL purge removes text on the SSD, not previously archived observations.
        new_turn = data['turn_id'] is not None and old['turn_id'] is not None and data['turn_id'] != old['turn_id']
        if not new_turn and data['outcome']=='unknown' and old['outcome'] not in (
                'queued','claimed','processing','running','generated'):
            data['outcome'] = old['outcome']
        for key, value in data.items():
            if value is not None:
                continue
            if new_turn and key not in ('comment_text','deleted_at','published_at','session','group_parent'):
                continue
            if key in ('reason','reason_evidence') and data['outcome'] != old['outcome']:
                continue
            data[key] = old[key]
        if not new_turn and old['program_start_method']=='first_written' and data['program_start_method']=='turn_timer_estimate':
            data.update(program_started_at=old['program_started_at'], program_start_method='first_written')
    if data['deleted'] or (old and old['deleted']):
        data.update(deleted=1, outcome='removed', reason='source_deleted', reason_evidence='source_removal',
                    comment_text=None, spoken_reply=None)
    if old and all(old[k]==v for k, v in data.items()):
        return False
    columns = ','.join(data)
    params = ','.join(':'+k for k in data)
    updates = ','.join(f'{k}=excluded.{k}' for k in data if k!='receipt')
    db.execute(f'INSERT INTO chat_history ({columns}) VALUES ({params}) '
               f'ON CONFLICT(receipt) DO UPDATE SET {updates}', data)
    return True


def refresh_development_reports(db, directory):
    """固定した集計・明細に、現在も保管している原文だけを差し込む。"""
    def conversation(match):
        row = db.execute('SELECT deleted,comment_text,spoken_reply FROM chat_history WHERE receipt=?',
                         (match[1],)).fetchone()
        if row is None:
            raise ValueError('Report references an unknown archive receipt')
        if row[0]:
            return '投稿削除を反映済み。'
        parts = []
        for label, body in zip(('コメント原文','Rayの返答原文'), row[1:]):
            parts.append(label + '\n\n' + ('\n'.join('    ' + line for line in body.split('\n'))
                                          if body else '原文の記録なし。'))
        return '\n\n'.join(parts)

    for template in sorted(directory.glob('*.md.in')):
        report = template.with_suffix('')
        pending = report.with_suffix('.md.pending')
        pending.unlink(missing_ok=True)
        rendered = re.sub(r'^\{\{conversation ([a-f0-9]{64})\}\}$', conversation,
                          template.read_text(encoding='utf-8'), flags=re.MULTILINE)
        if report.exists() and report.read_text(encoding='utf-8') == rendered:
            continue
        try:
            fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as tmp:
                tmp.write(rendered)
                tmp.flush()
                os.fsync(tmp.fileno())
            pending.replace(report)
        finally:
            pending.unlink(missing_ok=True)


def transfer(source_path, history_path):
    if (route(source_path) is None and history_path.exists() and source_path.samefile(history_path)) or route(history_path):
        raise ValueError('Source and destination must be different databases')
    with reader(source_path, named=True) as source:
        with closing(sqlite3.connect(history_path, timeout=30)) as history, history:
            history.row_factory = sqlite3.Row
            history.execute('PRAGMA secure_delete=ON')
            # Serialize archives before taking source observations. Errors roll back the whole transfer.
            history.execute('BEGIN IMMEDIATE')
            initialize(history)
            scanned = changed = 0
            for row in read_pages(source):
                changed += merge(history, history_row(source, row))
                scanned += 1
            total = history.execute('SELECT count(*) FROM chat_history').fetchone()[0]
            history.commit()
            directory = history_path.parent / 'internal-reports'
            if directory.is_dir():
                # Use the latest committed snapshot and serialize rendering with other transfers.
                history.execute('BEGIN IMMEDIATE')
                refresh_development_reports(history, directory)
            return {'scanned':scanned, 'changed':changed, 'total':total}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('history', type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    print(json.dumps(transfer(args.source, args.history)))
