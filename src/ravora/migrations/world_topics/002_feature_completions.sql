CREATE TABLE feature_completions (
    slot INTEGER NOT NULL,
    language TEXT NOT NULL,
    topic_key TEXT NOT NULL,
    PRIMARY KEY (slot, language, topic_key)
);
