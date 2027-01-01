"""開発版の本人用。発話中に同一会話の直近の本人発言だけをCPUで検索する。"""
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
import re
import time

from ravora import developer_reference as dr, voice_trace
from ravora.developer_subject import recent_questions

_active = ContextVar('owner_voice_preview', default=None)


def fingerprint(value):
    return sha256(' '.join(value.split()).encode()).digest()


def candidates(excerpts):
    # 話者の混同と、最後まで聞いていない返答の持ち越しを防ぐ。
    return [(i, text) for i, text in recent_questions(excerpts)
            if not excerpts[i-1].get('interrupted') and dr.safe(text)]


def eligible(text):
    return (8 <= len(text) <= 1000 and dr.safe(text)
            and not re.search(r'取り消|撤回|忘れて|訂正|じゃなく|ではなく|話題?[をがは]?変|別の話|'
                              r'ところで|話題を替え|聞き間違|聞き違|誤認識|誤変換|まだ続|待って',text))


class Preview:
    """入力専用。1件を実行中に届いた短窓は最新だけを残す。本文はキャッシュしない。"""

    def __init__(self, encoder, load, current, metrics):
        self.encoder, self.load, self.current = encoder, load, current
        self.metrics = metrics
        self.docs = None
        self.running = self.next = self.result = None
        self.through = (0, False)
        self.closed = False
        self.frozen = {}

    def observe(self, text, through, sent, *, full=False):
        if self.closed or not 0 < through <= sent or (through, full) <= self.through:
            return
        self.through = through, full
        self.next = None
        self.result = None
        if not text.strip():
            return
        if len(text)>1000 or dr.held(text) or dr.source_block_reason(text):
            self.close()
            return
        if len(text)<8:
            return
        self.next = self.through, text
        if self.running is None or self.running.done():
            self.running = asyncio.create_task(self._serve())

    def _rank(self, text):
        if not eligible(text) or self.closed or not self.current():
            return
        start = time.monotonic()
        if self.docs is None:
            pairs = self.load(text)
            docs = [(fingerprint(q), self.encoder(q)) for _,q in candidates(pairs)
                    if not self.closed and self.current()]
            if self.closed:
                return
            self.docs = docs
        docs = self.docs
        if not docs or self.closed or not self.current():
            return
        vector = self.encoder(text, query=True)
        scores = sorted(((float(vector @ v),key) for key,v in docs),reverse=True)
        voice_trace.mark('db_search',len(scores),round(1000*(time.monotonic()-start),3),12)
        # 弱い類似や同点では過去の発言に誘導しない。順位は事実確認には使わない。
        if scores[0][0] >= .65 and (len(scores)==1 or scores[0][0]-scores[1][0] >= .06):
            return fingerprint(text), tuple(k for k,_ in docs), scores[0][1]

    async def _serve(self):
        while self.next and not self.closed and self.current():
            stamp,text = self.next
            self.next = None
            try:
                result = await asyncio.to_thread(self._rank,text)
            except Exception:
                self.metrics['owner_vector_error'] = True
                self.close()
                return
            if not self.closed and self.current() and self.through == stamp:
                self.result = result
                self.metrics['owner_vector_ready'] = bool(result)

    def match(self, text, excerpts):
        """本来の照会で選ばれた資料だけを対象にする。同じ要求を再構築しても判断を変えない。"""
        if self.closed or not self.current() or not eligible(text):
            return None
        recent = candidates(excerpts)
        key = fingerprint(text), tuple(fingerprint(q) for _,q in recent)
        if key not in self.frozen:
            ready = self.result
            self.frozen[key] = ready[2] if ready and ready[:2] == key else None
            if self.frozen[key]:
                self.metrics['owner_vector_used'] = True
                voice_trace.mark('db_cache',1,0,12)
        return next((i for i,q in recent if fingerprint(q)==self.frozen[key]),None)

    def close(self):
        self.closed = True
        self.docs = self.next = self.result = None
        self.frozen.clear()


@contextmanager
def bind():
    token = _active.set(None)
    try:
        yield
    finally:
        if (index := _active.get()) is not None:
            index.close()
        _active.reset(token)


def start(store, key, session, developer, current, metrics):
    owner = store.console_owner
    def load(text):
        if not current() or store.console_owner != owner or not store._active_audio(key,session):
            return []
        with store.connect() as db:
            pairs = dr.recent_exchanges(db, owner, developer, session, time.time(), text, three_only=True)
        return [item for _,item in pairs]
    index = Preview(store.owner_vector_encoder,load,current,metrics)
    _active.set(index)
    return index


def active():
    return _active.get()
