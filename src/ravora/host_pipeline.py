"""日本語の開発者音声。入力ごとに作り、未確定の情報は次の会話に渡さない。"""
import asyncio
from collections import deque
from dataclasses import dataclass, field
import re
import time

from ravora.host_delivery import compact, request_spelling, select
from ravora.host_reply import HostReply, feedback_ending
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
    r'(?:良かった|よかった|面白かった|楽しかった|[たな]らいい|ばいい|いいと思う|選ぶ|後でいいよ|でしょうか|ですか|になりますか)|'
    r'のは(?:どっち|どれ|どちら)|どこで(?:使う|試す|やる|会う)|'
    r'[てで]くれない[？?]|[一二三123]つ[^。？！!?]{0,8}[てで]くれない|[てで]くれますか|[てで]ほしい|[てで]欲しい|'
    r'(?:し|作れ|でき)たりしない[？?]|[とど]いて|しなくていいからね|'
    r'(?:どっち|どちら|どれ)(?:がいい|にする|が好き)|選んで|聞かせて|'
    r'(?:どんな|そうな)感じ(?:が)?した|[てで]みて|[てで]もらえますか)[。？！!?]?$')


def asks_for_reply(text):
    return bool(_QUESTION.search(re.sub(r'\s+', '', text[-64:])))


# 呼びかけと、考え中・言い直しを分ける。疑問符だけで話者を交代しない。
_WAIT = re.compile(r'待って(?:ね|よ|ください|くれる|ほしい|もらっていい)?$|(?:えー*っ?と|あのー|うーん|やっぱり|いや|じゃなくて|というか|訂正)$')
_ADVICE = re.compile(r'(?:[ただ]方が|[ただ]ほうが|[てで]も)(?:いい|良い)(?:かな|ですか)$')
_ASK = re.compile(
    r'(?:[一二三123]つ|ひとつ|ふたつ|一言|だけ|候補|案|名前|言葉|理由|例|説明|お祝い|要約|紹介|提案)'
    r'[^。？！!?]{0,16}(?:して|出して|挙げて|付けて|つけて|言って|聞いて|書いて|褒めて|まとめて|答えて|直して|教えて|選んで)$|'
    r'(?:どこ|何|なに|どっち|どれ|どちら|いつ|誰|どう|いくつ|いくら|どのくらい)'
    r'[^。？！!?]{0,20}(?:する|しようか|かかる|かかってる|になる|にしよう|必要|です|でしょう|たい|がいい)$|'
    r'(?:どこ|どっち|どちら)(?:に|へ)(?:ある|いる|行く|向かう)(?:の|んですか)?$|'
    r'(?:何分|何円|何個|何人|何時|何回|いくら|いくつ|どれくらい|どのくらい)(?:なの|になるの|かな)?$')


_OPEN_TAIL = re.compile(r'(?:どこまで|聞いて|聞かせて)[。！!]*$')
_UNSETTLED_TAIL = re.compile(r'(?:して|[てで]みて)[。！!]?$')


def turn_cue(tail):
    """無音中の暫定的な判断。再発話・STTの訂正があれば現時点の末尾で再評価する。"""
    text = re.sub(r'\s+', '', tail[-80:]).rstrip('。？！!?…')
    if _WAIT.search(text) or text.endswith(('なくてもいいかな', '待ってもいいかな')):
        return 'wait'
    if feedback_ending(text):
        return 'feedback'
    if _ADVICE.search(text) or _ASK.search(text):
        return 'request'
    return ''


_STOP_REQUEST = re.compile(
    r'(?:(?:やめ|止め)(?:よう|ておこう|とこう)(?:か|ね)?|(?:やめ|止め|中止し)て(?:ください)?|'
    r'ここまでにしよう(?:か)?|(?:答え|続け|話さ|聞か)なくていい(?:よ|からね)?)$')


