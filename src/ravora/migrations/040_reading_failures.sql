-- Decisions across retries of a single editorial unit, including a restarted slot.
CREATE TABLE reading_failures (
    preparation TEXT PRIMARY KEY,
    session TEXT NOT NULL,
    scope TEXT NOT NULL,
    unit_key TEXT NOT NULL,
    turn_id TEXT,
    outcome TEXT NOT NULL CHECK (outcome IN ('retry','skipped')),
    reason TEXT NOT NULL,
    phase TEXT NOT NULL,
    written_samples INTEGER NOT NULL,
    written_chunks INTEGER NOT NULL,
    planned_chunks INTEGER NOT NULL,
    recorded_at REAL NOT NULL
);
CREATE INDEX reading_failures_unit ON reading_failures(scope, unit_key);
CREATE INDEX reading_failures_session ON reading_failures(session, recorded_at);
CREATE UNIQUE INDEX reading_failure_turn ON reading_failures(turn_id) WHERE turn_id IS NOT NULL;
