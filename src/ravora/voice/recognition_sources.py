"""本人用音声入力ごとに、会話・百科事典・記事の先読みを管理する。"""

import asyncio
from ravora.developer_identity import viewer_key


class RecognitionSources:
    def __init__(self, preview):
        self.preview = preview
        session, lead, key = preview.session, preview.lead, preview.key
        self.wiki = None
        if (
            lead
            and session.pause_snapshots
            and session.session_memory
            and (not session.prefix or getattr(session.luna, 'owner_trial', None) == 'B3')
            and getattr(session.store, 'owner_nano_local', False)
            and getattr(session.store, 'wiki_socket', None)
            and session.store.console_owner == viewer_key('developer', session.s.developer_id)
        ):
            from ravora import jawiki

            self.wiki = jawiki.start(
                session.store.wiki_socket, lambda: session.input_current(key), lead.metrics
            )
        self.dialogue = None
        if (
            lead
            and session.pause_snapshots
            and not session.mock
            and session.s.memory_enabled
            and session.s.context_enabled
            and getattr(session.store, 'owner_vector_encoder', None) is not None
            and getattr(session.store, 'console_allowance', None)
            and not session.prefix
            and session.store.console_owner == viewer_key('developer', session.s.developer_id)
        ):
            from ravora import owner_preview

            self.dialogue = owner_preview.start(
                session.store,
                key,
                session.inbox.session,
                session.s.developer_id,
                lambda: session.input_current(key),
                lead.metrics,
            )

        self.documents = (
            getattr(session.store, 'empty_documents', None)
            if preview.private_draft
            and preview.energy.owner_b3
            and session.pause_snapshots
            and session.session_memory
            and getattr(session.store, 'console_owner', None)
            == viewer_key('developer', session.s.developer_id)
            else None
        )
        self.warm = None

    def observe(self, text, through, *, full=False):
        for source in (self.wiki, self.dialogue):
            if source:
                source.observe(text, through, self.preview.sent, full=full)

    def advance(self, duration_ms):
        sent = self.preview.sent
        if self.documents and not self.preview.session.audio_end and sent >= 600:
            if self.warm is None or (self.warm.done() and sent % 6000 < duration_ms):
                self.warm = asyncio.create_task(self._prime_articles())

    async def _prime_articles(self):
        session, lead = self.preview.session, self.preview.lead

        def active():
            return session.input_current(self.preview.key) and not session.audio_end

        try:
            ready = await asyncio.to_thread(
                self.documents.prime, session.store, session.inbox.session, active
            )
            lead.metrics['article_terms_ready'] = bool(ready)
        except Exception:
            # 先読みが失敗したら、送信前の通常の検索に任せる。
            lead.metrics['article_terms_ready'] = False

    async def close(self):
        # 会話と百科事典は入力を囲む bind で閉じる。ここでは自分が開始した準備だけを回収する。
        if self.warm and not self.warm.done():
            self.warm.cancel()
            await asyncio.gather(self.warm, return_exceptions=True)
