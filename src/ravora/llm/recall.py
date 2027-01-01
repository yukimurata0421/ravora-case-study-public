"""個別の記憶や複数人への応答をモデルへ渡さず、端末で完結させる。"""
import re
import time
import unicodedata

from ravora import chat_selection, twitch_recall, viewer_recall
from ravora.llm import public
from ravora.memory_extraction import BroadcastPreferenceExtractor, TOPICS, _JA_TOPICS
from ravora.adapters.errors import ProviderError


_CATEGORY = {'飲み物': 'drink', '音楽': 'music', '趣味': 'hobby', 'drink': 'drink',
             'beverage': 'drink', 'music': 'music', 'hobby': 'hobby'}
_ASK = re.compile(
    r'(?:(?:私|わたし|僕|ぼく|俺)の好きな(飲み物|音楽|趣味)(?:は何(?:だった)?|を?覚えて(?:る|いますか)|って何)|'
    r"(?:what(?:'s| is)|do you remember) my favou?rite (drink|beverage|music|hobby))[?？。! ]*", re.I)
_JAPANESE = {topic: name for name, topic in reversed(tuple(_JA_TOPICS.items()))}


def requested(turn):
    if not (turn.voices and not turn.desk and not turn.initiative and not turn.claimed_role
            and getattr(getattr(turn.controller, 'luna_live', None), 'public_interactions', False) is True):
        return False
    return (turn.audience or (turn.twitch_viewer and (public.needs_history(turn.comment)
            or twitch_recall.asks_for_memory(turn.comment) or chat_selection.music_question(turn.comment))))


def _preference(db, service, turn, category):
    """発話済み・本人・有効期限の3条件と、固定語彙の抽出元を再確認する。"""
    now = time.time()
    rows = db.execute("""SELECT m.topic_key,e.text,e.received_at FROM memory_items m
        JOIN conversation_turns t ON t.turn_id=m.extraction_turn_id
        JOIN memory_sources a ON a.memory_id=m.memory_id AND a.event_id=t.source_event_id
        JOIN source_events e ON e.id=a.event_id AND e.viewer_key=m.viewer_key
        JOIN conversation_turns current ON current.turn_id=?
        JOIN source_events c ON c.id=current.source_event_id AND c.viewer_key=m.viewer_key
        WHERE m.scope='cloud' AND m.viewer_key=? AND m.review_state='approved'
        AND m.sensitivity='non_sensitive' AND m.deleted_at IS NULL AND m.expires_at>?
        AND m.approval_method=? AND m.polarity='like' AND t.status='completed' AND t.played=1
        AND t.viewer=current.viewer AND t.comment=e.text AND e.platform='twitch'
        AND e.is_deleted=0 AND e.expires_at>? AND e.raw_purged_at IS NULL
        AND (e.received_at,e.rowid)<(c.received_at,c.rowid)
        AND EXISTS (SELECT 1 FROM json_each(m.tags) WHERE value=?) LIMIT 2""",
        (turn.turn_id,turn.viewer,now,BroadcastPreferenceExtractor.policy,now,category)).fetchall()
    if len(rows) != 1:
        return None
    topic, sentence, stamp = rows[0]
    if topic not in TOPICS or TOPICS[topic][0] != category or not public.opted_in(service.store,turn.viewer,stamp):
        return None
    evidence = BroadcastPreferenceExtractor().extract(sentence)
    if any(x.topic == topic and x.polarity == 'like' for x in evidence.preferences):
        return topic
    return None


def answer(turn):
    """入力は台帳で照合し、許可済みの語だけを定型文に埋める。保存した要約は読まない。"""
    service = turn.controller.luna_live
    en = turn.fallback == 'en'
    with service.store.connect() as db:
        db.execute('BEGIN')
        if turn.audience:
            if not public.current_slot(db, service.session, service.slot) or not turn.current():
                raise ProviderError('LUNA_SOURCE_UNAVAILABLE')
            row = db.execute("""SELECT b.text FROM comment_inbox b JOIN studio_inputs i USING(receipt,turn_id,session)
                WHERE b.session=? AND b.turn_id=? AND b.source='twitch' AND b.status='processing'
                AND i.reply_kind='group' AND i.test=0 AND b.receipt=? AND b.expires>?""",
                (service.session,turn.turn_id,turn.viewer.removeprefix('audience:'),time.time())).fetchone()
            if (not row or not chat_selection.music_question(row[0])
                    or chat_selection.reply_text(row[0],'group') != turn.comment):
                raise ProviderError('LUNA_SOURCE_UNAVAILABLE')
        elif not public.source(db, service, turn):
            raise ProviderError('LUNA_SOURCE_UNAVAILABLE')
        if turn.audience or chat_selection.music_question(turn.comment):
            return ("I can't verify the title of this track." if en else '今の曲名は、こちらでは確認できないの。')
        query = unicodedata.normalize('NFKC',turn.comment).strip().lower()
        match = _ASK.fullmatch(query)
        if match and turn.controller.s.memory_enabled and turn.viewer_recall != 'off':
            topic = _preference(db, service, turn, _CATEGORY[match[1] or match[2]])
            if topic:
                return (f'You told me you like {topic}.' if en else f'{_JAPANESE[topic]}が好きって話してくれたわね。')
        if BroadcastPreferenceExtractor().extract(turn.comment).preferences:
            return ('Thanks for telling me.' if en else '教えてくれてありがとう。')
        return viewer_recall.clarification_question(turn.comment, turn.fallback)
