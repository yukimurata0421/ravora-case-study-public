"""Keep tentative drafts and face cues separate from the accepted transcript."""

import time


class RecognitionPreview:
    """Hold the draft, pause state and expression belonging to one input."""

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
        # 手動時は入力側に endpoint を取り付けない。無音はSTTの区切りにだけ使う。
        self.energy = session.endpoint or endpoint_factory(
            800, japanese=True, adaptive=self.manual_preview, preview=session.s.voice_adaptive_preview
        )
        self.detector = self.energy if session.endpoint or self.manual_preview else None
        self.sent = 0
        self.stopped_at = None

    def prepare_draft(self, text, estimate):
        session = self.session
        lead = self.lead
        if lead.attempts > 1:
            self.draft = self.draft.renew()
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
        early = self.early
        energy = self.energy
        # 続きの依頼が完結した時点で新たに途中判定を始めると、同じ文で
        # 確定判定と競合する。既に走っている判定には訂正を伝え続ける。
        return energy.prefix and not early.partial_started and (session.audio_end or energy.resumed_request)

    def react_to_pause(self, message):
        early = self.early
        energy = self.energy
        # 話し直しでは、前半の確定文字数を足している。取り消した発話だけで
        # 表情を再判定すると、後から届いた表情が新しい案の文脈を変えてしまう。
        if energy.prefix and (self.defer_reaction() or message.get('final_chars', 0) <= len(energy.prefix)):
            return
        early.offer_pause(message)

    def consider(self, update=False):
        session = self.session
        lead = self.lead
        early = self.early
        energy = self.energy
        if not lead or not session.input_current(self.key):
            return
        if session.monitor and session.monitor.continuation:
            return
        if energy.pause:
            lead.checkpoint(energy.pause, self.sent, self.react_to_pause)
        if not self.draft:
            return
        if lead.metrics.get('draft_result') == 'voice_resumed' and not self.draft.discarded:
            if session.listening_face:
                session.listening_face.withdraw()
            self.draft.discard()
        after = 0 if self.stopped_at is None else (time.monotonic() - self.stopped_at) * 1000
        hint = early.delivery.get('partial') if session.s.voice_classify_delivery else None
        lead.offer(
            self.sent,
            self.sent - (energy.last_loud_ms or self.sent) + after,
            self.stopped_at is not None,
            hint,
            self.prepare_draft,
            update=update,
            pause=energy.pause,
            continuation=not session.audio_end and energy.resumed_request,
        )
        if (
            session.s.voice_adaptive_preview
            and self.local_overlap
            and lead.binding
            and not self.draft.discarded
            and not self.draft.audio_allowed.is_set()
            and not (self.split and self.split.resumed)
            and energy.can_prepare_voice(self.sent, lead.binding[0])
        ):
            self.draft.prime_pause(lead.binding[0])
