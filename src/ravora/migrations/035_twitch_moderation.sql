CREATE INDEX comment_twitch_viewer_received
    ON comment_inbox(stream_id, viewer, received) WHERE source='twitch';

CREATE TABLE twitch_moderation_incidents (
    id TEXT PRIMARY KEY,
    channel TEXT NOT NULL,
    viewer TEXT NOT NULL,
    session TEXT NOT NULL,
    opened REAL NOT NULL,
    mute_until REAL,
    state TEXT NOT NULL CHECK(state IN
        ('observing','ready','claimed','quota','expired','reviewed','failed','dismissed','approved')),
    claimed_at REAL,
    verdict TEXT CHECK(verdict IN ('conversation','spam','uncertain')),
    category TEXT,
    request_state TEXT,
    code TEXT,
    model TEXT,
    budget_month TEXT,
    reserved_microusd INTEGER,
    input_tokens INTEGER,
    output_tokens INTEGER,
    total_tokens INTEGER,
    finished REAL
);
CREATE INDEX twitch_moderation_viewer_time
    ON twitch_moderation_incidents(channel, viewer, opened DESC);
CREATE INDEX twitch_moderation_claimed
    ON twitch_moderation_incidents(claimed_at) WHERE claimed_at IS NOT NULL;
CREATE INDEX twitch_moderation_ready
    ON twitch_moderation_incidents(session, opened) WHERE state='ready';

CREATE TABLE twitch_moderation_blocks (
    channel TEXT NOT NULL,
    viewer TEXT NOT NULL,
    incident TEXT NOT NULL REFERENCES twitch_moderation_incidents(id),
    blocked_at REAL NOT NULL,
    PRIMARY KEY(channel, viewer)
);
CREATE INDEX twitch_moderation_budget_month
    ON twitch_moderation_incidents(budget_month) WHERE budget_month IS NOT NULL;
