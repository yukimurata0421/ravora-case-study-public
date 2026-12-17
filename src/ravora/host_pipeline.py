"""日本語の開発者音声。入力ごとに作り、未確定の情報は次の会話に渡さない。"""
import asyncio
from dataclasses import dataclass, field
import re
import time

from ravora.host_delivery import compact, request_spelling, select
from ravora.host_reply import HostReply
from ravora.ray_character import PublicDecoder


# 暫定的な生成開始の目安。終話や公開の許可には使わない。
_REQUEST = re.compile(r'(?:くれる|ください|教えて|お願い|聞かせて|どう思う|いいよ|いいからね)[。？！!?]?$')
# 低い安定度でも仮案だけは作れる完結した呼びかけ。終話判定や採用には使わない。
_DIRECT = re.compile(r'(?:てくれる|でくれる|もらえる|てほしい|て欲しい|ください|[てで]よ|'
                     r'どう思う|どうですか|いいからね|[てで]るの[？?])[。？！!?]?$')
_CLOSED = re.compile(r'(?:した|だった|ました|です|ません|[いだる]よ|しない[？?]|'
                     r'[とど]いて|教えて|聞かせて|お願いします)[。？！!?]?$')

# STTが疑問符を句点にした場合でも、疑問詞と結びを一緒に判定する。
_QUESTION = re.compile(
    r'(?:どこまで|(?:どっち|どちら|何|なに|どう|どの|どんな|どこ|どれ)[^。？！!?]{0,24}'
    r'(?:良かった|よかった|面白かった|楽しかった|[たな]らいい|ばいい|いいと思う|選ぶ|後でいいよ|でしょうか|ですか)|'
    r'のは(?:どっち|どれ|どちら)|どこで(?:使う|試す|やる|会う)|'
    r'[てで]くれない[？?]|[一二三123]つ[^。？！!?]{0,8}[てで]くれない|[てで]くれますか|[てで]ほしい|[てで]欲しい|'
    r'(?:し|作れ|でき)たりしない[？?]|[とど]いて|しなくていいからね|'
    r'(?:どっち|どちら|どれ)(?:がいい|にする|が好き)|選んで|聞かせて|'
    r'(?:どんな|そうな)感じ(?:が)?した|[てで]みて|[てで]もらえますか)[。？！!?]?$')


def asks_for_reply(text):
    return bool(_QUESTION.search(re.sub(r'\s+', '', text[-64:])))


@dataclass
class StreamingTranscript:
    """同じストリームの確定区間だけを追記。途中結果は毎回、末尾ごと差し替える。"""
    segments: list[str] = field(default_factory=list)

    @property
    def final(self):
        return ' '.join(self.segments)

    def update(self, results):
        before = len(self.segments)
        tail = []
        stability = []
        for result in results:
            if not result.alternatives:
                continue
            value = result.alternatives[0].transcript.strip()
            if not value:
                continue
            if result.is_final:
                self.segments.append(value)
            else:
                tail.append(value)
                stability.append(float(getattr(result, 'stability', 0) or 0))
        if not tail and len(self.segments) == before:
            return None
        fixed = self.final
        text = ' '.join([fixed, *tail]).strip()
        # 安定度は未確定部分の最小値。未指定の 0 を高信頼扱いしない。
        return dict(kind='stt_partial', text=text, final_chars=len(fixed),
                    stability=min(stability) if stability and min(stability) > 0 else None,
                    segment_final=not tail)


