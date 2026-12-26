"""レイの発話履歴を確定する。配信と開発者の再生確認は別の入口から受ける。"""
import json
import logging
import re
import sqlite3

from ravora.ray_speech import available, describe, digest


def _features(channel, reply, *, topic='', evidence=''):
    if not reply or not re.search('[ぁ-んァ-ヺ]', reply):
        return
    news = channel == 'news'
    return channel, digest(topic) if news and topic else '', describe(reply, public_news=news, anchors=[evidence])


def _save(db, turn, stamp, entry):
    if not entry:
        return
    channel, topic, features = entry
    db.execute("""INSERT INTO ray_speech_history(turn_id,channel,topic,features,acknowledged)
                  VALUES (?,?,?,?,?) ON CONFLICT(turn_id) DO NOTHING""",
               (turn,channel,topic,json.dumps(features,ensure_ascii=False),stamp))


# 履歴を保存する版と、共有台帳から読む版の両方に同じ再生確認条件を適用する。
_BROADCAST = """SELECT i.source,i.reply_kind,t.reply,t.metrics,i.last_written,u.clip_samples
        FROM studio_inputs i JOIN conversation_turns t USING(turn_id)
        JOIN studio_sessions s ON s.session=i.session
        LEFT JOIN studio_program_units u ON u.session=i.session AND u.turn_id=i.turn_id
        WHERE i.test=0 AND i.status='played'
          AND i.first_written IS NOT NULL AND i.last_written>=i.first_written AND i.end_sample>i.first_sample
          AND t.played=1 AND t.status='completed' AND s.mode='cloud' AND s.platform='twitch'"""


def _played(row):
    source,kind,text,raw,stamp,samples = row
    if source == 'twitch' and kind == 'individual':
        return _features('viewer',text)
    if source != 'ray-initiative' or not samples or samples <= 0:
        return
    metrics = json.loads(raw)
    article = (metrics.get('conversation_series') or {}).get('article') or {}
    if (article.get('check') or '').startswith('ja-news/view/'):
        return _features('news',text,topic=article.get('topic_key') or '',
                evidence=article.get('evidence_sha256') or '')
    elif (metrics.get('desk') or {}).get('kind') == 'tier':
        return _features('tier',text)


def broadcast(db, turn, session):
    row = db.execute(_BROADCAST+' AND i.turn_id=? AND i.session=?',(turn,session)).fetchone()
    if row:
        _save(db,turn,row[4],_played(row))


def recent_broadcast(db, limit=32):
    """分離構成用。直近の送出記録から特徴だけを復元し、本文やIDを別DBに複製しない。"""
    # 未選択の連投があっても直近の確定分を見られるよう、入力の最大走査量を固定する。
    sql = _BROADCAST + """
        AND i.rowid IN (SELECT rowid FROM studio_inputs ORDER BY rowid DESC LIMIT 256)
        ORDER BY i.last_written DESC, i.rowid DESC"""
    rows = []
    for row in db.execute(sql):
        try:
            entry = _played(row)
        except (ValueError, TypeError, AttributeError):
            continue
        if entry:
            rows.append(entry)
            if len(rows) >= limit:
                break
    return rows


def developer(db, turn):
    row = db.execute("""SELECT t.closed_at FROM conversation_turns t
        JOIN source_events e ON e.id=t.source_event_id
        JOIN developer_memory_sources d ON d.event_id=e.id AND d.owner_key=e.viewer_key
        WHERE t.turn_id=? AND t.played=1 AND t.status='completed' AND e.platform IN ('developer','developer-local')
          AND t.viewer IN ('cloud:'||e.viewer_key,'offline:'||e.viewer_key)
          AND e.is_deleted=0 AND e.raw_purged_at IS NULL AND e.expires_at>t.closed_at""",
        (turn,)).fetchone()
    if row:
        heard = db.execute("""SELECT text FROM utterances WHERE turn_id=?
                AND status='playback_acknowledged' AND playback_ack_at IS NOT NULL ORDER BY chunk_index""",
                           (turn,))
        _save(db,turn,row[0],_features('developer',' '.join(part for part, in heard)))


def record(db, callback, *args):
    """表現の保存に失敗しても本来の再生通知や計測を取り消さない。"""
    if not available(db):
        return
    db.execute('SAVEPOINT ray_spoken')
    try:
        callback(db,*args)
    except (sqlite3.Error, ValueError, TypeError, AttributeError):
        db.execute('ROLLBACK TO ray_spoken')
        logging.getLogger(__name__).warning('RAY_SPEECH_HISTORY_UNAVAILABLE')
    finally:
        db.execute('RELEASE ray_spoken')
