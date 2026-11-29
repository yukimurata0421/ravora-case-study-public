-- Evidence of Ray's own public tastes. Keep only controlled subjects, never viewer wording.
CREATE TABLE ray_spoken_tastes (
    turn_id TEXT PRIMARY KEY REFERENCES conversation_turns(turn_id) ON DELETE CASCADE,
    source_id TEXT NOT NULL REFERENCES source_events(id) ON DELETE CASCADE,
    scope TEXT NOT NULL,
    subject TEXT NOT NULL,
    alternative TEXT NOT NULL DEFAULT '',
    stance TEXT NOT NULL CHECK(stance IN ('like','dislike','prefer')),
    spoken_at REAL NOT NULL,
    expires_at REAL NOT NULL
);
CREATE INDEX ray_taste_recent ON ray_spoken_tastes(scope,spoken_at DESC);
CREATE INDEX ray_taste_subject ON ray_spoken_tastes(scope,subject,spoken_at DESC);
CREATE INDEX ray_taste_alternative ON ray_spoken_tastes(scope,alternative,spoken_at DESC);
CREATE INDEX ray_taste_source ON ray_spoken_tastes(source_id);
CREATE INDEX ray_taste_expiry ON ray_spoken_tastes(expires_at);
CREATE TRIGGER ray_taste_source_removed AFTER UPDATE OF is_deleted ON source_events
WHEN NEW.is_deleted=1 BEGIN DELETE FROM ray_spoken_tastes WHERE source_id=NEW.id; END;
