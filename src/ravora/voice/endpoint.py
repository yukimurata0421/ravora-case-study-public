"""Track speech, silence and the end of a voice input."""

import re

from ravora.host_pipeline import (
    PhrasePause,
    asks_for_reply,
    continuation_request,
    turn_cue,
)
from ravora.voice import preview_timing
from ravora.voice.intent import _CONTINUING, _INVITE, _THINKING
from ravora.voice_activity import QuietSpeech


class SpeechEndpoint:
    """Per-input speech activity, measured on the captured 16 kHz audio timeline."""

    def __init__(
        self, silence_ms, *, local_onset=False, japanese=False, adaptive=False, preview=False, prefix=''
    ):
        self.silence_ms = silence_ms
        self.local_onset = local_onset
        self.event_ms = -1
        self.speech_ended = False
        self.last_loud_ms = 0 if local_onset else None
        self.has_text = False
        self.japanese = japanese
        self.adaptive = adaptive
        self.pause = PhrasePause(120 if preview else 200) if adaptive and japanese else None
        self.prefix = prefix + ' ' if prefix and preview and self.pause else ''
        self.resumed_request = False
        self.changed_at = self.previous_change = None
        self.interim = ''
        self.stable = False
        self.segment_final = False
        self.heard_until = -1
        self.last_end = ''
        self.repeated_end = False
        self.short_split = False
        self.quiet_speech = QuietSpeech() if self.pause else None

    @property
    def diagnostics(self):
        detector = self.quiet_speech
        return dict(
            silero=bool(detector and detector.model),
            quiet_voice_ms=detector.added_ms if detector else 0,
            ignored_bursts=detector.ignored_bursts if detector else 0,
        )

    def split_here(self):
        if self.quiet_speech:
            self.quiet_speech.split = True
            self.short_split = bool(self.last_loud_ms and self.last_loud_ms < 8000)

    def transcript(self, message, end_ms):
        text = message.get('text', '').strip()
        if not text:
            return
        self.has_text = True
        if self.interim != text:
            prefix = self.interim.rstrip('。？！!?')
            self.previous_change = self.changed_at if prefix and text.startswith(prefix) else None
            self.changed_at = end_ms
        self.interim = text
        self.heard_until = end_ms
        ending = text.rstrip('。！!？?')[-6:]
        self.repeated_end = len(ending) >= 4 and self.last_end == ending
        self.last_end = ending
        self.segment_final = message.get('segment_final') is True
        self.stable = self.segment_final or (message.get('stability') or 0) >= 0.8
        if self.prefix:
            self.resumed_request = text.startswith(self.prefix) and continuation_request(
                text[len(self.prefix) :], stable=self.stable
            )

    def observe_samples(self, end_ms, samples, power):
        if not self.japanese:
            self.observe_pcm(end_ms, power, len(samples))
            return
        # Preserve a quiet tail inside a 100 ms network packet. A later voiced
        # window always vetoes an earlier END, even inside the same packet.
        for pos in range(0, len(samples), 160):
            block = samples[pos : pos + 160]
            stop = end_ms - (len(samples) - pos - len(block)) / 16
            self.observe_pcm(stop, sum(x * x for x in block), len(block), block)

    def activity(self, event):
        offset = event['offset_ms']
        if offset < self.event_ms:
            return
        self.event_ms = offset
        self.speech_ended = event['type'] == 'SPEECH_ACTIVITY_END'

    def observe_pcm(self, end_ms, power, samples, block=None):
        # Local energy vetoes a late cloud END if the speaker has already resumed.
        voiced = power >= samples * (32768 * 0.01) ** 2  # -40 dBFS RMS
        if self.quiet_speech and block is not None:
            quiet = end_ms - (self.last_loud_ms or end_ms)
            voiced = self.quiet_speech.observe(block, power, quiet, end_ms, voiced)
        if self.pause:
            if (
                voiced
                and self.resumed_request
                and self.last_loud_ms is not None
                and end_ms - self.last_loud_ms >= self.pause.minimum_ms
            ):
                # 弱い語尾で区切りが立たない場合も、再発声後は新しい認識を待つ。
                self.resumed_request = False
            self.pause.feed(end_ms, voiced, samples / 16)
        if voiced:
            self.last_loud_ms = end_ms

    def recognizer_behind(self, end_ms):
        """長い無音中にも未確定部分が伸びる場合、STTのみ閉じて残りを受け取る。"""
        voice = self.last_loud_ms
        if (
            not self.pause
            or not self.pause.active
            or not voice
            or voice < 8000
            or len(self.interim) < 100
            or self.segment_final
            or self.stable
            or not self.quiet_speech.model
            or self.quiet_speech.waiting(end_ms)
            or self.quiet_speech.probability >= 0.20
            or end_ms - voice < 650
            or self.previous_change is None
            or self.previous_change < voice + 300
            or self.changed_at - self.previous_change < 60
            or end_ms - self.changed_at > 150
        ):
            return False
        tail = self.interim.rstrip('。').rsplit('。', 1)[-1]
        return bool(
            tail
            and turn_cue(tail) != 'wait'
            and not _THINKING.search(tail)
            and not _CONTINUING.search(tail)
        )

    def can_finish_segment(self, end_ms, draft_text):
        """長尺の分割認識で、末尾の無音待ちと最後のSTT区間の確定を重ねられるか。

        入力停止・発話許可には使わない。呼出側は入力を継続し、再発声時は
        保持した末尾を次の認識区間へ渡し、全文を再照合する必要がある。"""
        return preview_timing.can_finish_segment(self, end_ms, draft_text)

    def can_prepare_voice(self, end_ms, text):
        """マイクの停止や認識の確定を待たずに、破棄可能な端末内合成を始められるか。"""
        return preview_timing.can_prepare_voice(self, end_ms, text)

    def end_reason(self, end_ms):
        # Short requests are frequently followed by a correction after a breath.
        # STT can already finish in parallel; do not hand the floor over yet.
        if self.short_split and self.last_loud_ms and end_ms - self.last_loud_ms < 1050:
            return None
        if self.quiet_speech and self.quiet_speech.waiting(end_ms):
            return None
        if self.speech_ended:
            pause = self.silence_ms
            reason = 'speech_activity_end'
        elif self.last_loud_ms is not None and (self.has_text or self.local_onset):
            # A noise-triggered hands-free input may receive neither text nor activity events.
            pause = max(1500, 2 * self.silence_ms)
            reason = 'transcript_silence' if self.has_text else 'onset_silence'
        else:
            return None
        if self.japanese and self.has_text:
            tail = self.interim.rstrip('。').rsplit('。', 1)[-1]
            thinking = _THINKING.search(tail)
            incomplete = _CONTINUING.search(tail)
            voiced_until = self.last_loud_ms or 0
            fresh = self.heard_until >= voiced_until - 100
            long_turn = voiced_until >= 8000 or len(self.interim) >= 40
            setup = incomplete and (voiced_until >= 800 or re.search(r'えっと|うーん|待って|あのー', tail))
            explicit = _INVITE.search(tail)
            question = re.search(r'(?:ですか|ますか|[てで]るの)[？?]$', tail)
            if self.adaptive and voiced_until > 0:
                # 発話権を渡す前に、言い直しの余地を残す。仮案の準備は別に進める。
                quiet = end_ms - voiced_until
                # 区切り後の80ms未満の単発音にも仮案は失効させる。
                # 長尺で、終了通知と直近の認識が揃う場合のみ、待機の起点を戻せる。
                burst = self.pause.before_burst
                short_burst = (
                    long_turn
                    and burst is not None
                    and quiet >= 450
                    and end_ms - burst >= 850
                    and self.speech_ended
                    and self.event_ms >= burst
                    and self.heard_until >= voiced_until
                )
                if quiet < 850 and not short_burst:
                    return None
                settled = self.changed_at is not None and end_ms - self.changed_at >= 180
                current = self.heard_until >= voiced_until and (
                    self.stable or self.changed_at >= voiced_until
                )
                # 完結した依頼の直後に弱い語末が残る場合も、クラウドの終了を照合する。
                if (
                    fresh
                    and self.speech_ended
                    and self.event_ms >= voiced_until
                    and (self.stable or self.resumed_request)
                ):
                    current = True
                cue = turn_cue(tail) if self.pause.active or self.segment_final else ''
                if cue == 'wait':
                    thinking = True
                # 話し直した後の中止などは、対応する音声終了通知も待つ。
                resumed = (
                    self.resumed_request
                    and self.pause.count
                    and quiet >= 850
                    and self.speech_ended
                    and self.event_ms >= voiced_until
                )
                if (
                    settled
                    and current
                    and not incomplete
                    and len(tail) >= 4
                    and (not thinking or cue == 'request')
                    and (
                        resumed
                        or explicit
                        or question
                        or cue == 'request'
                        or asks_for_reply(tail)
                        or re.search(r'(?:お願いし(?:ます|たい)|[てで]よ)[。？！!?]?$', tail)
                    )
                ):
                    if self.speech_ended and self.event_ms >= voiced_until:
                        return 'speech_activity_end'
                    return 'request_silence'
                # 長い説明に続く評価は、クラウドの区間確定と終了通知の両方を待つ。
                if (
                    cue == 'feedback'
                    and self.segment_final
                    and settled
                    and current
                    and self.speech_ended
                    and self.event_ms >= voiced_until
                ):
                    return 'speech_activity_end'
                if quiet < 850:
                    return None
                # 短い返事は文字数だけで長い独白と扱わない。クラウドの区間確定も必要。
                if (
                    self.pause.active
                    and voiced_until < 8000
                    and quiet >= 1200
                    and self.segment_final
                    and settled
                    and current
                    and self.speech_ended
                    and self.event_ms >= voiced_until
                    and not (thinking or incomplete)
                ):
                    return 'speech_activity_end'
                # STTの古い末尾を再発声後の終話に流用しない。
                if self.heard_until < voiced_until:
                    pause = max(pause, 1600)
                if long_turn or thinking or setup:
                    # 発話の初めに待つよう言って考え込んだ場合も、途中の間を保つ。
                    waiting = thinking and re.search(r'待って|えー*っ?と|うーん', self.interim[-40:])
                    pause = max(pause, 3000 if long_turn or waiting or voiced_until >= 3000 else 1600)
            elif (
                fresh
                and len(tail) >= 4
                and not (incomplete or thinking)
                and (self.stable or (self.speech_ended and self.repeated_end))
                and (explicit or question)
                and (self.speech_ended or self.event_ms < 0)
            ):
                # Cloud END can include its own hangover. Count the already
                # observed quiet frames once, never before the latest local voice.
                if self.last_loud_ms and end_ms - self.last_loud_ms >= (360 if explicit else 500):
                    return reason
            elif long_turn or (fresh and (thinking or setup)):
                # A long explanation may contain full sentences and several
                # seconds of thinking. Do not take a VAD break as a handover.
                pause = max(pause, 3000 if long_turn or voiced_until >= 3000 else 1600)
        if end_ms - max(self.event_ms, self.last_loud_ms or 0) >= pause:
            return reason
        return None
