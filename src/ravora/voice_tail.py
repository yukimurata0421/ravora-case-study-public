"""開発者の日本語入力で、最後の未確定部分だけを一度照合する。"""
import asyncio
import hashlib
import math
import re
import time
from types import SimpleNamespace

from ravora.voice.intent import asks_for_reply, turn_cue

MAX_TAIL_SECONDS = 2


def ending(text):
    # 数字、否定、語尾、疑問符を落とした曖昧な一致では採用しない。
    return re.sub(r'\s+', '', text).rstrip('。')


class TailCheck:
    """録音はこの入力だけに保持。応答本文と記憶には正規の認識全文だけを使う。"""
    def __init__(self, session, key, input_id, lead):
        self.session, self.key, self.input_id = session, key, input_id
        self.lead = lead
        self.metrics = lead.metrics
        self.data = bytearray()
        self.fixed_ms = 0
        self.task = None
        self.through = None
        self.transcript = ''
        self.invalid = False

    def add(self, value):
        if not self.task:
            self.data.extend(value)
            del self.data[:-MAX_TAIL_SECONDS*32000]

    def observe(self, offset):
        if offset is not None:
            self.fixed_ms = max(self.fixed_ms, offset)

    def consider(self, sent, endpoint, latest, ready):
        if (self.task or not latest or latest.get('segment_final')
                or not endpoint.pause or not endpoint.pause.active):
            return
        # 長い説明中の依頼語では送らない。現在の間に開始した有効な一案と照合する。
        binding = self.lead.binding
        if (not binding or self.lead.draft_pause != endpoint.pause.count
                or binding[0] != ' '.join(latest['text'].split())):
            return
        last = endpoint.last_loud_ms
        if (not last or last < 1200 or not 200 <= sent-last <= 900
                or endpoint.heard_until < last-200 or self.fixed_ms >= last):
            return
        text = latest['text'].strip()
        if turn_cue(text) == 'wait' or not (turn_cue(text) == 'request' or asks_for_reply(text)
                or re.search(r'(?:てくれる|でくれる|ください|教えて|聞かせて|どう思う|[てで]よ|[？?])[。！!]?$', text)):
            return
        # 直前の確定区間を取り除く。長い未確定区間はリングバッファに残る末尾だけを照合する。
        size = min(len(self.data), int((sent-self.fixed_ms)*16)*2)
        if size < 16000:
            return
        self.through = last
        self.task = asyncio.create_task(self._recognize(bytes(self.data[-size:]), ready, binding))
        self.data.clear()

    def matches(self, text, last):
        if self.through is not None and last is not None and last > self.through:
            self.invalid = True
            self.metrics['tail_result'] = 'resumed'
        if not self.transcript or self.invalid:
            return False
        suffix = ending(self.transcript)
        # 先頭が単語の途中で切れた場合でも、最後の連続した文字列を比較する。
        whole = ending(text)
        length = 0
        for a, b in zip(reversed(suffix), reversed(whole)):
            if a != b:
                break
            length += 1
        ok = length >= 8 and length >= min(len(suffix), 16)
        self.metrics['tail_result'] = 'matched' if ok else 'different'
        return ok

    async def _recognize(self, audio, ready, binding):
        from ravora.voice.errors import error_code
        s = self.session
        seconds = math.ceil(len(audio)/32000)
        start = time.monotonic()
        billing = {'part_of': self.key, 'tail_bytes': len(audio)}
        record = None
        state, code = 'completed', None
        try:
            if (not s.input_current(self.key) or self.invalid or self.lead.binding is not binding
                    or not self.lead.latest or self.lead.latest.get('segment_final')
                    or binding[0] != ' '.join(self.lead.latest['text'].split())):
                return
            # 主認識の再発声用に1枠を温存する。送信時の原子的な予算照合も必須。
            if not s.records.can_dispatch(seconds, s.s, requests=2):
                self.metrics['tail_result'] = 'no_budget'
                return
            client_id = hashlib.sha256((self.input_id+':tail').encode()).hexdigest()[:32]
            key, fresh = s.records.create(client_id, 'audio', audio)
            if not fresh:
                return
            s.records.prepare_audio(key, SimpleNamespace(duration=seconds), s.s,
                                    'cloud_speech_grpc', s.s.voice_stt_model)
            if not s.records.dispatch(key, s.s):
                self.metrics['tail_result'] = 'not_dispatched'
                return
            record = key
            self.metrics['tail_requests'] = 1
            self.transcript = await s.clients.recognize_tail(audio, s.s.voice_stt_model, billing)
            if not self.transcript:
                state = 'empty'
                self.metrics['tail_result'] = 'empty'
            elif s.input_current(self.key) and not self.invalid:
                self.metrics['tail_result'] = 'late'
                ready()
        except asyncio.CancelledError:
            state, code = 'outcome_unknown', 'CANCELLED'
            raise
        except Exception as exc:
            state, code = 'outcome_unknown', error_code(exc)
            self.metrics['tail_result'] = 'failed'
        finally:
            if record:
                elapsed = (time.monotonic()-start)*1000
                self.metrics['tail_elapsed_ms'] = round(elapsed, 2)
                s.records.usage(record, {'local_diagnostics': billing}, elapsed)
                s.records.state(record, state, code, language='ja-JP')

    async def close(self):
        self.invalid = True
        if self.task:
            if not self.session.input_current(self.key):
                self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        self.data.clear()
        self.transcript = ''
