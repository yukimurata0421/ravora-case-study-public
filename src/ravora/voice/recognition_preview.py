"""途中認識の発話時刻、反応、先行生成と取り消しの判定。入力の確定処理とは独立して扱う。"""

import time

from ravora import owner_handoff, voice_trace
from ravora.voice import silence as silence_rules, utterance
from ravora.voice.intent import asks_for_reply, turn_cue
from ravora.voice_clauses import local_invitation, local_question, local_withdrawal


class RecognitionPreview:
    """一つの音声入力に対応する途中認識と下書き。発話再開時は最新の案だけを保持する。"""

    def __init__(self, session, key, input_id, language, *, early, lead, draft, endpoint_factory):
        self.session = session
        self.key = key
        self.input_id = input_id
        self.early = early
        self.lead = lead
        self.draft = draft
        self.split = None
        self.local_overlap = bool(
            session.s.voice_local_overlap and draft and session.local_speech(language) is not None
        )
        self.manual_preview = bool(
            self.local_overlap and session.s.voice_cohost_preview and session.end_mode == 'manual'
        )
        # 手動時の検出結果は区切りの先読みだけに使い、停止の判断は入力側に残す。
        manual_nano = self.manual_preview and session.pause_snapshots
        self.energy = session.endpoint or endpoint_factory(
            800,
            japanese=True,
            adaptive=self.manual_preview,
            preview=session.s.voice_adaptive_preview,
            client_vad=manual_nano,
            incremental=manual_nano,
        )
        self.detector = self.energy if session.endpoint or self.manual_preview else None
        self.sent = 0
        self.stopped_at = None
        # Nanoの暫定文は表示・終話・確定文と独立。入力をまたいで保持しない。
        self.window_preview = None
        self.early_request = bool(
            self.local_overlap
            and getattr(session.luna, 'early_dispatch', False)
            and session.endpoint
            and (self.energy.monitored or self.energy.owner_pause)
            and self.energy.incremental
            and not session.prefix
            and getattr(session.store, 'console_allowance', None)
        )
        self.private_draft = bool(
            self.local_overlap
            and session.session_memory
            and session.endpoint
            and (self.energy.owner_pause or self.energy.owner_resume)
        )
        if self.private_draft and self.energy.owner_b3:
            # Dell 本人用のスピーカーでも、再生直前まで再発声を監視する。
            self.energy.watch_before_playback = bool(
                self.early_request and session.s.voice_resume and session.pause_snapshots
                and not self.energy.monitored and language == 'ja-JP'
            )
        if self.private_draft and session.pause_snapshots:
            # 追加の仮案は新しい発話の後の無音に限る。送信可否と予算は別に照合する。
            lead.silence_limit = lead.max_drafts + session.max_input_seconds * 1000 // 500
        self.held_sound = None
        self.offered_snapshot = None
        self.independent_reaction = bool(
            session.pause_snapshots
            and session.session_memory
            and session.endpoint
            and self.energy.owner_pause
            and early
        )
        self.reaction_snapshot = None

    def prepare_draft(self, text, estimate):
        session = self.session
        lead = self.lead
        if lead.attempts > 1:
            self.draft = self.draft.renew()
            self.draft.restarted = lead.prepare_only and self.draft.previous.can_restart(text)
            # この時点でローカル合成の準備を記録する場合も、次の案の番号にする。
            self.draft.trace_number = voice_trace.branch()
        session.active_draft = self.draft
        if session.listening_face:
            session.listening_face.preparing_reply(text)
        if not session.listening_face or session.listening_face.mode != 'preview':
            return self.draft.prepare(text, estimate, classify=session.s.voice_classify_delivery)

        async def show_checked_expression(active):
            candidate = await active.prepare(text, estimate, classify=session.s.voice_classify_delivery)
            face = session.listening_face
            # 本文の閉じ引用符ではまだ早い。構造と発話の検査がすべて済んだ一案に限る。
            if (
                face
                and candidate is self.draft
                and candidate is not None
                and candidate.valid
                and candidate.current()
                and lead.binding
                and lead.binding[0] == text
                and session.token is None
                and not candidate.speech.reply.corrected
            ):
                face.preview(text, candidate.speech.final.expression)
            return candidate

        return show_checked_expression(self.draft)

    def defer_reaction(self):
        session = self.session
        energy = self.energy
        # 続きの依頼が完結した時点で新たに途中判定を始めると、同じ文で
        # 確定判定と競合する。既に走っている判定には訂正を伝え続ける。
        return (
            energy.prefix
            and not self.early.partial_started
            and (session.audio_end or energy.resumed_request)
        )

    def react_to_pause(self, message):
        energy = self.energy
        # 話し直しでは、前半の確定文字数を足している。取り消した発話だけで
        # 表情を再判定すると、後から届いた表情が新しい案の文脈を変えてしまう。
        if energy.prefix and (self.defer_reaction() or message.get('final_chars', 0) <= len(energy.prefix)):
            return
        self.early.offer_pause(message)

    def ready_to_draft(self, through, *, owner_ready=False):
        session = self.session
        energy = self.energy
        lead = self.lead
        # 再生中の監視がない場合、60msの仮説だけでは発注しない。
        # 本人用の終話候補として検査済みの全文だけを追加で許可する。
        return (
            self.early_request
            and (energy.monitored or owner_ready)
            and not session.audio_end
            and self.stopped_at is None
            and not lead.attempts
            and not energy.prefix
            and energy.last_loud_ms
            and energy.last_loud_ms <= through <= self.sent
            and self.sent - energy.last_loud_ms >= energy.draft_floor_ms()
            and not (session.monitor and session.monitor.continuation)
            and energy.quiet_speech.model
            and not energy.quiet_speech.waiting(self.sent)
            and (owner_ready or energy.quiet_speech.probability < 0.20)
        )

    def offer_overlap(self, quiet):
        session = self.session
        energy = self.energy
        lead = self.lead
        if self.window_preview is None:
            return
        position, words, anchor = self.window_preview
        if (
            session.audio_end
            or self.stopped_at is not None
            or lead.attempts
            or energy.prefix
            or not energy.last_loud_ms
            or energy.last_loud_ms > position
            or not 0 <= self.sent - position <= 320
        ):
            self.window_preview = None
            return
        # 端末内の先読みは全文の照合やVADの減衰を待たない。短窓だけでは
        # 外部に渡さず、後で同じ入力・話者・発話全文を照合する。
        local_read = bool(self.private_draft and self.early_request and quiet >= 20)
        quiet_ready = (
            quiet >= 40
            and not energy.quiet_speech.waiting(self.sent)
            and energy.quiet_speech.model
            and energy.quiet_speech.probability < 0.20
        )
        if (
            (local_read or quiet_ready)
            and not self.draft.preview
            and lead.metrics.get('overlap_lookup_ms') != position
        ):
            lead.metrics['overlap_lookup_ms'] = position
            self.draft.prefetch_reference(words, position, documents_only=not anchor and not local_read)
            if self.draft.preview:
                lead.metrics['overlap_lookup'] = True
        if not quiet_ready:
            return
        if not anchor:
            self.window_preview = None
        elif self.ready_to_draft(position) or (energy.pause.active and quiet >= energy.pause.minimum_ms):
            self.window_preview = None
            lead.preview(
                words,
                self.sent,
                quiet,
                self.prepare_draft,
                energy.pause,
                anchor=anchor,
                early=bool(self.ready_to_draft(position) and not energy.pause.active),
            )

    def resolve_sound(self, text):
        session = self.session
        lead = self.lead
        if self.held_sound is None:
            return
        through, original = self.held_sound
        self.held_sound = None
        if text == original:
            return
        # 音量だけでは分からなかった短い訂正も、全文が変われば必ず撤回する。
        lead.resumed()
        if self.offered_snapshot is not None:
            voice_trace.mark('turn_cancel', through, 1)
            self.offered_snapshot = None
        if not self.draft.discarded:
            if session.listening_face:
                session.listening_face.withdraw()
            self.draft.discard()
        self.early.withdraw_partial()

    def prepare_at_pause(self, quiet, *, retry=False, silence=False, full_quiet=False):
        session = self.session
        energy = self.energy
        lead = self.lead
        # 送信した仮案を話の続きで取り消した後に、短い息継ぎごとに
        # 新たな要求を送らない。確定入力の処理と最初の先読みは待たせない。
        if energy.watch_before_playback and self.draft.discarded and (retry or lead.attempts >= 3):
            if quiet < (500 if self.draft.total_requests >= 2 else 360):
                return
        # 送信直前に初案を取り消した場合にも、発話再開後の新しい全文を評価する。
        renewed = (
            not retry
            and lead.attempts >= 1
            and self.draft.discarded
            and lead.metrics.get('draft_result') == 'voice_resumed'
            and lead.draft_through is not None
            and (energy.last_loud_ms or 0) > lead.draft_through
        )
        # まだ送っていない初案が接続待ちなら、同じ待ち列に最後の枠を積まない。
        # 初案が送信済みなら、受信中でも予備接続から新しい全文を送れる。
        if renewed and silence and session.luna.lock.locked() and not lead.draft.done():
            return
        if (
            session.audio_end
            or self.stopped_at is not None
            or not lead.latest
            or lead.binding
            or not lead.can_preview(energy.last_loud_ms if silence else None)
            or energy.snapshot_ms is None
            or energy.snapshot_ms != lead.latest.get('snapshot_until_ms')
            or energy.interim != lead.latest['text'].strip()
            or energy.quiet_speech.waiting(session.audio_size / 32)
            or not (
                silence
                or energy.draft_only(
                    self.sent, retry=retry, renewed=renewed, previous_position=lead.draft_through
                )
            )
        ):
            return
        words = ' '.join(energy.interim.split())
        if retry and not (
            lead.attempts >= 1
            and lead.draft_through is not None
            and energy.last_loud_ms > lead.draft_through
            and self.draft.can_restart(words)
        ):
            return
        brief_question = bool(
            energy.monitored
            and energy.owner_pause
            and not energy.prefix
            and quiet >= 300
            and utterance.SHORT_WHY.fullmatch(words)
        )
        short_request = bool(silence and full_quiet and silence_rules.short_request(energy, quiet))
        # 送信前に失効した案は、追加の声まで含む全文で再検査する。
        # 通常枠を使い切った場合は can_preview が許した別の無音区間で、
        # 既に準備が終了し、どの案でも要求を送っていないことが必要。
        fresh_candidate = bool(
            renewed and silence and energy.owner_b3 and energy.watch_before_playback
            and not self.draft.total_requests
            and (lead.attempts < lead.max_drafts or (lead.draft and lead.draft.done()))
            and energy.last_loud_ms - lead.draft_through >= 360
            and quiet >= 500 and energy.private_candidate(self.sent)
        )
        reaction = bool(silence and full_quiet and owner_handoff.can_prepare(energy, quiet, words))
        lead.preview(
            words,
            self.sent,
            quiet,
            self.prepare_draft,
            energy.pause,
            early=True,
            snapshot=True,
            owner_full=reaction or brief_question or short_request or energy.work_question_ready(self.sent),
            boundary=reaction or brief_question or short_request or fresh_candidate,
            concluded_example=energy._example_conclusion(),
            prefix=energy.prefix,
            prepare_only=True,
            silence=silence,
            full_quiet=full_quiet,
            rearm=bool(energy.owner_b3 and (retry or renewed)),
            short_pause=bool(silence and energy.dispatch_delay() == 360),
            completed_example=energy._completed_example(),
            revision=bool(
                energy.monitored
                and (utterance.complete_revision(words) or utterance.resumed_focus(energy.prefix, words))
            ),
        )
        if lead.binding and lead.prepare_only:
            energy.mark_candidate(self.sent, draft_only=True)
            if retry:
                lead.metrics['draft_restarted'] = True
            if silence:
                voice_trace.mark(
                    'silence_dispatch', energy.last_loud_ms, energy.snapshot_ms, quiet, branch=lead.attempts
                )
            if silence or retry or renewed:
                # 新しい案で資料・履歴・送信許可を取り直す。表情判定の枠は増やさない。
                lead.metrics.pop('draft_skipped', None)
                self.draft.prime_pause(words)
            if retry or renewed:
                self.offered_snapshot = lead.latest
            elif not energy.prefix and self.offered_snapshot is not lead.latest:
                self.offered_snapshot = lead.latest
                self.early.offer_candidate(lead.latest)

    async def consider(self, update=False):
        session = self.session
        energy = self.energy
        lead = self.lead
        if not lead or not session.input_current(self.key):
            return
        if session.monitor and session.monitor.continuation:
            return
        if self.held_sound:
            # 同文の新しい途中認識が来ても、判断の起点は最初の案の末尾。
            if energy.quiet_speech.ambiguous_after(self.held_sound[0]):
                return
            self.resolve_sound(None)
            lead.latest = None
        withdraw = False
        if (
            lead.latest
            and 'snapshot_until_ms' in lead.latest
            and (energy.last_loud_ms or 0) > lead.latest['snapshot_until_ms']
        ):
            # 送信済みの案だけを非公開で保持。発声が続けば次のフレームで
            # 通常どおり失効し、別の全文が来れば下の照合で作り直す。
            if (
                self.private_draft
                and session.pause_snapshots
                and self.draft
                and self.draft.requests
                and lead.binding
                and energy._hold_after_sound(lead.latest['snapshot_until_ms'])
            ):
                self.held_sound = lead.latest['snapshot_until_ms'], lead.latest['text']
                return
            self.held_sound = None
            # 再発声時点で全文の仮案を失効させる。次の文字が出るまで待たない。
            lead.resumed()
            if self.offered_snapshot is not None:
                voice_trace.mark('turn_cancel', self.offered_snapshot['snapshot_until_ms'], 1)
                self.offered_snapshot = None
            lead.latest = None
            withdraw = self.early.withdraw_partial()
        if energy.pause:
            lead.checkpoint(energy.pause, self.sent, self.react_to_pause)
        # 画面への通知待ちの間に古い案が送信されないよう、先に失効させる。
        if self.draft and lead.metrics.get('draft_result') == 'voice_resumed' and not self.draft.discarded:
            if session.listening_face:
                session.listening_face.withdraw()
            self.draft.discard()
        if withdraw:
            await session.send(
                {'kind': 'listen_signal', 'cue': 'revise', 'input_id': self.input_id, 'at_ms': self.sent}
            )
            if not session.input_current(self.key):
                return
        # 既存の途中枠を共用。入力終了・再発声時の失効と確定枠を維持する。
        if (
            self.independent_reaction
            and not session.audio_end
            and self.stopped_at is None
            and not self.early.partial_started
            and lead.latest is not self.reaction_snapshot
            and energy.reaction_candidate(self.sent, lead.latest)
        ):
            self.reaction_snapshot = lead.latest
            self.early.offer_candidate(self.reaction_snapshot)
        if not self.draft:
            return
        # 無音からの先読みと通常の提案が分岐する前で、宣言だけの間は両方を保留する。
        # 既に再発声で無効になった案の取り消しは上で完了させる。
        if (self.private_draft and not session.audio_end and self.stopped_at is None
                and energy.last_loud_ms
                and silence_rules.topic_intro_pending(energy, self.sent - energy.last_loud_ms)):
            return
        # 音声パケットと全文更新のどちらでも判定。録音の終話条件・語尾の
        # 推定・直前の息継ぎ幅を待たず、同じ入力の生成処理に直接渡す。
        if (
            self.private_draft
            and session.pause_snapshots
            and not session.audio_end
            and self.stopped_at is None
            and not lead.binding
            and lead.can_preview(energy.last_loud_ms)
            and lead.latest
            and not lead.latest.get('segment_final')
            and (
                (full_quiet := energy.snapshot_dispatch_due(self.sent))
                or energy.silence_dispatch_due(self.sent)
            )
            and (not self.draft.total_requests or self.draft.discarded)
        ):
            self.prepare_at_pause(
                self.sent - energy.last_loud_ms,
                retry=bool(self.draft.total_requests),
                silence=True,
                full_quiet=full_quiet,
            )
            if lead.binding:
                return
        if (
            self.private_draft
            and session.pause_snapshots
            and session.audio_end
            and self.stopped_at is not None
            and not lead.binding
            and lead.latest
            and lead.latest.get('segment_final')
        ):
            # Nano の入力終了後の確定文は直後に respond が受け付ける。
            # 新しい仮案は作らず、既存案の照合と確定要求を通常経路に残す。
            return
        if (
            self.private_draft
            and self.draft.total_requests
            and (self.draft.discarded or session.audio_end or self.stopped_at is not None)
        ):
            # 最初のやり直しには従来の早い条件も使う。以降は上の無音条件で扱う。
            if self.draft.discarded and self.draft.total_requests == 1 and session.pause_snapshots:
                self.prepare_at_pause(self.sent - (energy.last_loud_ms or self.sent), retry=True)
            return
        after = 0 if self.stopped_at is None else (time.monotonic() - self.stopped_at) * 1000
        hint = self.early.delivery.get('partial') if session.s.voice_classify_delivery else None
        quiet = self.sent - (energy.last_loud_ms or self.sent) + after
        if energy.incremental and energy.last_loud_ms:
            self.draft.invalidate_preview(energy.last_loud_ms)
        # 追加部分が質問にならない場合は仮案だけ。通常の確定・再生条件は動かさない。
        resumed_only = (
            energy.incremental
            and energy.prefix
            and not energy.resumed_request
            and self.stopped_at is None
            and not session.audio_end
        )
        if resumed_only and not (self.private_draft and energy.draft_only(self.sent)):
            return
        opening = (
            self.private_draft
            and not lead.attempts
            and self.stopped_at is None
            and not session.audio_end
            and energy.hold_opening(quiet)
        )
        if (
            self.private_draft
            and not energy.prefix
            and (
                utterance.thinking_only(energy.interim)
                or (
                    utterance.opening_only(energy.interim)
                    and (
                        quiet < max(520, energy.draft_floor_ms())
                        or not utterance.brief_agreement(energy.interim)
                    )
                )
            )
        ):
            return
        if self.window_preview is not None and not resumed_only and not opening:
            self.offer_overlap(quiet)
        # 本人用の同じ全文候補から参照と表情判定を並行開始。DBから取得した
        # 本文は、本人入力と資料の照合が終わるまで仮案にも途中判定にも渡さない。
        owner_ready = bool(
            self.early_request
            and lead.latest
            and not session.audio_end
            and self.stopped_at is None
            and (
                energy.owner_proposal(self.sent)
                or (self.private_draft and not lead.attempts and energy.private_candidate(self.sent))
            )
            and not energy.quiet_speech.waiting(session.audio_size / 32)
            and energy.snapshot_ms == lead.latest.get('snapshot_until_ms')
            and energy.interim == lead.latest['text'].strip()
        )
        if (
            not session.audio_end
            and self.offered_snapshot is not None
            and self.offered_snapshot is not lead.latest
        ):
            voice_trace.mark('turn_cancel', self.offered_snapshot['snapshot_until_ms'], 2)
            self.offered_snapshot = None
        if owner_ready and self.offered_snapshot is None:
            self.offered_snapshot = lead.latest
            energy.mark_candidate(self.sent)
            self.draft.prefetch_reference(' '.join(energy.interim.split()), energy.snapshot_ms)
            self.early.offer_candidate(lead.latest)
        if opening:
            return
        # Nanoの全文再照合・Nemotronの復号済み部分だけを候補にする。
        # 検索、送信前の権限・予算、確定後の照合と再生許可は従来どおり。
        if self.early_request and lead.latest and not lead.draft:
            snapshot = lead.latest.get('snapshot_until_ms')
            through = snapshot if snapshot is not None else energy.word_ms
            if (
                through
                and self.ready_to_draft(through, owner_ready=owner_ready)
                and not lead.latest.get('segment_final')
                and (snapshot is not None or energy.repeated_end or energy.stable)
            ):
                words = ' '.join(lead.latest['text'].split())
                if energy.interim == lead.latest['text'].strip():
                    lead.preview(
                        words,
                        self.sent,
                        quiet,
                        self.prepare_draft,
                        energy.pause,
                        early=True,
                        snapshot=snapshot is not None,
                        owner_full=bool(self.private_draft and owner_ready),
                        revision=bool(
                            self.private_draft and owner_ready and utterance.complete_revision(words)
                        ),
                        boundary=owner_ready or utterance.reply_boundary(words, dialects=energy.dialects),
                    )
        if self.private_draft and not self.draft.total_requests:
            self.prepare_at_pause(quiet)
            if (
                self.draft.discarded
                and session.pause_snapshots
                and energy.monitored
                and energy.owner_pause
                and not session.audio_end
                and self.stopped_at is None
                and lead.metrics.get('draft_result') == 'voice_resumed'
            ):
                # 旧来の依頼判定で、再準備専用の無音・全文条件を飛び越えない。
                return
        if resumed_only:
            if (
                session.s.voice_adaptive_preview
                and lead.binding
                and lead.prepare_only
                and not self.draft.discarded
                and not (self.split and self.split.resumed)
                and lead.binding[0] == ' '.join(energy.interim.split())
            ):
                self.draft.prime_pause(lead.binding[0])
            return
        preview_cue = False
        if (
            energy.incremental
            and lead.latest
            and not lead.draft
            and not session.audio_end
            and self.stopped_at is None
            and energy.pause.count
            and quiet >= 80
            and lead.position >= self.sent - quiet
            and (update or energy.monitored)
        ):
            text = ' '.join(lead.latest['text'].split())
            preview_cue = not lead.attempts and energy.preview_cue(self.sent, text)
            if preview_cue or (
                update
                and (
                    energy.resumed_request
                    or turn_cue(text) in ('request', 'feedback')
                    or asks_for_reply(text)
                    or utterance.INVITE.search(text)
                    or local_question(text, snapshot='snapshot_until_ms' in lead.latest)
                    or local_invitation(text)
                    or local_withdrawal(text)
                )
            ):
                self.draft.prefetch_reference(text, self.sent)
        # 訂正後の語尾や、根拠が必要で仮発注しなかった次の依頼。
        # 能動的な無音判断と、音声を準備できるほど安定した全文が揃った場合に限定。
        settled = (
            energy.incremental
            and not session.audio_end
            and self.stopped_at is None
            and 180 <= quiet < 320
            and lead.latest
            and self.draft.total_requests == 0
            and (energy.resumed_request or lead.metrics.get('draft_skipped') == 'reference_required')
            and bool(energy.quiet_speech.model)
            and energy.quiet_speech.probability < 0.20
            and energy.can_prepare_voice(self.sent, ' '.join(lead.latest['text'].split()))
        )
        if not (self.private_draft and self.draft.total_requests):
            lead.offer(
                self.sent,
                quiet,
                self.stopped_at is not None,
                hint,
                self.prepare_draft,
                update=update,
                pause=energy.pause,
                settled_pause=bool(settled),
                continuation=not session.audio_end and energy.resumed_request,
                preview_cue=preview_cue,
            )
        if (
            session.s.voice_adaptive_preview
            and self.local_overlap
            and lead.binding
            and not self.draft.discarded
            and not self.draft.audio_allowed.is_set()
            and not (self.split and self.split.resumed)
            and (
                energy.can_prepare_voice(self.sent, lead.binding[0])
                or (
                    self.private_draft
                    and energy.private_candidate(self.sent)
                    and lead.binding[0] == ' '.join(energy.interim.split())
                )
                or (
                    lead.prepare_only
                    and self.private_draft
                    and energy.draft_only(self.sent)
                    and lead.binding[0] == ' '.join(energy.interim.split())
                )
            )
        ):
            self.draft.prime_pause(lead.binding[0])
