-- One acknowledged editorial ending per scheduled slot, including a recovered publisher.
CREATE TABLE twitch_topic_endings (
    scheduled_start INTEGER PRIMARY KEY REFERENCES twitch_schedule_runs(scheduled_start),
    session TEXT NOT NULL REFERENCES studio_sessions(session),
    turn_id TEXT NOT NULL REFERENCES conversation_turns(id),
    ended_at REAL NOT NULL
);
