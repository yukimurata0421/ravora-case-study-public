"""開発比較で保留が確定した原稿に限って、当の巡のDBから不足章を計画する。通信・更新なし。"""
import json

from complete_luna_feature import prepare
from ravora import ray_speech, ray_perspectives
from ravora.japanese_news_evidence import planned_feature


def plan_from_history(db, slot, draft, article, *, allocation, sequence, audit, match_request, match_response,
                      attempted, reserved=()):
    """呼出側で保留と全応答の受領を確認した後、同じ試験の読取用スナップショットを渡す。

    attempted は今回の既試行、reserved は同じ題で既に追加執筆に割り当てた（一節、問い）の組。
    この計画だけでは新しい送信を許可しない。採用済みの稿や次の巡を読み直さない。
    """
    if not article.speech_plan or planned_feature(article, slot=slot).retrieval != article.retrieval:
        return None
    if not ray_speech.Choice.decode(article.speech_plan).learn_failures:
        return None
    topic = ray_speech.article_key(article)
    row = db.execute("""
        SELECT p.rowid, s.recent FROM ray_news_plans p
        JOIN ray_speech_profile s ON s.locale='ja'
        WHERE p.slot=? AND p.topic=? AND p.draft=? AND p.choice=? AND p.prepared IS NULL
        """, (slot, topic, draft, article.speech_plan)).fetchone()
    if not row:
        return None
    current, limit = row
    related = [json.loads(r[0]) for r in db.execute("""
        SELECT features FROM ray_news_plans WHERE slot=? AND topic=? AND rowid<? AND prepared IS NOT NULL
        ORDER BY prepared DESC LIMIT ?
        """, (slot,topic,current,limit))][::-1]
    failed = [(fragment,axis) for fragment,axis in db.execute("""
        SELECT f.fragment,f.lens FROM ray_news_failures f
        JOIN (SELECT slot, draft FROM ray_news_plans WHERE slot=? AND topic=? AND rowid<?
              ORDER BY rowid DESC LIMIT ?) AS recent USING(slot,draft)
        """, (slot,topic,current,limit))]
    used = set(attempted) | set(reserved)
    used.update((fragment,axis) for fragment,axis in db.execute(
        'SELECT fragment,lens FROM ray_news_failures WHERE slot=? AND draft=?',(slot,draft)))
    items = ray_perspectives.candidates(article, learn_failures=True)
    supported = ray_perspectives.assess(items,match_request,match_response)
    plan = prepare(article, allocation, sequence, audit, supported, attempted=used,
                   related=related, failed=failed, seed=int(ray_speech.digest(draft)[:8],16))
    if plan and plan.role=='background':
        # 経緯の追加で、審査に落ちた見解を温存しない。
        if db.execute("""SELECT 1 FROM ray_news_failures WHERE slot=? AND draft=? AND fragment=? AND lens=?""",
                      (slot,draft,plan.focus.fragment,plan.focus.axis)).fetchone():
            return None
    return plan
