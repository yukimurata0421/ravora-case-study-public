"""日英の投稿と、既に番組で読んだ内容を分けて検証する。"""
from dataclasses import dataclass
import re
import time
import unicodedata

from ravora import twitch_privacy
from ravora.desk_decision import safe_text
from ravora.public_privacy import contains_personal_details
from ravora.spoken_language import readable


_PRIVATE = re.compile(
    r'(?i)https?[:/]|www\.|[@＠#＃]|(?:\d[\s./()\-]*){5}|'
    r'[\w-]+\.(?:com|net|org|jp|io|me|gg|tv|dev|co|ru|xyz)\b|'
    r'\b(?:discord|whatsapp|telegram|instagram|snapchat|e-?mail|full name|my (?:real )?name|'
    r'i (?:am|live|work|study) (?:at|in|from|near)|i.m (?:from|in|near|at)|years? old|password|token|'
    r'i(?: am|[’\x27]m) [a-z][a-z\x27-]{1,24}(?=[ .!,?]|$)|you can call me|my birthday|born on|'
    r'street|zip code|my (?:address|school|number|account|id|handle)|contact me|dm me)\b|'
    r'住んで|住みです|出身|本名|勤務先|通って|[都道府県市区町村]在住|[丁目番地]\d|'
    r'(?:僕|私|俺|わたし|ぼく)(?:の名前)?は[ァ-ヶー一-龯A-Za-z]{2,18}(?:です|だよ|といいます)|'
    r'(?:私|僕|俺)の(?:学校|職場|家|会社)|最寄り駅|[一-龯ぁ-んァ-ヶ]{2,16}と(?:言|い)います|'
    r'連絡先|携帯番号|学籍|生年月日|誕生日|未成年|[0-9]+[歳才]|[小中高]学[校生]|'
    r'(?:さん|くん|ちゃん)(?:の|が|に|へ|と|を|は)|(?<![a-z])(?:[a-z]{2,}[_-])+\d+')
_HISTORY = re.compile(
    r'(?i)覚えて|覚えと|私の(?:名前|好き|こと|好み|前)|前に(?:言|話)|さっき私|僕の(?:名前|好き|こと)|'
    r'\b(?:remember|my name|my favou?rite|what did i (?:say|ask)|last time we)\b')


def permitted(text, *, name='', language=None, limit=160):
    """名前・連絡情報・保存拒否を含む文は分割や伏字化をせず全体を保留する。"""
    if not isinstance(text, str) or not 1 <= len(text) <= limit or not text.strip():
        return False
    value = unicodedata.normalize('NFKC', text)
    if (any(unicodedata.category(c) in ('Cf','Cc','Cs') for c in value)
            or not safe_text(value) or twitch_privacy.private_message(value)
            or contains_personal_details(value, display_name=name) or _PRIVATE.search(value)
            or not readable(value, language or 'ja') and not (language is None and readable(value, 'en'))):
        return False
    return True


def _owner(db, slot, stamp):
    """定時起動・オペレーター再開・復旧のうち、現在の送出を所有する一つだけ。"""
    from datetime import datetime
    from ravora.twitch_schedule import JST, slots_on, slot_held, PREPARE_SECONDS
    if (slot.arm not in ('ja-19','en-11') or not slot.start-PREPARE_SECONDS <= stamp < slot.end
            or slot not in slots_on(datetime.fromtimestamp(slot.start, JST).date()) or slot_held(db,slot)):
        return False, None
    row = db.execute("""SELECT r.arm,r.claimed_at,r.result,r.finished_at,r.session,
            m.reserved_at,m.session,f.started_at,f.result,f.finished_at,f.session
        FROM twitch_schedule_runs r LEFT JOIN twitch_slot_restarts m USING(scheduled_start)
        LEFT JOIN twitch_slot_fresh_runs f USING(scheduled_start)
        WHERE r.scheduled_start=? ORDER BY f.attempt DESC LIMIT 1""",(slot.start,)).fetchone()
    if not row:
        return stamp < slot.start, None
    arm, claimed, result, ended, original, restart, manual, fresh, state, closed, recovered = row
    if arm != slot.arm or claimed > stamp:
        return False, None
    if fresh is not None:
        return (ended is not None and ended <= fresh <= stamp and state == 'starting'
                and closed is None), recovered
    if restart is not None:
        return (ended is not None and ended <= restart <= stamp
                and result in ('failed','stopped_early')), manual
    return result == 'claimed' and ended is None, original


