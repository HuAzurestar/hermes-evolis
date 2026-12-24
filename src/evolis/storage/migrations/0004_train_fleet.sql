-- Snapshot the v3 rows under the migration writer lock, including unbound
-- train records. Neither archive is kept in sync with subsequent edits.
CREATE TABLE train_queue_v3_backup (
    target TEXT PRIMARY KEY NOT NULL,
    revision INTEGER NOT NULL,
    state_json TEXT NOT NULL
);
INSERT INTO train_queue_v3_backup SELECT target, revision, state_json FROM train_queue;
CREATE TABLE train_run_state_v3_backup (
    run_id TEXT PRIMARY KEY NOT NULL,
    revision INTEGER NOT NULL,
    snapshot_json TEXT NOT NULL
);
INSERT INTO train_run_state_v3_backup
    SELECT run_id, revision, snapshot_json FROM run_state WHERE run_id GLOB 'train-*';

CREATE TRIGGER train_queue_backup_no_insert BEFORE INSERT ON train_queue_v3_backup
BEGIN
    SELECT RAISE(ABORT, 'immutable v3 train backup');
END;
CREATE TRIGGER train_queue_backup_no_update BEFORE UPDATE ON train_queue_v3_backup
BEGIN
    SELECT RAISE(ABORT, 'immutable v3 train backup');
END;
CREATE TRIGGER train_queue_backup_no_delete BEFORE DELETE ON train_queue_v3_backup
BEGIN
    SELECT RAISE(ABORT, 'immutable v3 train backup');
END;
CREATE TRIGGER train_run_state_backup_no_insert BEFORE INSERT ON train_run_state_v3_backup
BEGIN
    SELECT RAISE(ABORT, 'immutable v3 train backup');
END;
CREATE TRIGGER train_run_state_backup_no_update BEFORE UPDATE ON train_run_state_v3_backup
BEGIN
    SELECT RAISE(ABORT, 'immutable v3 train backup');
END;
CREATE TRIGGER train_run_state_backup_no_delete BEFORE DELETE ON train_run_state_v3_backup
BEGIN
    SELECT RAISE(ABORT, 'immutable v3 train backup');
END;

-- Default trains are pointers only. Queue revision and state stay in train_queue.
CREATE TABLE train_fleet (
    train_id TEXT PRIMARY KEY NOT NULL,
    name TEXT NOT NULL,
    target TEXT CHECK (target IN ('develop', 'main')),
    revision INTEGER NOT NULL CHECK (typeof(revision) = 'integer' AND revision >= 0),
    state_json TEXT,
    legacy INTEGER NOT NULL CHECK (legacy IN (0, 1)),
    UNIQUE(train_id, target),
    CHECK ((legacy = 1 AND target IS NOT NULL AND train_id = 'default-' || target AND state_json IS NULL)
        OR (legacy = 0 AND train_id NOT IN ('default-develop', 'default-main') AND state_json IS NOT NULL))
);
INSERT INTO train_fleet (train_id, name, target, revision, state_json, legacy)
    SELECT 'default-' || target, target, target, 0, NULL, 1 FROM train_queue_v3_backup;
CREATE TRIGGER train_queue_default AFTER INSERT ON train_queue
BEGIN
    INSERT INTO train_fleet (train_id, name, target, revision, state_json, legacy)
        VALUES ('default-' || NEW.target, NEW.target, NEW.target, 0, NULL, 1)
        ON CONFLICT(train_id) DO NOTHING;
END;

CREATE TABLE train_projects (
    train_id TEXT NOT NULL REFERENCES train_fleet(train_id) ON DELETE CASCADE,
    project_id TEXT NOT NULL,
    PRIMARY KEY (train_id, project_id)
);
CREATE TABLE train_profiles (
    train_id TEXT NOT NULL REFERENCES train_fleet(train_id) ON DELETE CASCADE,
    profile_id TEXT NOT NULL,
    PRIMARY KEY (train_id, profile_id)
);
CREATE TABLE train_locks (
    repository TEXT NOT NULL,
    target TEXT NOT NULL CHECK (target IN ('develop', 'main')),
    train_id TEXT NOT NULL,
    operation_id TEXT NOT NULL UNIQUE,
    PRIMARY KEY (repository, target),
    FOREIGN KEY (train_id, target) REFERENCES train_fleet(train_id, target)
);
-- Fence a legacy connection opened before migration, including an UPSERT.
CREATE TRIGGER train_lock_dispatch_insert BEFORE INSERT ON run_state
WHEN NEW.run_id GLOB 'train-dispatch:*' AND EXISTS (
    SELECT 1 FROM train_locks WHERE NEW.run_id = 'train-dispatch:' || target
)
BEGIN
    SELECT RAISE(ABORT, 'target_reserved');
END;
CREATE TRIGGER train_lock_dispatch_update BEFORE UPDATE ON run_state
WHEN NEW.run_id GLOB 'train-dispatch:*' AND EXISTS (
    SELECT 1 FROM train_locks WHERE NEW.run_id = 'train-dispatch:' || target
)
BEGIN
    SELECT RAISE(ABORT, 'target_reserved');
END;
CREATE TABLE train_commands (
    operation_id TEXT PRIMARY KEY NOT NULL,
    digest TEXT NOT NULL,
    receipt_json TEXT NOT NULL
);
