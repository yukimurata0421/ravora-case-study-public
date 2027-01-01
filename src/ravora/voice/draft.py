"""発話ごとの先行検索、生成の開始と失効、確定テキストとの照合。"""

import asyncio
import re
import time

from ravora import owner_handoff, voice_trace
from ravora.host_delivery import compact, request_spelling, select
from ravora.voice.intent import (
    CLOSED,
    DIRECT,
    OPEN_TAIL,
    REQUEST,
    STOP_REQUEST,
    UNSETTLED_TAIL,
    asks_for_reply,
    completed_alternative,
    contextual_draft,
    named_work_question,
    resumed_conclusion,
    explained_example,
    turn_cue,
)
from ravora.voice_clauses import (
    local_invitation,
    local_question,
    local_withdrawal,
    statement_preview,
)


class VoiceLead:
    """入力限定の先読み。記憶本文を保存せず、確定時には通常の権限・関連性検査を通す。"""

    def __init__(self, lookup, *, quiet_ms=300, max_drafts=2, adaptive=False, incremental=False):
        self.lookup = lookup
        self.adaptive = adaptive
        self.incremental = incremental
        self.quiet_ms = quiet_ms
        self.max_drafts = max_drafts
        self.silence_limit = max_drafts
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
        self.prepare_only = False
        self.delivery = None
        self.checked = None

    def observe(self, message, position):
        if self.closed:
            return
        previous = self.latest
        self.latest = message
        self.position = position
        if position >= 5000:
            self._prefetch(message, position, previous=previous)

    def prefetch_block(self, text, position):
        """発声中の確定区間。終話判定や下書き用の最新の全文は更新しない。"""
        if self.closed or self.background or not self.incremental or len(compact(text)) < 8:
            return
        from ravora.developer_reference import held, source_block_reason

        if held(text) or source_block_reason(text):
            return
        self.metrics['lookup_from_block'] = True
        self._start_lookup(text, position)

    def _prefetch(self, message, position, *, previous=None):
        if self.background:
            return
        text = message['text']
        if not (message.get('segment_final') or (message.get('stability') or 0) >= 0.8):
            if self.incremental and 'snapshot_until_ms' in message:
                # Nanoの直近窓は前後とも書き換わる。前方の確定済み区間だけを検索する。
                from ravora.developer_reference import held, source_block_reason

                if held(text) or source_block_reason(text):
                    return
                self.prefetch_block(text[: message.get('final_chars', 0)], position)
                return
            elif self.incremental:
                # 配信者の言い直しの前半だけで検索しない。2回の出力で共通の
                # 接頭辞だけを端末内に渡す。final_chars と安定度は変更しない。
                if (
                    not previous
                    or not text.startswith(previous['text'])
                    or len(previous['text']) <= message.get('final_chars', 0)
                ):
                    return
                from ravora.developer_reference import held, source_block_reason

                if held(text) or source_block_reason(text):
                    return
                text = previous['text']
                self.metrics['lookup_from_partial'] = True
            else:
                text = text[: message.get('final_chars', 0)]
        if len(compact(text)) < 8:
            return
        self._start_lookup(text, position)

    def _start_lookup(self, text, position):
        self.prefix = text
        self.metrics['lookup_position_ms'] = position
        self.background = asyncio.create_task(self._lookup(text))

    def checkpoint(self, pause, position, reaction):
        """一区切りにつき新しい認識だけを照会し、発話再開前の仮案を失効させる。"""
        if self.closed or not pause:
            return
        if pause.count:
            self.metrics.update(
                phrase_pauses=pause.count, phrase_resumes=pause.resumed, first_phrase_ms=pause.first_ms
            )
        if (self.draft_pause is not None and pause.resumed >= self.draft_pause) or (
            self.draft_through is not None and pause.voice and pause.voice[-1][0] > self.draft_through
        ):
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
            self.metrics['lookup_ms'] = round((time.monotonic() - start) * 1000, 2)

    def candidates(self, text):
        if (
            self.closed
            or not self.background
            or not self.background.done()
            or self.background.cancelled()
            or not text.startswith(self.prefix)
        ):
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
            not self.binding or request_spelling(self.binding[0]) != request_spelling(text)
        )

    def can_preview(self, voice_ms=None):
        """通常の枠の先は、再発声で失効した案に続く新しい無音区間だけ。"""
        return self.attempts < self.max_drafts or (
            self.attempts < self.silence_limit
            and self.metrics.get('draft_result') == 'voice_resumed'
            and self.draft_through is not None
            and voice_ms is not None
            and voice_ms > self.draft_through
        )

    def _open_tail(self, text, position):
        # 句読点は逐次認識中に変わる。長い説明の範囲確認は疑問符があっても
        # 少し待ち、対象や依頼の仕方が明確になれば通常の無音条件で仮生成する。
        if self.incremental and self.adaptive and position >= 8000 and len(text) >= 40:
            if re.search(r'(?:どこ|どの辺|どのへん|どのあたり)まで[？?]$', text):
                return True
            if re.search(r'(?:を|だけ|詳しく|もう(?:一|1|いっ)(?:度|回|かい))聞かせて[。！!]?$', text):
                return False
        return bool(OPEN_TAIL.search(text))

    def preview(
        self,
        text,
        position,
        quiet_ms,
        prepare,
        pause,
        *,
        prefix='',
        anchor='',
        early=False,
        snapshot=False,
        boundary=False,
        prepare_only=False,
        owner_full=False,
        revision=False,
        completed_example=False,
        concluded_example=False,
        silence=False,
        short_pause=False,
        rearm=False,
        full_quiet=False,
    ):
        """語尾候補は仮生成専用。実際の認識と同じ扱いで保存しない。"""
        # 本人用の無音から直接送る場合も、全文の一致と安全確認は省略しない。
        wait = 360 if short_pause and self.attempts < self.max_drafts and not prefix else 500
        if full_quiet and silence:
            wait = 240 if prefix else 120
        if silence and not (
            prepare_only
            and quiet_ms >= wait
            and self.latest
            and self.latest.get('snapshot_until_ms') is not None
            and position - quiet_ms <= self.latest['snapshot_until_ms'] <= position
        ):
            return
        if prepare_only:
            if (
                not early
                or not snapshot
                or anchor
                or not self.latest
                or self.latest.get('segment_final')
                or self.binding
                or not self.can_preview(position - quiet_ms if silence else None)
                or quiet_ms < min(240, wait)
                or text != ' '.join(self.latest['text'].split())
                or (prefix and (not text.startswith(prefix) or len(text[len(prefix) :]) < 5))
            ):
                return
            # 置換先を含む全文を送る。短い言い直しも終止形・句点を待たない。
            if silence and text.count('じゃなくて') == 1:
                replacement = text.rpartition('じゃなくて')[2].strip(' 、,。！？!?…')
                revision = revision or bool(replacement and turn_cue(replacement) != 'wait')
        elif prefix or self.draft or position < 1200:
            return
        # 短い依頼や「何を待ってる？」の動詞用法は、本人用・発話末までの
        # 全文を照合できた場合だけ許可。単独の待機指示や資料の引用は除く。
        exact = bool(
            owner_full
            and early
            and snapshot
            and boundary
            and not (anchor or prefix)
            and self.latest
            and not self.latest.get('segment_final')
            and text == ' '.join(self.latest['text'].split())
        )
        why = (
            exact and prepare_only and quiet_ms >= 300 and bool(re.fullmatch('(?:なぜ|何で)[。?？]', text))
        )
        reaction = (exact and prepare_only and silence and full_quiet and quiet_ms >= 420
                    and owner_handoff.short_reaction(text))
        short = (
            exact
            and (len(text) == 4 or why or reaction)
            and quiet_ms >= 180
            and text.endswith(('。', '！', '？', '?'))
            and turn_cue(text) != 'wait'
        )
        if (
            self.closed
            or not (self.latest or anchor)
            or not self.incremental
            or not self.adaptive
            or not pause
            or not (short or 5 <= len(text) <= 1000)
        ):
            return
        # 短い言いさしで先行枠を消費しない。続きを含む全文が届いてから再判定する。
        if (prepare_only and early and snapshot and not prefix
                and re.fullmatch(r'(?:えー*っ?と|うーん|あのー?)[、, ]*(?:そこ|あれ|それ|ここ)(?:は|が|を)?[。…、, ]*', text)):
            return
        explained = silence and not prefix and not anchor and (
            explained_example(text) or (prepare_only and full_quiet and contextual_draft(text))
        )
        if (
            rearm
            and silence
            and prepare_only
            and early
            and snapshot
            and not prefix
            and self.attempts
            and self.metrics.get('draft_result') == 'voice_resumed'
            and self.draft_through is not None
            and position - quiet_ms > self.draft_through
            and quiet_ms >= (120 if full_quiet else 500)
            and resumed_conclusion(text)
        ):
            explained = True
        if (
            '待って' in text
            and early
            and not explained
            and not (exact and re.fullmatch(r'(?:何|なに|誰|だれ)を待ってい?る(?:の|と思う)?[?？]', text))
        ):
            return
        # 通常の区切りより早い処理は仮案だけ。呼出側が発声範囲と小声を検査済み。
        if early:
            if (
                quiet_ms < 60
                or (self.attempts and not prepare_only)
                or self.max_drafts < 1
                or re.search(r'(?:訂正|言い直|引用|例文|台詞|セリフ|独り言)', text)
                or (
                    re.search(r'[「」『』“”"]', text)
                    and not (
                        prepare_only
                        and owner_full
                        and not prefix
                        and quiet_ms >= 420
                        and named_work_question(text)
                    )
                )
                or (
                    'それとも' in text
                    and not (
                        prepare_only and not prefix
                        and ((self.attempts >= 1 and completed_alternative(text)) or (full_quiet and explained))
                    )
                )
                or ('じゃなくて' in text and not (revision and snapshot and (exact or prepare_only)))
                or (
                    '例えば' in text
                    and not explained
                    and not (
                        snapshot
                        and not prefix
                        and not anchor
                        and (
                            (boundary and text.endswith(('。', '？', '?', '！', '!')))
                            or (prepare_only and concluded_example and text.endswith('。'))
                            or (prepare_only and completed_example and text.endswith(('よね', 'よね。')))
                        )
                    )
                )
                or STOP_REQUEST.search(text.rstrip('。？！!? '))
            ):
                return
        elif not pause.active or not pause.count or quiet_ms < pause.minimum_ms:
            return
        # 重複照合済みの仮説は、最後の全文認識を含んだまま2窓で語尾が一致したもの。
        if anchor and (
            STOP_REQUEST.search(text.rstrip('。？！!? '))
            or '待って' in text
            or re.search(r'[「」『』“”"]', text)
        ):
            return
        # 無音経路では prepare_only の全文一致で既に空白を正規化している。
        heard = text if silence else (anchor or self.latest['text'])
        tail = text
        if (
            not text.startswith(heard)
            or len(text) - len(heard) > 10
            or (len(heard) < 4 and not (why or reaction))
            or turn_cue(tail) == 'wait'
            or (not silence and (self._open_tail(tail, position) or UNSETTLED_TAIL.search(tail)))
        ):
            return
        if not (
            prepare_only
            or DIRECT.search(text)
            or asks_for_reply(text)
            or turn_cue(text) == 'feedback'
            or local_question(text, snapshot=snapshot)
            or local_invitation(text)
            or (
                early
                and snapshot
                and (
                    boundary
                    or re.search(
                        r'(?:何|なに|どれ|どこ|いつ|どっち|どう)(?:だった|なの|ですか)[？?]$', tail
                    )
                )
            )
            or (
                early
                and snapshot
                and position < 8000
                and quiet_ms >= 180
                and (
                    statement_preview(text)
                    or re.search(
                        r'(?:(?:え|し|き|め|れ|べ|け)て(?:た|る)|ある|いる|ない|できる|った|れた)[？?]$',
                        tail,
                    )
                )
            )
        ):
            return
        from ravora.developer_reference import safe

        if not safe(text) or '住所' in text:
            return
        if early:
            self.metrics['early_request_ms'] = position
        self.metrics['overlap_draft' if anchor else 'snapshot_draft' if snapshot else 'tail_preview'] = True
        self._start(
            text,
            position,
            quiet_ms,
            False,
            None,
            prepare,
            pause,
            continuation=bool(prefix),
            prepare_only=prepare_only,
        )

    def offer(
        self,
        position,
        quiet_ms,
        stopped,
        delivery,
        prepare,
        *,
        update=False,
        pause=None,
        continuation=False,
        settled_pause=False,
        preview_cue=False,
    ):
        """有効な仮案は常に一つ。短い無音だけで発話を閉じたり再生したりしない。"""
        msg = self.latest
        paused = pause is not None and pause.active
        if self.closed or not msg:
            return
        text = ' '.join(msg['text'].split())
        if not self.replaceable(text):
            return
        # 端末内の音声判定と末尾の安定を再確認済みの区切り。取り消しや
        # 資料の検索で未発注の案だけに限る。終話・最終照合・合成の条件は変えない。
        checked_pause = (
            settled_pause
            and self.incremental
            and self.adaptive
            and not stopped
            and pause
            and pause.count
            and 180 <= quiet_ms < 320
            and self.position >= position - quiet_ms - 100
            and 120 <= position - self.position <= 400
            and not msg.get('segment_final')
            and 'snapshot_until_ms' not in msg
            and not re.search(r'待って|引用|例えば|例文|セリフ|台詞|[「」『』“”"]', text[-100:])
            and turn_cue(text) != 'wait'
            and not self._open_tail(text, position)
            and not UNSETTLED_TAIL.search(text)
        )
        if checked_pause and 5 <= len(compact(text)) <= 1000:
            tail = text.rstrip('。？！!?')
            withdrawal = (
                continuation
                and not self.attempts
                and STOP_REQUEST.search(tail)
                and tail.endswith(('よ', 'ね', 'か', 'ください'))
            )
            changed = (
                not continuation
                and paused
                and self.attempts == 1
                and self.binding is None
                and self.draft_through is not None
                and self.position > self.draft_through
                and self.metrics.get('draft_skipped') == 'reference_required'
                and (DIRECT.search(text) or asks_for_reply(text))
            )
            if withdrawal or changed:
                self.metrics['settled_pause_draft'] = True
                self._start(
                    text, position, quiet_ms, stopped, delivery, prepare, pause, continuation=continuation
                )
                return
        # 話し直しの「〜して」の直後には「くれる」「ほしくない」などが
        # 残る。中止の短い語末も、再発声や訂正が届く間だけ仮発注を待つ。
        if (
            self.incremental
            and self.adaptive
            and continuation
            and not stopped
            and not msg.get('segment_final')
            and 'snapshot_until_ms' not in msg
            and quiet_ms < 320
            and (UNSETTLED_TAIL.search(text) or STOP_REQUEST.search(text.rstrip('。？！!?')))
        ):
            return
        open_tail = self._open_tail(text, position)
        # 末尾の弱い一音に対する許容幅は通常の長い依頼と同じ100 ms以内。
        # 実音による末尾で、最初の区切りの依頼だけ。短窓や訂正・中止は含めない。
        settled_request = (
            self.incremental
            and self.adaptive
            and paused
            and not stopped
            and not continuation
            and not self.attempts
            and 'snapshot_until_ms' not in msg
            and len(text) >= 40
            and position >= 8000
            and quiet_ms >= 160
            and (DIRECT.search(text) or asks_for_reply(text))
            and not STOP_REQUEST.search(text.rstrip('。？！!?'))
        )
        # 追記型の認識では句点や発話終了イベントを待っても届かない。明確な
        # 依頼末が発声以降に届いたときだけ準備し、受け取りは別の判定で続ける。
        if (
            self.incremental
            and self.adaptive
            and not stopped
            and pause
            and pause.count
            and (not self.attempts or continuation)
            and position >= 1200
            and 5 <= len(compact(text)) <= 1000
            and self.position >= position - quiet_ms - (100 if settled_request else 0)
            and (self.draft_through is None or self.position > self.draft_through)
            and quiet_ms >= (pause.minimum_ms if paused else 200)
            and (update or position - self.position <= 320)
            and turn_cue(text) != 'wait'
            and not open_tail
            and not UNSETTLED_TAIL.search(text)
            and (
                continuation
                or preview_cue
                or DIRECT.search(text)
                or asks_for_reply(text)
                or turn_cue(text) == 'feedback'
                or local_question(text, snapshot='snapshot_until_ms' in msg)
                or local_invitation(text)
                or local_withdrawal(text)
                or (
                    not self.attempts
                    and paused
                    and quiet_ms >= 450
                    and position < 8000
                    and statement_preview(text)
                )
            )
        ):
            self.metrics['incremental_preview'] = True
            self._start(
                text, position, quiet_ms, stopped, delivery, prepare, pause, continuation=continuation
            )
            return
        # 弱い語尾に対する認識のずれは先行合成と同じく最大100 ms。
        # 一度区切った後、最後の有声音が短く次の区切りが立たない場合は200 ms待つ。
        if (
            self.adaptive
            and continuation
            and not stopped
            and pause
            and pause.count
            and quiet_ms >= (pause.minimum_ms if paused else 200)
            and self.position >= position - quiet_ms - 100
            and (self.draft_through is None or self.position > self.draft_through)
            and len(text) <= 1000
        ):
            self._start(text, position, quiet_ms, stopped, delivery, prepare, pause, continuation=True)
            return
        # 長い口述の途中の相づちで2回目の枠を使い切らない。
        if self.attempts and len(text) >= 100 and not stopped:
            # 弱い語末だけでは音声区間の長さが足りず pause が立たない場合がある。
            # 旧案を破棄した後に届いた明確な依頼・指摘なら通常の間で作り直せる。
            renewed = (
                self.adaptive
                and self.binding is None
                and self.draft_through is not None
                and self.position > self.draft_through
                and quiet_ms >= self.quiet_ms
                and (turn_cue(text) == 'feedback' or DIRECT.search(text) or asks_for_reply(text))
            )
            if (
                not (paused or renewed)
                or quiet_ms < 200
                or self.position < position - quiet_ms
                or open_tail
            ):
                return
        # A short, settled question can finish before the normal five-second
        # prefetch window. Keep the same final text, delivery and cancellation gates.
        short = position < 5000
        if short and (
            position < 1200
            or not paused
            or quiet_ms < 350
            or not (msg.get('segment_final') or (msg.get('stability') or 0) >= 0.8)
            or not (
                turn_cue(text) == 'request'
                or asks_for_reply(text)
                or DIRECT.search(text)
                or REQUEST.search(text)
            )
            or turn_cue(text) == 'wait'
        ):
            return
        if len(compact(text)) < (5 if short else 12) or position - self.position > 1800:
            return
        complete = msg.get('segment_final')
        request = REQUEST.search(text)
        age = position - self.position
        cue = turn_cue(text) if self.adaptive or (pause and pause.count) else ''
        if cue == 'wait':
            return
        invitation = DIRECT.search(text) or asks_for_reply(text)
        direct = invitation or cue == 'request'
        if not stopped:
            stable = complete or (msg.get('stability') or 0) >= 0.8
            # 長い説明の「どこまで」「聞いて」は依頼の途中でも現れる。
            # 明確な呼びかけだけ、最初の区切りで仮案を作れる。音声の確定は別。
            long_turn = position >= 8000 and len(text) >= 40
            # 「～して。」→「～してくれる？」「～してみて。」→「～してみても…」。
            # 部分認識の句点だけで枠を消費せず、語尾が伸びたらすぐ再評価する。
            if (
                self.adaptive
                and long_turn
                and not stable
                and UNSETTLED_TAIL.search(text)
                and quiet_ms < self.quiet_ms + 200
            ):
                return
            if long_turn and not direct and cue != 'feedback' and re.search(r'いいよ[。！!]?$', text):
                return
            if long_turn and not complete and open_tail and quiet_ms < self.quiet_ms + 200:
                return
            # 語末の弱い音が部分認識より一拍遅れることがある。文面の一致は確定時に必須。
            complete_tail = direct or request or cue == 'feedback'
            slack = 100 if long_turn and complete_tail else 0
            # 口述の終わりで語尾まで認識済みなら、最初の区切りで生成だけを始める。
            # 新しい部分認識で末尾が揺れただけでは、二つ目の枠は消費しない。
            # 「〜して。」は「〜してくれる？」に伸びる。安定度の低い途中認識では
            # 呼びかけと終止記号がそろい、末尾まで聞いた場合に限り100msから仮案を作る。
            explicit = invitation and text.endswith(('。', '？', '?', '！', '!'))
            adaptive = (
                self.adaptive
                and long_turn
                and len(text) >= 100
                and pause is not None
                and pause.voice
                and self.attempts == 0
                and direct
                and not open_tail
                and self.position >= position - quiet_ms
                and ((explicit and quiet_ms >= 100) or (stable and paused and quiet_ms >= 120))
                and (update or age <= 300)
            )
            ready = adaptive or (
                long_turn
                and len(text) >= 100
                and paused
                and complete_tail
                and self.attempts == 0
                and self.quiet_ms == 300
                and self.position >= position - quiet_ms
                and quiet_ms >= 200
                and (update or 70 <= age <= 300)
                and not open_tail
            )
            if (not ready and quiet_ms < self.quiet_ms - 40) or self.position < position - quiet_ms - slack:
                return
            aged = 70 <= age <= (650 if long_turn else 400) and quiet_ms >= self.quiet_ms
            closing = (
                update
                and age == 0
                and quiet_ms >= self.quiet_ms + (0 if paused and (direct or not long_turn) else 100)
            )
            if (
                long_turn
                and paused
                and complete_tail
                and not open_tail
                and quiet_ms >= 260
                and update
                and age == 0
            ):
                closing = True
            if not (
                ready
                or (request and stable)
                or (complete_tail and (aged or closing))
                or (stable and age >= 100 and direct)
            ):
                return
            if ready:
                self.metrics['first_pause_draft'] = True
            if adaptive:
                self.metrics['adaptive_pause_ms'] = round(quiet_ms)
        elif not (
            complete
            or (age <= 380 and (direct or CLOSED.search(text)))
            or (update and quiet_ms >= 270 and (msg.get('stability') or 0) >= 0.8)
        ):
            return
        self._start(text, position, quiet_ms, stopped, delivery, prepare, pause)

    def _start(
        self,
        text,
        position,
        quiet_ms,
        stopped,
        delivery,
        prepare,
        pause,
        *,
        continuation=False,
        prepare_only=False,
    ):
        estimate = select(text, delivery)
        if self.draft:
            # 条件がそろってから差し替える。認識の一時的な揺れだけで有効な案を捨てない。
            self.retired.append(self.draft)
            self.metrics.pop('draft_result', None)
        self.attempts += 1
        self.prepare_only = prepare_only
        if prepare_only:
            self.metrics['draft_while_listening'] = self.attempts
        self.binding = (text, estimate)
        self.draft_pause = pause.count if pause and pause.active and not stopped else None
        self.draft_through = position if self.adaptive and not stopped else None
        self.metrics.update(
            draft_attempts=self.attempts,
            draft_position_ms=position,
            draft_final_segment=bool(self.latest and self.latest.get('segment_final')),
            continuation_draft=continuation,
            draft_before_stop=not stopped,
            draft_quiet_ms=round(quiet_ms),
        )
        with voice_trace.bind(voice_trace.current(), self.attempts):
            voice_trace.mark('draft', position, round(quiet_ms, 1), int(stopped))
            self.draft = asyncio.create_task(prepare(text, estimate))

    def take(self, text, estimate, *, delivery_in_prompt=True):
        """発話を厳密に照合。表出推定を生成に使う経路ではその変更も失効扱い。"""
        if self.closed or not self.draft or not self.binding:
            return None
        original = self.binding
        self.binding = None
        same_words = request_spelling(original[0]) == request_spelling(text)
        changed = original[1] != estimate
        reason = (
            'transcript_changed'
            if not same_words
            else 'delivery_changed'
            if changed and delivery_in_prompt
            else 'matched'
        )
        if reason == 'matched' and changed:
            self.metrics['draft_delivery_updated'] = True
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