def current_slot(db, session, slot, *, now=None):
    stamp = time.time() if now is None else now
    if not session or stamp < slot.start or _owner(db,slot,stamp) != (True,session):
        return False
    return db.execute("""SELECT 1 FROM studio_sessions WHERE session=? AND mode='cloud'
        AND platform='twitch' AND chat_source='twitch' AND started<=? AND stopped IS NULL
        AND binding_source='twitch_helix' AND stream_id!='' AND identity_conflict=0""",
        (session, stamp)).fetchone() is not None


def preparing_english_news(db, session, slot, stamp):
    """英語の見出しは送出開始前に必要。視聴者・話者などの入力には使わない。"""
    return (slot.arm == 'en-11' and session and _owner(db,slot,stamp) == (True,None)
            and not db.execute("SELECT 1 FROM studio_sessions WHERE session=?",(session,)).fetchone())


def opted_in(store, viewer, published):
    setting = twitch_privacy.preferences_for(store, (viewer,)).get(viewer)
    return not setting or (not setting[0] and published > setting[1])


@dataclass(frozen=True)
class Comment:
    # 実行時の照合にだけ使う。外部の要求には含めない。
    name: str
    published: float
    parent: str | None


def source(db, service, turn):
    from ravora.luna_live import bound_source
    if (not service.public_interactions or not service.active(turn) or not turn.twitch_viewer
            or not current_slot(db, service.session, service.slot)):
        return None
    row = bound_source(db, service.session, turn, viewer=True, strict_session=True)
    if not row:
        return None
    name, published, kind, parent, group, binding, stream, claimed = row
    if (kind != 'individual' or group or not claimed or binding != 'twitch_helix' or not stream
            or not opted_in(service.store, turn.viewer, published)
            or not permitted(turn.comment, name=name, language=turn.fallback)):
        return None
    return Comment(name, published, parent)


def aired(db, session, published):
    """同枠で送出を完了した直近のニュースだけ。他の視聴者とのやり取りは拾わない。"""
    rows = db.execute("""SELECT u.topic_key,t.reply,u.turn_id,u.phase,
            json_type(t.metrics,'$.conversation_series.article') FROM studio_program_units u
        JOIN conversation_turns t USING(turn_id)
        JOIN studio_inputs i ON i.turn_id=t.turn_id AND i.session=u.session
        WHERE u.session=? AND t.usage_session=u.session AND i.source='ray-initiative' AND i.test=0
          AND i.status='played' AND t.status='completed' AND t.played=1 AND u.clip_samples>0
          AND i.last_written BETWEEN ? AND ? AND u.opened<=?
        ORDER BY i.last_written DESC,u.turn_id DESC LIMIT 3""", (session, published-75, published, published)).fetchall()
    lines = []
    for topic, line, turn, phase, article in rows:
        if (not topic or topic != rows[0][0] or phase != 'discussion' or article != 'object'
                or not permitted(line, limit=240)):
            break
        # completed は話題全体の終了。ここではこの一文を最後まで読んだことを検査する。
        if not acknowledged(db, turn, line, published):
            break
        lines.append(line)
    return tuple(reversed(lines))


def acknowledged(db, turn, text, stamp):
    clips = db.execute("""SELECT text,status,duration_seconds,playback_ack_at FROM utterances
        WHERE turn_id=? ORDER BY chunk_index""", (turn,)).fetchall()
    return clips_acknowledged(clips,text,stamp)


def clips_acknowledged(clips, text, stamp):
    """候補の一括取得と送信直前の再確認で、本文・長さ・送出時刻の条件を共有する。"""
    return (bool(text and clips) and all(status == 'playback_acknowledged' and duration
            and duration > 0 and ack and ack <= stamp for _, status, duration, ack in clips)
            and ''.join(text.split()) == ''.join(''.join(c[0].split()) for c in clips))


def needs_history(text):
    return bool(_HISTORY.search(unicodedata.normalize('NFKC', text)))
