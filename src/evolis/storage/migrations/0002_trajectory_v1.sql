CREATE TABLE trajectory_run_headers (
    run_id TEXT PRIMARY KEY NOT NULL,
    header_json TEXT NOT NULL,
    requirement_snapshot_sha TEXT REFERENCES blob_objects(sha) ON DELETE RESTRICT
);
CREATE INDEX trajectory_headers_by_snapshot ON trajectory_run_headers(requirement_snapshot_sha);

CREATE TABLE trajectory_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT CHECK (event_id > 0),
    run_id TEXT NOT NULL REFERENCES trajectory_run_headers(run_id) ON DELETE RESTRICT,
    event_json TEXT NOT NULL,
    payload_sha TEXT REFERENCES blob_objects(sha) ON DELETE RESTRICT
);
CREATE INDEX trajectory_events_by_run ON trajectory_events(run_id, event_id);
CREATE INDEX trajectory_events_by_payload ON trajectory_events(payload_sha);

CREATE TRIGGER trajectory_header_no_update BEFORE UPDATE ON trajectory_run_headers
BEGIN
    SELECT RAISE(ABORT, 'trajectory run headers are immutable');
END;
CREATE TRIGGER trajectory_header_no_delete BEFORE DELETE ON trajectory_run_headers
BEGIN
    SELECT RAISE(ABORT, 'trajectory run headers are immutable');
END;
CREATE TRIGGER trajectory_header_no_replace BEFORE INSERT ON trajectory_run_headers
WHEN EXISTS (SELECT 1 FROM trajectory_run_headers WHERE run_id = NEW.run_id)
BEGIN
    SELECT RAISE(ABORT, 'trajectory run headers are immutable');
END;
CREATE TRIGGER trajectory_event_no_update BEFORE UPDATE ON trajectory_events
BEGIN
    SELECT RAISE(ABORT, 'trajectory events are append-only');
END;
CREATE TRIGGER trajectory_event_no_delete BEFORE DELETE ON trajectory_events
BEGIN
    SELECT RAISE(ABORT, 'trajectory events are append-only');
END;
CREATE TRIGGER trajectory_event_no_replace BEFORE INSERT ON trajectory_events
WHEN EXISTS (SELECT 1 FROM trajectory_events WHERE event_id = NEW.event_id)
BEGIN
    SELECT RAISE(ABORT, 'trajectory events are append-only');
END;
