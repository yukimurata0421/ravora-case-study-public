"""番組終了の提案だけを行う。確定処理、チャットとの排他、終了時刻は TopicEnding が所有する。"""
import time
from uuid import uuid4

from ravora.llm import public
from ravora.luna_news import NewsModel
from ravora.adapters.errors import ProviderError


def aired(db, session, turn, slot):
    if not public.current_slot(db, session, slot):
        return None
    row = db.execute("""SELECT t.reply FROM conversation_turns t JOIN studio_inputs i USING(turn_id)
         WHERE t.turn_id=? AND t.usage_session=? AND i.session=t.usage_session
           AND i.source='ray-initiative' AND i.test=0 AND i.status='played'
           AND t.status='completed' AND t.played=1 AND i.last_written BETWEEN ? AND ?""",
                     (turn,session,slot.start,time.time())).fetchone()
    if row and public.acknowledged(db,turn,row[0],time.time()):
        return row[0]


def editor(slot, pipeline, settings, prompt):
    inbox, model = pipeline.inbox, pipeline.luna_news
    store, session = inbox.store, inbox.session
    if (not isinstance(model,NewsModel) or model.store is not store or model.session != session
            or model.slot != slot.start or model.language != slot.language):
        raise ValueError('LUNA_PROGRAM_BINDING')

    def decide(turn, context):
        revision = inbox.display_revision
        with store.connect() as db:
            line = aired(db,session,turn,slot)
        if not line or context.get('language') != slot.language:
            return 'continue'

        def owned(db):
            return revision == inbox.display_revision and aired(db,session,turn,slot) == line

        # 自由記述・視聴者の文脈・編集履歴はコピーしない。既に読んだ本人の台詞だけを照合する。
        data = dict(language=slot.language,has_follow_up=bool(context.get('follow_up_question')),
                    minutes_left=max(0,int((slot.end-time.time())/60)))
        for name in ('unread_articles','briefs_played','research_available','news_exhausted'):
            if type(context.get(name)) in (bool,int):
                data[name] = context[name]
        if (context.get('ray_words') == line[:400]
                and public.permitted(line,language=slot.language,limit=400)):
            data['ray_words'] = line
        form = dict(type='object',properties={'choice':dict(type='string',enum=['continue','end_slot'])},
                    required=['choice'])
        # 再生済みターンを書き換えず、提案の費用だけを同じ配信の別ターンへ計上する。
        key = uuid4().hex
        store.start(key,'series-preparation:'+slot.language,'Review aired segment',usage_session=session)
        try:
            result = model.inquire(store,settings,key,'topic_end_decision',prompt,data,form,128,
                                   news_prep_slot=None,source=owned)
        except (ProviderError,ValueError):
            store.finish(key,'','held',{})
            return 'continue'
        store.finish(key,'','prepared',dict(proposal=result['choice']))
        return result['choice']

    return decide
