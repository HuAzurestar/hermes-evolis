CREATE TABLE train_queue (
    target TEXT PRIMARY KEY CHECK (target IN ('develop', 'main')),
    revision INTEGER NOT NULL CHECK (revision > 0),
    state_json TEXT NOT NULL
);
