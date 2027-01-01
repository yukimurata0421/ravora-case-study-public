"""途中認識、無音時間、語尾から確定・保留・先行準備を判定する。"""

import re

from ravora import owner_handoff, voice_trace
from ravora.voice import preview_timing, silence, turn_completion, utterance
from ravora.voice.capture import PhrasePause
from ravora.voice.intent import (
    asks_for_reply,
    completed_alternative as completed_alternative,
    continuation_request,
    turn_cue,
)
from ravora.voice_activity import QuietSpeech
from ravora.voice_clauses import (
    local_invitation,
    local_question,
)


class SpeechEndpoint:
    """Per-input speech activity, measured on the captured 16 kHz audio timeline."""

    def __init__(
        self,
        silence_ms,
        *,
        local_onset=False,
        japanese=False,
        adaptive=False,
        preview=False,
        prefix='',
        client_vad=False,
        incremental=False,
        monitored=False,
        dialects=(),
        owner_pause=False,
        flow=None,
    ):
        self.silence_ms = silence_ms
        self.local_onset = local_onset
        self.client_vad = client_vad
        self.incremental = incremental and client_vad and japanese and adaptive and preview
        self.monitored = bool(monitored and self.incremental)
        self.owner_pause = bool(owner_pause and self.incremental and not prefix)
        # 第一声より前はスピーカーでも再発声を検知できる。再生中の監視を
        # 許すかどうかは duplex に任せ、再発声後の終話判定とは分ける。
        self.owner_resume = bool(owner_pause and self.incremental and prefix)
        self.owner_b3 = False
        # スピーカーでは返答が出る前だけマイクを監視する。再生中の監視とは別。
        self.watch_before_playback = False
        self.brief_question = False
        self.owner_delay = None
        self.tail_delay = None
        self.owner_floor_ms = 0
        self.extended_pause = False
        self.longest_break_ms = 0
        self.recent_breath_ms = None
        self.flow = flow if self.incremental else None
        self.quiet_mark = self.pair_mark = None
        self.dialects = dialects
        # 受信済みPCMの時間と、実際に復号が追いついた時間を混同しない。
        self.decoded_ms = 0
        self.word_ms = None
        self.snapshot_ms = None
        self.repeated_snapshot = False
        self.quiet_rejoin = None
        self.handoff_ms = None
        self.event_ms = -1
        self.speech_ended = False
        self.last_loud_ms = 0 if local_onset else None
        self.last_loud_speech = False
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
        self.quiet_speech = QuietSpeech(owner=self.owner_pause or self.owner_resume) if self.pause else None

    @property
    def diagnostics(self):
        detector = self.quiet_speech
        result = dict(
            silero=bool(detector and detector.model),
            quiet_voice_ms=detector.added_ms if detector else 0,
            ignored_bursts=detector.ignored_bursts if detector else 0,
        )
        if self.monitored or self.owner_pause:
            result['monitored_handoff_ms'] = self.handoff_ms
        if detector and (self.owner_pause or self.owner_resume):
            result['ignored_rumble_ms'] = detector.ignored_rumble_ms
        return result

    def split_here(self):
        if self.quiet_speech:
            self.quiet_speech.split = True
            self.short_split = bool(self.last_loud_ms and self.last_loud_ms < 8000)

    def transcript(self, message, end_ms):
        text = message.get('text', '').strip()
        if not text:
            return
        self.has_text = True
        self.quiet_rejoin = None
        if self.interim != text:
            prefix = self.interim.rstrip('。？！!?')
            self.previous_change = self.changed_at if prefix and text.startswith(prefix) else None
            self.changed_at = end_ms
            self.word_ms = self.decoded_ms
        through = message.get('snapshot_until_ms')
        self.repeated_snapshot = bool(
            self.snapshot_ms is not None
            and through is not None
            and self.snapshot_ms < through
            and not self.segment_final
            and self.interim == text
        )
        self.snapshot_ms = through
        if self.owner_pause:
            eligible = self.snapshot_ms is not None and not message.get('segment_final')
            # 説明の途中で一文を言い切り、間を置いて続ける場合がある。
            # 既に息継ぎの長い入力では、明確な呼び掛けを従来の監視経路に任せる。
            measured = self.last_loud_ms or 0
            continuous = len(text) >= 120 or measured >= 15000 or self.longest_break_ms >= 1300
            self.owner_delay = utterance.owner_pause_ms(text, self.dialects) if eligible else None
            if (
                eligible
                and not continuous
                and not self.owner_delay
                and (
                    (self.monitored and utterance.context_question(text))
                    # スピーカーでも本人用B3は返答の再生前までマイクを監視する。
                    or (self.owner_b3 and 900 <= measured <= 6000
                        and self.longest_break_ms < 500 and not self.prefix
                        and utterance.context_question(text, modified_noun=True))
                )
            ):
                self.owner_delay = 900
            if (
                self.monitored
                and eligible
                and not continuous
                and not self.owner_delay
                and utterance.complete_revision(text)
            ):
                self.owner_delay = 1100
            self.owner_floor_ms = utterance.owner_floor(text, measured, self.owner_delay) if eligible else 0
            # 先行照合が速く済んでも、冒頭1秒の問いの直後は補足を聞き取る。
            # 後続の全文では持ち越さず、再び音声長と文末から判定する。
            self.brief_question = bool(
                self.owner_b3 and self.watch_before_playback
                and 0 < measured <= 1000 and self.owner_delay == 420
            )
            if self.brief_question:
                self.owner_floor_ms = max(800, self.owner_floor_ms)
            if self.owner_b3 and self.owner_floor_ms > 1600:
                # 短い挿入句を言い始めたばかりの時は、通常の言い切りより長く取る。
                self.owner_floor_ms = 2400
            # 長めの息継ぎの直後、ひと言の問いの後に理由や条件が続くことがある。
            # 一つの短い窓を超えて話し続けたら、前の間を理由に明確な質問を待たせない。
            if (
                eligible
                and self.recent_breath_ms is not None
                and 0 < measured - self.recent_breath_ms < 1200
            ):
                self.owner_floor_ms = max(self.owner_floor_ms, 700)
            if (
                self.owner_floor_ms >= 1600
                or (measured and measured < 320)
                or (continuous and self.owner_delay != 360)
            ):
                self.owner_delay = None
            elif self.owner_delay:
                if self.owner_delay != 360 and self.longest_break_ms >= 500:
                    self.owner_delay = max(self.owner_delay, self.longest_break_ms + 200)
                self.owner_delay = max(self.owner_delay, self.owner_floor_ms)
            self.extended_pause = bool(
                eligible
                and not self.owner_delay
                and utterance.second_pause(text)
                and (not continuous or utterance.SPELLING.search(text.rstrip('。!?')))
            )
        elif self.owner_resume:
            # 早く閉じるには、追加部分だけで質問が成立することが必要。仮案とは独立。
            self.extended_pause = bool(
                self.snapshot_ms is not None
                and not message.get('segment_final')
                and text.startswith(self.prefix)
                and 320 <= (self.last_loud_ms or 0) < 15000
                and self.longest_break_ms < 1300
                and (
                    utterance.resumed_question(text[len(self.prefix) :])
                    or (self.monitored and utterance.postposed_request(text[len(self.prefix) :]))
                )
            )
        # 補足の完了は終話だけの判断。資料の送信や下書きの許可条件には使わない。
        self.tail_delay = None
        if (
            self.monitored
            and (self.owner_pause or self.owner_resume)
            and not self.owner_delay
            and self.snapshot_ms is not None
            and not message.get('segment_final')
            and 320 <= (self.last_loud_ms or 0) < 12000
            and self.longest_break_ms < 900
            and text.startswith(self.prefix)
        ):
            extra = text[len(self.prefix) :]
            if len(extra) < 120 and utterance.closed_question(extra, resumed=self.owner_resume):
                self.tail_delay = max(1100, self.owner_floor_ms)
            elif (
                self.owner_resume
                and self.last_loud_ms >= 8000
                and len(text) >= 40
                and utterance.resumed_statement(extra)
            ):
                self.tail_delay = 1800
        self.interim = text
        self.heard_until = end_ms
        ending = text.rstrip('。！!？?')[-6:]
        self.repeated_end = len(ending) >= 4 and self.last_end == ending
        self.last_end = ending
        self.segment_final = message.get('segment_final') is True
        self.stable = self.segment_final or (message.get('stability') or 0) >= 0.8
        if self.prefix:
            self.resumed_request = text.startswith(self.prefix) and continuation_request(
                text[len(self.prefix) :], stable=self.stable or self.incremental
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
            self.quiet_speech.decay_guard = self.owner_b3 and self.monitored and self.owner_pause
            voiced = self.quiet_speech.observe(block, power, quiet, end_ms, voiced)
        if self.pause:
            if (
                voiced
                and (self.owner_pause or self.owner_resume)
                and self.pause.before_burst is not None
                and end_ms - self.pause.burst_start >= 80
                and sum(ms for at, ms in self.pause.voice if at > self.pause.burst_start) >= 50
            ):
                # 単発の物音まで息継ぎに含めない。声が続いたことを確認してから更新。
                length = self.pause.burst_start - self.pause.before_burst
                self.longest_break_ms = max(self.longest_break_ms, length)
                if length >= 500:
                    self.recent_breath_ms = self.pause.burst_start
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
            # 弱い声を補う判定と同じ水準。後から検出した物音に前の声の確信度を継がない。
            self.last_loud_speech = bool(
                self.quiet_speech and self.quiet_speech.model and self.quiet_speech.probability >= 0.35
            )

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
            and not utterance.THINKING.search(tail)
            and not utterance.CONTINUING.search(tail)
        )

    def can_finish_segment(self, end_ms, draft_text):
        """長尺の分割認識で、末尾の無音待ちと最後のSTT区間の確定を重ねられるか。

        入力停止・発話許可には使わない。呼出側は入力を継続し、再発声時は
        保持した末尾を次の認識区間へ渡し、全文を再照合する必要がある。"""
        return preview_timing.can_finish_segment(self, end_ms, draft_text)

    def can_prepare_voice(self, end_ms, text):
        """マイクの停止や認識の確定を待たずに、破棄可能な端末内合成を始められるか。"""
        return preview_timing.can_prepare_voice(self, end_ms, text)

    def preview_cue(self, end_ms, text):
        """実音の区切りで、次の文字更新がなくても取り消せる準備を始める。"""
        return preview_timing.preview_cue(self, end_ms, text)

    def _snapshot_ready(self, end_ms, *, report=False, preparing=False):
        """音量・補助VAD・最新の声を含む全文の三つが揃った最初の窓を記録する。"""
        voiced = self.last_loud_ms
        if (
            not voiced
            or not self.quiet_speech.model
            or self.quiet_speech.probability >= 0.20
            or self.quiet_speech.snapshot_waiting(end_ms)
            or end_ms <= voiced
        ):
            return False
        quiet = end_ms - voiced
        if report and self.flow and self.quiet_mark != voiced:
            self.flow.mark('vad_quiet', voiced, end_ms, round(1000 * self.quiet_speech.probability))
            self.quiet_mark = voiced
        if (
            not self.interim
            or self.short_split
            or self.segment_final
            or not self.pause.count
            or quiet < (self.pause.minimum_ms if self.pause.active else 360)
            or self.snapshot_ms is None
            or not voiced <= self.snapshot_ms <= end_ms
        ):
            return False
        if report and self.flow and self.pair_mark != (voiced, self.snapshot_ms):
            estimate = (
                self.owner_delay
                or self.tail_delay
                or (max(1600, self.owner_floor_ms) if self.extended_pause else 0)
            )
            self.flow.mark('vad_pair', voiced, self.snapshot_ms, estimate)
            self.pair_mark = (voiced, self.snapshot_ms)
        if self.pause.active or self.pause.before_burst is not None:
            return True
        # 直近200 msの発声が60 msに満たない弱い語尾。末尾自体を声と判別し、
        # 本人用の言い切り猶予と低音量を確認した場合だけ通常の終話に復帰する。
        if (
            self.owner_pause
            and self.owner_delay
            and self.last_loud_speech
            and quiet >= max(700, self.owner_delay)
            and (self.quiet_speech.last_impulse_ms or 0) <= self.snapshot_ms
        ):
            return self._quiet_tail()
        return self.extended_pause and quiet >= (440 if preparing else 1600)

    def owner_candidate(self, end_ms):
        """別タスクからの先読み判定は計測値を書き換えず、到着済み音声の末尾で再照合。"""
        return bool(self.owner_pause and self.owner_delay and self._snapshot_ready(end_ms))

    def _pause_covered(self, end_ms, *, minimum=500):
        return silence.pause_covered(self, end_ms, minimum=minimum)

    def dispatch_delay(self):
        return silence.dispatch_delay(self)

    def silence_dispatch_due(self, end_ms):
        return silence.silence_dispatch_due(self, end_ms)

    def snapshot_dispatch_due(self, end_ms):
        return silence.snapshot_dispatch_due(self, end_ms)

    def _dispatch_text(self):
        return silence.dispatch_text(self)

    _pause_pending = staticmethod(silence.pause_pending)

    def _pause_handoff(self, end_ms, draft):
        return silence.pause_handoff(self, end_ms, draft)

    def _finished_explanation(self):
        return turn_completion.finished_explanation(self)

    def _closed_after_sound(self, text):
        return silence.closed_after_sound(self, text)

    def _hold_after_sound(self, boundary):
        return silence.hold_after_sound(self, boundary)

    def _completed_tail(self, end_ms, draft):
        return turn_completion.completed_tail(self, end_ms, draft)

    def _answered_sentence(self, end_ms, draft):
        return turn_completion.answered_sentence(self, end_ms, draft)

    def _answered_pause(self, end_ms, draft):
        return turn_completion.answered_pause(self, end_ms, draft)

    def reaction_candidate(self, end_ms, message):
        """Lunaの準備に依存しないJEVの途中判定。短窓や話し直し前の文は使わない。"""
        return bool(
            self.owner_pause
            and message
            and self.last_loud_ms
            and end_ms - self.last_loud_ms >= 320
            and (self.owner_delay or self.extended_pause or self.tail_delay)
            and self.snapshot_ms == message.get('snapshot_until_ms')
            and self.interim == message['text'].strip()
            and self._snapshot_ready(end_ms, preparing=True)
            and (self.quiet_speech.last_impulse_ms or 0) <= self.snapshot_ms
            and self._settled_tail()
        )

    def owner_proposal(self, end_ms):
        """全文が声を覆い、低音量が続く場合に限り、VADの減衰中にも取り消せる仮案を用意する。"""
        if not self.owner_pause or not self.owner_delay:
            return False
        return self._quiet_snapshot(end_ms)

    def mark_candidate(self, end_ms, *, draft_only=False):
        # 生成だけを許す候補には早期の終話時刻がない。数値トレースでは0で表す。
        target = 0 if draft_only else (self.owner_delay or 0)
        voice_trace.mark('turn_candidate', self.snapshot_ms, target, end_ms - self.last_loud_ms)

    def private_candidate(self, end_ms):
        """再生の判断とは独立。本人の発話全体を読み終えた場合に一案だけ先に用意する。"""
        voice = self.last_loud_ms
        through = self.snapshot_ms
        detector = self.quiet_speech
        if (
            not self.owner_pause
            or self.prefix
            or not self.incremental
            or not self.interim
            or not voice
            or voice < 320
            or through is None
            or not voice <= through <= end_ms
            or self.segment_final
            or self.short_split
            or not detector
            or not detector.model
            or detector.snapshot_waiting(end_ms)
            or end_ms - voice < 120
        ):
            return False
        # 声の余韻でVADが高くても、音量が十分に下がっていれば裏で準備だけできる。
        power = list(detector.power)[-12:]
        if detector.probability >= 0.20 and (
            len(power) < 12 or max(power) >= (32768 * 10 ** (-46 / 20)) ** 2
        ):
            return False
        compact = re.sub(r'\s+', '', self.interim)
        tail = compact.rstrip('。！!？?')
        if (
            (len(tail) < 4 and not utterance.SHORT_WHY.fullmatch(compact))
            or utterance.open_sequence(tail)
            or utterance.REPAIR.search(tail)
            or utterance.ENUMERATION.search(compact)
            or turn_cue(compact) == 'wait'
            or re.search(
                r'[「」『』“”"…（(]|待って|まって|独り言|引用|例文|台詞|セリフ|まだ続|言い直|取り消',
                compact,
            )
        ):
            return False
        if self.monitored and utterance.SHORT_WHY.fullmatch(compact):
            return end_ms - voice >= 300 and self._quiet_tail()
        if not (self.owner_delay or self.extended_pause or utterance.second_pause(compact)):
            return False
        wait = 120
        if self.longest_break_ms >= 1300 or voice >= 15000:
            wait = 260
        if utterance.HESITATION.search(
            re.split('[。！？!?]', tail)[-1]
        ) and not utterance.SCOPE_QUESTION.search(tail):
            return False
        if utterance.CONTINUING.search(tail) and not compact.endswith(('?', '？')):
            wait = max(wait, 280)
        return end_ms - voice >= wait

    def _quiet_snapshot(self, end_ms, *, preparing=False):
        """録音済みの末尾までを含む全文だけ。短窓や追加した無音は使わない。"""
        if self._snapshot_ready(end_ms, preparing=preparing):
            return True
        detector = self.quiet_speech
        voiced = self.last_loud_ms
        if (
            not self.interim
            or self.segment_final
            or self.short_split
            or not self.pause.active
            or not self.pause.count
            or not voiced
            or end_ms - voiced < 160
            or self.snapshot_ms is None
            or not voiced <= self.snapshot_ms <= end_ms
            or not detector.model
            or detector.snapshot_waiting(end_ms)
        ):
            return False
        return self._quiet_tail()

    def _quiet_tail(self):
        # 10 ms単位で直近120 msすべての音量を確認する。
        power = list(self.quiet_speech.power)[-12:]
        return len(power) == 12 and max(power) < (32768 * 10 ** (-48 / 20)) ** 2

    def _settled_tail(self):
        """長い説明の末尾に限り、静かな定常音も許す。通常のVADや発声開始は変えない。"""
        if self._quiet_tail():
            return True
        detector = self.quiet_speech
        power = list(detector.power)
        if (
            not detector.model
            or detector.split
            or detector.probability >= 0.05
            or len(power) < 35
            or self.snapshot_ms is None
            or (detector.last_impulse_ms or 0) > self.snapshot_ms
        ):
            return False
        # 直前230 msの中央値と最後の120 msを比較。持続して強くなる音と
        # 5 dB以上の瞬間的な音を除外し、絶対上限も残す。powerは振幅の二乗。
        floor = sorted(power[-35:-12])[11]
        tail = power[-12:]
        low = 32768**2 * 10 ** (-48 / 10)
        return (
            floor < low
            and sum(tail) / len(tail) < min(low, floor * 2)
            and max(tail) < min(32768**2 * 10 ** (-44 / 10), floor * 10**0.5)
        )

    def draft_floor_ms(self):
        return preview_timing.draft_floor_ms(self)

    def hold_opening(self, quiet):
        """呼び掛けや短い導入で仮送信を使い切らない。先読み・録音は継続。"""
        if quiet < 500 and silence.unfinished_opening(self):
            return True
        return preview_timing.hold_opening(self, quiet)

    def _long_restart(self, end_ms, *, closing=False):
        return preview_timing.long_restart(self, end_ms, closing=closing)

    def _trailing_remark(self, end_ms):
        """言い切りに続く短い過去形の補足。語尾が弱く区切りが立たなくても再準備だけ許す。"""
        return preview_timing.trailing_remark(self, end_ms)

    def _completed_example(self):
        return turn_completion.completed_example(self)

    def _generated_close(self, end_ms, draft, ready):
        return turn_completion.generated_close(self, end_ms, draft, ready)

    def _buffered_close(self, end_ms, draft, ready):
        return turn_completion.buffered_close(self, end_ms, draft, ready)

    def _example_conclusion(self):
        return turn_completion.example_conclusion(self)

    def _fresh_statement(self, end_ms):
        return turn_completion.fresh_statement(self, end_ms)

    def _work_question(self):
        return turn_completion.work_question(self)

    def work_question_ready(self, end_ms):
        return turn_completion.work_question_ready(self, end_ms)

    def verified_nonvoice(self, text, boundary, through):
        """打音を含む全文の再認識。候補・履歴・送信許可にはしない。"""
        if (
            self.snapshot_ms == boundary
            and self.interim == text
            and (self._work_question() or self._closed_after_sound(text))
        ):
            self.quiet_rejoin = (boundary, through)

    def _rejoined_question(self, end_ms):
        return turn_completion.rejoined_question(self, end_ms)

    def draft_only(self, end_ms, *, retry=False, renewed=False, previous_position=None):
        return preview_timing.draft_only(
            self, end_ms, retry=retry, renewed=renewed, previous_position=previous_position
        )

    def _retry_delay(self):
        return preview_timing.retry_delay(self)

    def _repeated_question(self, end_ms):
        """短い音の前後で同じ全文の問いを認識。末尾だけの一致は使わない。"""
        return preview_timing.repeated_question(self, end_ms)

    def _can_handoff(self, end_ms, draft=None):
        return turn_completion.can_handoff(self, end_ms, draft)

    def _decoded_stop(self, end_ms, voiced):
        return turn_completion.decoded_stop(self, end_ms, voiced)

    def end_reason(self, end_ms, *, draft=None):
        if self.last_loud_ms and silence.topic_intro_pending(self, end_ms - self.last_loud_ms):
            return None
        # Short requests are frequently followed by a correction after a breath.
        # STT can already finish in parallel; do not hand the floor over yet.
        if self.short_split and self.last_loud_ms and end_ms - self.last_loud_ms < 1050:
            return None
        if self.quiet_speech and self.quiet_speech.waiting(end_ms):
            return None
        ready = (self.owner_pause or self.owner_resume or self.flow is not None) and self._snapshot_ready(
            end_ms, report=True
        )
        if self._answered_pause(end_ms, draft) or self._generated_close(end_ms, draft, ready):
            self.handoff_ms = end_ms - self.last_loud_ms
            return 'owner_silence'
        if (
            self._pause_handoff(end_ms, draft)
            or (ready and silence.complete_handoff(self, end_ms, draft))
        ) and not (
            draft and draft.checking_reference(self.interim, self.last_loud_ms, end_ms)
        ):
            self.handoff_ms = end_ms - self.last_loud_ms
            voice_trace.mark(
                'turn_handoff', self.last_loud_ms, self.handoff_ms, int(self.handoff_ms < 1600)
            )
            return 'owner_silence'
        if owner_handoff.can_finish(self, end_ms, draft, ready, utterance.finished_thought):
            self.handoff_ms = end_ms - self.last_loud_ms
            voice_trace.mark(
                'turn_handoff', self.last_loud_ms, self.handoff_ms, int(self.handoff_ms < 1600)
            )
            return 'owner_silence'
        # 本人用の全文判定が保留した場合、旧経路が「して」や疑問符だけを
        # 依頼と解釈して先に閉じない。新しい全文が来ればその場で再判定する。
        if self.owner_floor_ms and self.last_loud_ms and end_ms - self.last_loud_ms < self.owner_floor_ms:
            return None
        # 同じ全文を照合中に確定して developer_inputs の状態を先に変えると、
        # 送信直前の照合が失敗する。再発声・失効・送信済みなら保留しない。
        if (
            self.owner_pause
            and draft
            and self.last_loud_ms
            and self.snapshot_ms is not None
            and draft.checking_reference(self.interim, self.last_loud_ms, end_ms)
        ):
            return None
        if self.monitored and self._can_handoff(end_ms, draft):
            self.handoff_ms = end_ms - self.last_loud_ms
            return 'monitored_silence'
        # 上の経路で本人照合を待っている時は、その猶予を飛ばさない。
        # STTをここで区切っても、再生までは同じマイクで再発声を監視する。
        if (
            ready
            and self.owner_pause
            and self.owner_delay
            and end_ms - self.last_loud_ms >= self.owner_delay
            and not (draft and draft.checking_reference(self.interim, self.last_loud_ms, end_ms))
        ):
            self.handoff_ms = end_ms - self.last_loud_ms
            return 'owner_silence'
        # 再準備後に孤立音で案を捨てた場合も、別の全文認識で同じ問いと
        # 確かめられれば、1.6秒以上の無音後に確定照合へ。旧音声は戻さない。
        if (
            not ready
            and self.owner_delay
            and self.last_loud_ms
            and end_ms - self.last_loud_ms >= max(1600, self.silence_ms, self.owner_delay)
            and draft
            and self._repeated_question(end_ms)
            and draft.restarted_for(self.interim)
        ):
            self.handoff_ms = end_ms - self.last_loud_ms
            return 'owner_silence'
        if (
            ready
            and self.owner_resume
            and self.monitored
            and not self.short_split
            and 320 <= self.last_loud_ms < 12000
            and self.longest_break_ms < 900
            and end_ms - self.last_loud_ms >= max(1050, self.longest_break_ms + 200)
            and utterance.resumed_focus(self.prefix, self.interim)
        ):
            self.handoff_ms = end_ms - self.last_loud_ms
            return 'owner_silence'
        if (
            ready
            and self.tail_delay
            and end_ms - self.last_loud_ms >= max(self.tail_delay, self.silence_ms)
            and (self.quiet_speech.last_impulse_ms or 0) <= self.snapshot_ms
            and self._settled_tail()
        ):
            self.handoff_ms = end_ms - self.last_loud_ms
            return 'owner_silence'
        if ready and self.extended_pause and end_ms - self.last_loud_ms >= max(1600, self.silence_ms):
            self.handoff_ms = end_ms - self.last_loud_ms
            return 'owner_silence'
        # 接頭辞を含めた文字数だけで3秒待たない。仮送信の可否は変えない。
        if (
            ready
            and self.owner_resume
            and self.monitored
            and not self.short_split
            and end_ms - self.last_loud_ms >= max(1600, self.silence_ms)
            and 320 <= self.last_loud_ms < 8000
            and self.longest_break_ms < 1300
            and len(self.interim) >= 40
            and self.interim.startswith(self.prefix)
            and utterance.resumed_statement(self.interim[len(self.prefix) :])
        ):
            self.handoff_ms = end_ms - self.last_loud_ms
            return 'owner_silence'
        if self._rejoined_question(end_ms) or self._buffered_close(end_ms, draft, ready):
            self.handoff_ms = end_ms - self.last_loud_ms
            return 'owner_silence'
        if self.client_vad and self.last_loud_ms and not self.has_text:
            # 文がない時も最初の数秒の後に長い息継ぎがあり得る。
            # 話し直した直後の短い訂正は、既に文脈があるので従来の幅を保つ。
            long_pause = self.last_loud_ms >= (8000 if self.prefix else 3000)
            if long_pause and self.owner_b3 and (self.owner_pause or self.owner_resume):
                pause = max(self.silence_ms, 2600)
            else:
                pause = max(3000 if long_pause else 1600, self.silence_ms)
            return 'local_silence' if end_ms - self.last_loud_ms >= pause else None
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
            thinking = utterance.THINKING.search(tail)
            incomplete = utterance.CONTINUING.search(tail)
            voiced_until = self.last_loud_ms or 0
            fresh = self.heard_until >= voiced_until - 100
            long_turn = voiced_until >= 8000 or len(self.interim) >= 40
            setup = incomplete and (voiced_until >= 800 or re.search(r'えっと|うーん|待って|あのー', tail))
            explicit = utterance.INVITE.search(tail)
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
                # 「ここまでにしよう」の後に補足が続くことがある。
                # 話題を閉じる表現だけで集音や認識を先に閉じない。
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
                # 文字起こし専用の接続はクラウドの発話終了イベントを返さない。
                # 端末VADと変化が止まった末尾の両方が揃ったときだけ発話権を渡す。
                if (
                    self.client_vad
                    and settled
                    and quiet >= 850
                    and self.quiet_speech.model
                    and self.quiet_speech.probability < 0.20
                    and not incomplete
                    and not thinking
                    and cue != 'wait'
                    and (fresh or self._decoded_stop(end_ms, voiced_until))
                ):
                    if self.prefix and self.interim.startswith(self.prefix):
                        if continuation_request(self.interim[len(self.prefix) :], stable=True):
                            return 'local_request_silence'
                    elif cue == 'feedback':
                        return 'local_feedback_silence'
                    elif (
                        self.incremental
                        and not self.prefix
                        and current
                        and self.pause.count
                        and long_turn
                        and self.quiet_speech.burst_start is None
                    ):
                        # 最後の短い有声音が pause を解除することがある。
                        # 端末VAD、継続中でない語尾、発声後の認識が揃った場合に限定。
                        if turn_cue(tail) == 'feedback':
                            return 'local_feedback_silence'
                        if local_question(tail):
                            return 'local_question_silence'
                # 短い問いにも端末VADと、実際の声の末尾を含む認識の両方が必要。
                # 依頼形の「かな」以外の考え中、取り下げや引用では待ち時間を縮めない。
                if (
                    self.incremental
                    and not self.prefix
                    and current
                    and settled
                    and self.pause.active
                    and self.pause.count
                    and not incomplete
                    and self.quiet_speech.model
                    and self.quiet_speech.probability < 0.20
                    and self.quiet_speech.burst_start is None
                    and cue != 'wait'
                    and quiet >= (1050 if thinking else 900)
                    and (local_invitation(tail) or (not thinking and local_question(tail)))
                ):
                    return 'local_question_silence'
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
                    waiting = thinking and re.search(r'待って|えー*っ?と|うーん', self.interim[-40:])
                    # 従来の3秒待ちだけを置き換える。短い発話へ長文用の待ちを足さない。
                    if not (long_turn or waiting or voiced_until >= 3000):
                        pause = max(pause, 1600)
                    elif self.owner_b3 and (self.owner_pause or self.owner_resume):
                        # 本人用はこの後も再発声を監視し、確定文と資料を再照合する。
                        # ここでは集音停止だけを決め、先行案の採否には使わない。
                        pause = max(pause, turn_completion.owner_tail_ms(
                            self, end_ms, tail, waiting=bool(waiting), thinking=bool(thinking),
                            incomplete=bool(incomplete),
                        ))
                    else:
                        pause = max(pause, 3000)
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
