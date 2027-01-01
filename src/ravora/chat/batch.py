"""削除通知で区切ったTwitch投稿の一括照会。再試行時は新しい単位でやり直す。"""

import json

from ravora import twitch_privacy


class TwitchBatch:
    """One transaction segment between deletions. Nothing here survives a retry."""

    def __init__(self, inbox, db, posts):
        self.inbox, self.db = inbox, db
        self.posts = posts
        self.preferences = (
            twitch_privacy.preferences_for(inbox.store, {c.viewer for _, c in posts})
            if inbox.scope == 'cloud'
            else {}
        )
        self.seen = None
        self.moderation = None
        self.rejected = []
        self.audit_changes = 0

    def prior(self, receipt):
        if self.seen is None:
            ids = json.dumps([c.receipt for _, c in self.posts])
            self.seen = dict(
                self.db.execute(
                    """SELECT s.id,i.reason FROM source_events s
                LEFT JOIN comment_inbox i ON i.receipt=s.id WHERE s.id IN (SELECT value FROM json_each(?))""",
                    (ids,),
                )
            )
        return (self.seen[receipt],) if receipt in self.seen else None

    def suppress(self, comment, received):
        if self.moderation is None:
            from ravora.twitch_moderation import ModerationBatch

            self.moderation = ModerationBatch(self.db, self.inbox.session, self.posts)
        return self.moderation.suppress(comment, received)

    def flush(self):
        if not self.rejected:
            return
        # Retain the original, ordered evidence and studio triggers without a
        # read or a pair of INSERT statements for every suppressed message.
        before = self.db.total_changes
        values = ','.join('(?,?,?,?,?,?,?,?,?,?,?,?,?,?)' for _ in self.rejected)
        params = [value for _, _, row in self.rejected for value in row]
        self.db.execute(f'INSERT INTO comment_inbox VALUES {values}', params)
        self.inbox.store.record_sources(self.db, [(t, c) for t, c, _ in self.rejected])
        self.rejected.clear()
        self.audit_changes += self.db.total_changes - before