class VoiceLead:
    """入力限定の先読み。記憶本文を保存せず、確定時には通常の権限・関連性検査を通す。"""
    def __init__(self, lookup):
        self.lookup = lookup
        self.background = None
        self.prefix = ''
        self.metrics = {}
        self.closed = False
        self.draft = None
        self.binding = None
        self.latest = None
        self.position = 0

    def observe(self, message, position):
        if self.closed:
            return
        self.latest = message
        self.position = position
        if self.background or position < 5000:
            return
        text = message['text']
        if not (message.get('segment_final') or (message.get('stability') or 0) >= .8):
            text = text[:message.get('final_chars', 0)]
        if len(compact(text)) < 8:
            return
        self.prefix = text
        self.metrics['lookup_position_ms'] = position
        self.background = asyncio.create_task(self._lookup(text))

    async def _lookup(self, text):
        start = time.monotonic()
        try:
            ids = await asyncio.to_thread(self.lookup, text)
            return frozenset(ids)
        except Exception:
            self.metrics['lookup_failed'] = True
            return frozenset()
        finally:
            self.metrics['lookup_ms'] = round((time.monotonic()-start)*1000, 2)

    def candidates(self, text):
        if (self.closed or not self.background or not self.background.done()
                or self.background.cancelled() or not text.startswith(self.prefix)):
            return None
        return self.background.result()

    def offer(self, position, quiet_ms, stopped, delivery, prepare, *, update=False):
        """終話付近に最大一案。短い無音だけで発話を閉じたり再生したりしない。"""
        msg = self.latest
        if self.closed or self.draft or not msg or position < 5000:
            return
        text = ' '.join(msg['text'].split())
        if len(compact(text)) < 12 or position-self.position > 1800:
            return
        complete = msg.get('segment_final')
        request = _REQUEST.search(text)
        age = position - self.position
        direct = _DIRECT.search(text) or asks_for_reply(text)
        if not stopped:
            if quiet_ms < 360 or self.position < position-quiet_ms:
                return
            # 更新中の語尾、または発話再開前の古い依頼で一案を消費しない。
            stable = complete or (msg.get('stability') or 0) >= .8
            if not ((request and stable) or ((direct or request) and quiet_ms >= 400 and
                                            (70 <= age <= 400 or (update and age == 0 and quiet_ms >= 500)))
                    or (stable and age >= 100 and direct)):
                return
        elif not (complete or (age <= 380 and (direct or _CLOSED.search(text)))
                  or (update and quiet_ms >= 270 and (msg.get('stability') or 0) >= .8)):
            return
        estimate = select(text, delivery)
        self.binding = (text, estimate)
        self.metrics.update(draft_position_ms=position, draft_final_segment=bool(complete),
                            draft_before_stop=not stopped, draft_quiet_ms=round(quiet_ms))
        self.draft = asyncio.create_task(prepare(text, estimate))

    def take(self, text, estimate):
        """照合では句読点、数字、否定、語尾を省略しない。推定結果の変更も失効扱い。"""
        if self.closed or not self.draft or not self.binding:
            return None
        original = self.binding
        self.binding = None
        same_words = request_spelling(original[0]) == request_spelling(text)
        reason = ('transcript_changed' if not same_words else
                  'delivery_changed' if original[1] != estimate else 'matched')
        if reason == 'matched' and original[0] != text:
            self.metrics['draft_spelling_variant'] = True
        self.metrics['draft_result'] = reason
        return self.draft if reason == 'matched' else None

    async def close(self):
        self.closed = True
        tasks = [task for task in (self.background, self.draft) if task]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.prefix = ''
        self.latest = self.binding = self.background = self.draft = None


class PrivateSpeech:
    """プレビューは合成専用。受信完了後に同一本文・演技・出力形式を再検査する。"""
    def __init__(self, estimate, limit, *, kanon=False, source=''):
        self.reply = HostReply(estimate, limit, kanon=kanon, focus=True, source=source)
        self.decoder = PublicDecoder(structured=True, expand_wire=self.reply.expand, limit=limit)
        self.final = None

    def feed(self, delta):
        self.decoder.feed(delta)
        if self.reply.kanon:
            return self.reply.kanon_text(self.decoder.raw)
        preview = self.reply.preview_output(self.decoder.raw)
        return preview.speech if preview else None

    def finish(self):
        self.final, = self.decoder.feed('', final=True)
        return self.final