def continuation_request(rest, *, stable):
    """前半の依頼を手掛かりにせず、言い直した部分の完結だけを見る。"""
    text = re.sub(r'\s+', '', rest)
    if not stable and not text.endswith(('。', '！', '？', '!', '?')):
        return False
    tail = re.split(r'[。？！!?]', text.rstrip('。？！!?'))[-1]
    cue = turn_cue(tail)
    if (not tail or cue == 'wait' or '待って' in tail or _OPEN_TAIL.search(tail)
            or re.search(r'[「」『』“”"]', text)):
        return False
    return bool(_STOP_REQUEST.search(tail) or _DIRECT.search(tail)
                or (stable and (cue == 'request' or asks_for_reply(tail))))


class PhrasePause:
    """単一の発話内で無音を検出する。文字列の確定や音声の切断は行わない。"""
    def __init__(self, minimum_ms=200):
        self.minimum_ms = minimum_ms
        self.voice = deque()
        self.active = False
        self.count = self.resumed = 0
        self.first_ms = None
        self.before_burst = None
        self.burst_start = None

    def feed(self, end_ms, voiced, duration_ms):
        if voiced:
            if self.active:
                self.before_burst = self.voice[-1][0]
                self.burst_start = end_ms - duration_ms
                self.resumed += 1
                self.active = False
            if self.before_burst is not None and end_ms - self.burst_start >= 80:
                self.before_burst = self.burst_start = None
            self.voice.append((end_ms, duration_ms))
            while self.voice[0][0] <= end_ms - 200:
                self.voice.popleft()
        elif (self.voice and not self.active and end_ms - self.voice[-1][0] >= self.minimum_ms
              and sum(duration for _, duration in self.voice) >= 60):
            # 直前の200msに60ms以上の声。単発の打音では区切らない。
            self.active = True
            self.count += 1
            if self.first_ms is None:
                self.first_ms = end_ms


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
    def __init__(self, lookup, *, quiet_ms=300, max_drafts=2, adaptive=False):
        self.lookup = lookup
        self.adaptive = adaptive
        self.quiet_ms = quiet_ms
        self.max_drafts = max_drafts
        self.attempts = 0
        self.retired = []
        self.background = None
        self.prefix = ''
        self.metrics = {}
        self.closed = False
        self.draft = None
        self.binding = None
        self.latest = None
        self.position = 0
        self.draft_pause = None
        self.draft_through = None
        self.delivery = None
        self.checked = None

    def observe(self, message, position):
        if self.closed:
            return
        self.latest = message
        self.position = position
        if position >= 5000:
            self._prefetch(message, position)

    def _prefetch(self, message, position):
        if self.background:
            return
        text = message['text']
        if not (message.get('segment_final') or (message.get('stability') or 0) >= .8):
            text = text[:message.get('final_chars', 0)]
        if len(compact(text)) < 8:
            return
        self.prefix = text
        self.metrics['lookup_position_ms'] = position
        self.background = asyncio.create_task(self._lookup(text))

    def checkpoint(self, pause, position, reaction):
        """一区切りにつき新しい認識だけを照会し、発話再開前の仮案を失効させる。"""
        if self.closed or not pause:
            return
        if pause.count:
            self.metrics.update(phrase_pauses=pause.count, phrase_resumes=pause.resumed,
                                first_phrase_ms=pause.first_ms)
        if ((self.draft_pause is not None and pause.resumed >= self.draft_pause)
                or (self.draft_through is not None and pause.voice and pause.voice[-1][0] > self.draft_through)):
            # 認識が明瞭で通常の区切りより先に準備した場合も、次の有声区間で無効にする。
            self.resumed()
        if not pause.active or not self.latest or self.position > position:
            return
        stamp = (pause.count, self.position, self.latest.get('final_chars'), self.latest['text'])
        if self.checked == stamp:
            return
        self.checked = stamp
        self._prefetch(self.latest, position)
        reaction(self.latest)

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

    def resumed(self):
        """認識を先に閉じた後の再発声。同じ文面でも、それまでの仮案は使わない。"""
        if self.binding:
            self.binding = None
            self.metrics['draft_result'] = 'voice_resumed'

    def replaceable(self, text):
        """仮案がない、または発話再開・文面変更で採用できない場合だけ、残り回数内で作れる。"""
        if not self.draft:
            return True
        return self.attempts < self.max_drafts and (
            not self.binding or request_spelling(self.binding[0]) != request_spelling(text))

    def offer(self, position, quiet_ms, stopped, delivery, prepare, *, update=False, pause=None,
              continuation=False):
        """有効な仮案は常に一つ。短い無音だけで発話を閉じたり再生したりしない。"""
        msg = self.latest
        paused = pause is not None and pause.active
        if self.closed or not msg:
            return
        text = ' '.join(msg['text'].split())
        if not self.replaceable(text):
            return
        # 弱い語尾に対する認識のずれは先行合成と同じく最大100 ms。
        # 一度区切った後、最後の有声音が短く次の区切りが立たない場合は200 ms待つ。
        if (self.adaptive and continuation and not stopped and pause and pause.count
                and quiet_ms >= (pause.minimum_ms if paused else 200)
                and self.position >= position - quiet_ms - 100
                and (self.draft_through is None or self.position > self.draft_through)
                and len(text) <= 1000):
            self._start(text, position, quiet_ms, stopped, delivery, prepare, pause, continuation=True)
            return
        # 長い口述の途中の相づちで2回目の枠を使い切らない。
        if self.attempts and len(text) >= 100 and not stopped:
            # 弱い語末だけでは音声区間の長さが足りず pause が立たない場合がある。
            # 旧案を破棄した後に届いた明確な依頼・指摘なら通常の間で作り直せる。
            renewed = (self.adaptive and self.binding is None and self.draft_through is not None
                       and self.position > self.draft_through and quiet_ms >= self.quiet_ms
                       and (turn_cue(text) == 'feedback' or _DIRECT.search(text) or asks_for_reply(text)))
            if (not (paused or renewed) or quiet_ms < 200 or self.position < position - quiet_ms
                    or _OPEN_TAIL.search(text)):
                return
        # A short, settled question can finish before the normal five-second
        # prefetch window. Keep the same final text, delivery and cancellation gates.
        short = position < 5000
        if short and (position < 1200 or not paused or quiet_ms < 350
                      or not (msg.get('segment_final') or (msg.get('stability') or 0) >= .8)
                      or not (turn_cue(text) == 'request' or asks_for_reply(text)
                              or _DIRECT.search(text) or _REQUEST.search(text))
                      or turn_cue(text) == 'wait'):
            return
        if len(compact(text)) < (5 if short else 12) or position-self.position > 1800:
            return
        complete = msg.get('segment_final')
        request = _REQUEST.search(text)
        age = position - self.position
        cue = turn_cue(text) if self.adaptive or (pause and pause.count) else ''
        if cue == 'wait':
            return
        invitation = _DIRECT.search(text) or asks_for_reply(text)
        direct = invitation or cue == 'request'
        if not stopped:
            stable = complete or (msg.get('stability') or 0) >= .8
            # 長い説明の「どこまで」「聞いて」は依頼の途中でも現れる。
            # 明確な呼びかけだけ、最初の区切りで仮案を作れる。音声の確定は別。
            long_turn = position >= 8000 and len(text) >= 40
            # 「～して。」→「～してくれる？」「～してみて。」→「～してみても…」。
            # 部分認識の句点だけで枠を消費せず、語尾が伸びたらすぐ再評価する。
            if (self.adaptive and long_turn and not stable and _UNSETTLED_TAIL.search(text)
                    and quiet_ms < self.quiet_ms + 200):
                return
            if long_turn and not direct and cue != 'feedback' and re.search(r'いいよ[。！!]?$', text):
                return
            if long_turn and not complete and _OPEN_TAIL.search(text) and quiet_ms < self.quiet_ms+200:
                return
            # 語末の弱い音が部分認識より一拍遅れることがある。文面の一致は確定時に必須。
            complete_tail = direct or request or cue == 'feedback'
            slack = 100 if long_turn and complete_tail else 0
            # 口述の終わりで語尾まで認識済みなら、最初の区切りで生成だけを始める。
            # 新しい部分認識で末尾が揺れただけでは、二つ目の枠は消費しない。
            # 「〜して。」は「〜してくれる？」に伸びる。安定度の低い途中認識では
            # 呼びかけと終止記号がそろい、末尾まで聞いた場合に限り100msから仮案を作る。
            explicit = invitation and text.endswith(('。','？','?','！','!'))
            adaptive = (self.adaptive and long_turn and len(text) >= 100 and pause is not None and pause.voice
                        and self.attempts == 0 and direct and not _OPEN_TAIL.search(text)
                        and self.position >= position - quiet_ms
                        and ((explicit and quiet_ms >= 100) or (stable and paused and quiet_ms >= 120))
                        and (update or age <= 300))
            ready = adaptive or (long_turn and len(text) >= 100 and paused and complete_tail
                     and self.attempts == 0 and self.quiet_ms == 300
                     and self.position >= position-quiet_ms and quiet_ms >= 200
                     and (update or 70 <= age <= 300)
                     and not _OPEN_TAIL.search(text))
            if (not ready and quiet_ms < self.quiet_ms-40) or self.position < position-quiet_ms-slack:
                return
            aged = 70 <= age <= (650 if long_turn else 400) and quiet_ms >= self.quiet_ms
            closing = update and age == 0 and quiet_ms >= self.quiet_ms + (0 if paused and (direct or not long_turn) else 100)
            if (long_turn and paused and complete_tail and not _OPEN_TAIL.search(text)
                    and quiet_ms >= 260 and update and age == 0):
                closing = True
            if not (ready or (request and stable) or (complete_tail and (aged or closing))
                    or (stable and age >= 100 and direct)):
                return
            if ready:
                self.metrics['first_pause_draft'] = True
            if adaptive:
                self.metrics['adaptive_pause_ms'] = round(quiet_ms)
        elif not (complete or (age <= 380 and (direct or _CLOSED.search(text)))
                  or (update and quiet_ms >= 270 and (msg.get('stability') or 0) >= .8)):
            return
        self._start(text, position, quiet_ms, stopped, delivery, prepare, pause)

    def _start(self, text, position, quiet_ms, stopped, delivery, prepare, pause, *, continuation=False):
        estimate = select(text, delivery)
        if self.draft:
            # 条件がそろってから差し替える。認識の一時的な揺れだけで有効な案を捨てない。
            self.retired.append(self.draft)
            self.metrics.pop('draft_result', None)
        self.attempts += 1
        self.binding = (text, estimate)
        self.draft_pause = pause.count if pause and pause.active and not stopped else None
        self.draft_through = position if self.adaptive and not stopped else None
        self.metrics.update(draft_attempts=self.attempts,
                            draft_position_ms=position, draft_final_segment=bool(self.latest.get('segment_final')),
                            continuation_draft=continuation,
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
        if self.delivery:
            await self.delivery.close()
        tasks = [task for task in (self.background, self.draft, *self.retired) if task]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.prefix = ''
        self.retired = []
        self.checked = self.latest = self.binding = self.background = self.draft = None


class PrivateSpeech:
    """プレビューは合成専用。受信完了後に同一本文・演技・出力形式を再検査する。"""
    def __init__(self, estimate, limit, *, kanon=False, source='', local_preview=False, classify=True):
        self.local_preview = local_preview
        self.reply = HostReply(estimate, limit, kanon=kanon, focus=True, source=source, classify=classify)
        self.decoder = PublicDecoder(structured=True, expand_wire=self.reply.expand, limit=limit)
        self.final = None

    def feed(self, delta):
        self.decoder.feed(delta)
        if self.reply.kanon or self.local_preview:
            return self.reply.closed_speech(self.decoder.raw)
        preview = self.reply.preview_output(self.decoder.raw)
        return preview.speech if preview else None

    def finish(self):
        self.final, = self.decoder.feed('', final=True)
        return self.final
