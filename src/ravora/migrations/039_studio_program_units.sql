-- Per-turn program observations, written by the existing asynchronous studio writer.
-- No viewer identifiers, article excerpts, trend names or URLs.
CREATE TABLE studio_program_units (
    turn_id TEXT PRIMARY KEY,
    session TEXT NOT NULL REFERENCES studio_sessions(session),
    topic_key TEXT,
    phase TEXT NOT NULL,
    sentence INTEGER,
    opened REAL NOT NULL,
    clip_samples INTEGER,
    completed INTEGER
);
CREATE INDEX studio_program_session ON studio_program_units(session, opened);
