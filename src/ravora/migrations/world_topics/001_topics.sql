CREATE TABLE polls (
 id INTEGER PRIMARY KEY, slot INTEGER NOT NULL, source TEXT NOT NULL, region TEXT NOT NULL,
 started REAL NOT NULL, due REAL NOT NULL, month TEXT NOT NULL, reserved INTEGER NOT NULL,
 outcome TEXT NOT NULL, items INTEGER NOT NULL DEFAULT 0, duplicates INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX poll_due ON polls(source,region,started);
CREATE INDEX poll_budget ON polls(month,source);
CREATE TABLE signals (
 poll INTEGER NOT NULL REFERENCES polls(id), term TEXT NOT NULL, name TEXT NOT NULL,
 rank INTEGER NOT NULL, volume INTEGER, published REAL, links TEXT NOT NULL, safety_hold INTEGER NOT NULL,
 PRIMARY KEY(poll,term)
);
CREATE INDEX signal_term ON signals(term,poll);
CREATE TABLE details (
 language TEXT NOT NULL, term TEXT NOT NULL, attempted REAL NOT NULL, checked REAL NOT NULL, outcome TEXT NOT NULL,
 fact TEXT, PRIMARY KEY(language,term)
);
CREATE TABLE sessions (session TEXT PRIMARY KEY, slot INTEGER NOT NULL, language TEXT NOT NULL, region TEXT NOT NULL, budget INTEGER NOT NULL);
-- Issuing an offer persists its deterministic inbox receipt before it becomes selectable.
-- Actual selection and audio come from studio_inputs at report and reconciliation time.
CREATE TABLE offers (
 receipt TEXT PRIMARY KEY, session TEXT NOT NULL REFERENCES sessions(session),
 revision TEXT NOT NULL, entity TEXT NOT NULL, issued REAL NOT NULL, first_seen REAL NOT NULL,
 observed REAL NOT NULL, expires REAL NOT NULL, sources TEXT NOT NULL, polls TEXT NOT NULL, fact TEXT NOT NULL
);
CREATE INDEX offer_history ON offers(entity,revision,issued);
CREATE VIEW attention_history AS
SELECT s.term,p.source,p.region,p.started,s.rank,s.volume,s.published,
 MIN(p.started) OVER series AS first_seen, MAX(p.started) OVER series AS last_seen,
 s.rank-LAG(s.rank) OVER sequence AS rank_change, s.volume-LAG(s.volume) OVER sequence AS volume_change
FROM signals s JOIN polls p ON p.id=s.poll
WINDOW series AS (PARTITION BY s.term,p.source,p.region),
 sequence AS (PARTITION BY s.term,p.source,p.region ORDER BY p.started,p.id);
