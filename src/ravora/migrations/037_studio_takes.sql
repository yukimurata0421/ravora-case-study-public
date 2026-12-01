CREATE TABLE studio_takes (
    session TEXT NOT NULL,
    number INTEGER NOT NULL CHECK(number > 0),
    request_id TEXT NOT NULL,
    PRIMARY KEY(session, number),
    UNIQUE(session, request_id)
);
CREATE TABLE studio_take_inputs (
    receipt TEXT PRIMARY KEY REFERENCES comment_inbox(receipt) ON DELETE CASCADE,
    session TEXT NOT NULL,
    number INTEGER NOT NULL,
    FOREIGN KEY(session, number) REFERENCES studio_takes(session, number)
);
CREATE INDEX studio_take_members ON studio_take_inputs(session, number);
CREATE TRIGGER bind_host_input_to_take AFTER INSERT ON comment_inbox
WHEN NEW.source='live-host' AND NEW.status='queued'
BEGIN
    INSERT INTO studio_take_inputs(receipt, session, number)
    SELECT NEW.receipt, session, number FROM studio_takes
    WHERE session=NEW.session ORDER BY number DESC LIMIT 1;
END;
