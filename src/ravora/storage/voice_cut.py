"""途中で停止した本人用音声の保存。呼び出し元の再生確定トランザクションに参加する。"""

from hashlib import sha256
import json
import os
from tempfile import NamedTemporaryFile

from ravora.developer_identity import PRIVATE_TURN, viewer_key


def record(heard, db, turn, key, owner, path, now):
    """再生済みフラグと同じトランザクション。未再生の後半を履歴や音声片に残さない。"""
    from ravora.edge_grpc import pcm_wave

    if not owner or not heard.frames or len(heard.pcm) != 2 * heard.frames:
        return False
    row = db.execute(
        """SELECT t.status FROM conversation_turns t
        JOIN developer_inputs i ON i.source_event_id=t.source_event_id
        JOIN source_events e ON e.id=t.source_event_id
        WHERE t.id=? AND t.turn_id=? AND t.played=0 AND t.status IN ('running','completed')
          AND i.id=? AND i.kind='audio' AND i.mode='cloud' AND i.input_state='accepted'
          AND i.session=e.stream_id AND e.external_event_id=i.client_id
          AND e.viewer_id=? AND e.viewer_key=? AND e.expires_at>? AND e.raw_purged_at IS NULL
          AND json_extract(t.metrics,'$.private_input_held') IS NULL
          AND json_extract(t.metrics,'$.private_viewer_masked') IS NULL"""
        + PRIVATE_TURN,
        (turn, turn, key, owner, viewer_key('developer', owner), now),
    ).fetchone()
    if not row:
        return False
    voice = pcm_wave(heard.pcm, heard.rate)
    # 保存先はこのターンの専用WAV。先に生成済みなら同じパスに再生分だけを書き直す。
    clip = (heard.text, str(path), sha256(voice).hexdigest(), heard.frames / heard.rate)
    # 記録済みのWAVをブラウザへ通知する間は、ターンがまだ running のこともある。
    updated = db.execute(
        """UPDATE utterances SET text=?,audio_path=?,audio_sha256=?,
            duration_seconds=?,status='claimed' WHERE turn_id=? AND chunk_index=0
            AND status='generated' AND playback_ack_at IS NULL RETURNING chunk_index""",
        (*clip, turn),
    ).fetchone()
    if not updated:
        if (
            row[0] != 'running'
            or db.execute('SELECT 1 FROM utterances WHERE turn_id=?', (turn,)).fetchone()
        ):
            return False
        db.execute(
            """INSERT INTO utterances(utterance_id,turn_id,chunk_index,text,audio_path,audio_sha256,
                   duration_seconds,status,created_at) VALUES(?,?,0,?,?,?,?,'claimed',?)""",
            (turn + ':0', turn, *clip, now),
        )
    # 同時に取り消し・削除されたら、この音声片の変更もロールバックする。
    if not db.execute(
        """UPDATE conversation_turns SET reply=?, metrics=?, status='completed',
            state='GENERATED' WHERE id=? AND played=0 AND status=? RETURNING id""",
        (heard.text, json.dumps(heard.metrics), turn, row[0]),
    ).fetchone():
        raise ValueError('PLAYOUT_SOURCE_CHANGED')
    # 書き込み失敗時に再生元が書きかけの状態で残らないよう、同一ディレクトリで置換。
    temp = NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with temp:
            temp.write(voice)
        os.replace(temp.name, path)
    except BaseException:
        if os.path.exists(temp.name):
            os.unlink(temp.name)
        raise
    return True
