"""本人用の構成資料。検証済みの版を明示したストアでだけ使う。"""
from hashlib import sha256
import re
import time


_PROJECT = re.compile(r'(?<![ァ-ヶ])レイ(?:自身)?(?:の|は|って|だと|を|が)|(?<![a-z])ray(?![a-z])|ravora|本人用|高速会話')
_TOPICS = {
    'avatar': r'アバター|立ち絵|口パク|まばたき|瞬き|表情|髪の動き',
    'frontend': r'フロントエンド|ブラウザ|操作画面|モニター',
    'backend': r'バックエンド|音声認識|音声合成|音声経路|stt|tts|jev|推論モデル',
    'storage': r'データベース|db構成|のdb|postgres|ポスグレ|redis|レディス',
}


def topics(query):
    if not _PROJECT.search(query):
        return ()
    selected = tuple(k for k, pattern in _TOPICS.items() if re.search(pattern, query))
    if not selected and re.search(r'構成|実装|アーキテクチャ|どう作られ|どうやって動', query):
        return ('overview',)
    return selected


class ReviewedDesign:
    """セッションの対象版と承認済み本文の組を固定。DBの自由記述をそのまま渡さない。"""

    def __init__(self, revision, reviewed):
        self.revision = revision
        self.digests = {k: sha256(v.encode()).digest() for k, v in reviewed.items()}

    def read(self, store, wanted):
        from ravora.developer_reference import entry, safe
        now = time.time()
        with store.connect() as db:
            db.execute('SET TRANSACTION READ ONLY')
            db.execute("SET LOCAL statement_timeout='150ms'")
            rows = db.execute(
                'SELECT topic,body,checked_at FROM ray_console_design WHERE revision=? '
                'AND checked_at<=? AND valid_until>? AND topic IN (' + ','.join('?' for _ in wanted) + ')',
                (self.revision, now, now, *wanted)).fetchall()
        found = {}
        for topic, body, stamp in rows:
            if (isinstance(body, str) and len(body) <= 220 and safe(body)
                    and self.digests.get(topic) == sha256(body.encode()).digest()):
                found[topic] = entry('レイの開発版の構成資料', body, stamp)
        return [found[k] for k in wanted if k in found]
