# Evolis SQLite storage foundation

`evolis.storage.database.Database.for_profile(root)` opens the Profile-owned
`evolis/storage.sqlite3`. Each caller opens its own short-lived connection on
local storage. Connections use WAL, a 5-second busy timeout, foreign keys, and
autocommit. Use explicit `BEGIN IMMEDIATE` with `with conn:` for short multi-step
writes; keep filesystem work and network calls outside long write transactions.
Do not copy a live database without its WAL: use SQLite backup or stop writers
and checkpoint first. Protect the database and blobs with the Profile's existing
filesystem access controls.

## Migration contract

Add a new `NNNN_description.sql` under `src/evolis/storage/migrations/`, using the
next consecutive number from current `develop`. Reserve the number when opening
parallel storage PRs; reconcile conflicts before merge. Never edit or renumber
an already shipped migration. Use static, semicolon-terminated SQL. The runner
owns the transaction, connection PRAGMAs and `user_version`; migrations must not
issue these themselves or attach other databases. Testing must cover upgrading
from the previous version with existing data and opening the result again. Data
passed from Python must use bound parameters, not SQL interpolation.

The foundation reserves `run_state`, `blob_objects` and `audit_events`. Add
trajectory, statistics and merge-train tables and indexes in their own later
migrations; don't reinitialize the schema or maintain a separate version counter
in each consumer. Audit consumers should supply a stable `event_type`, actor,
optional Run ID, and JSON details or a blob SHA. Do not record secret values.
Audit events cannot be updated, deleted or replaced through ordinary SQL writes.

## Legacy Runs and large payloads

For an existing Profile, stop legacy writers if you need a consistent whole-
Profile snapshot, then run:

```sh
evolis storage import-runs --profile-root /path/to/profile
```

The import copies committed `run.json` snapshots (including their decisions)
without deleting or rewriting them. It can be re-run and will not overwrite an
equal or newer revision. This groundwork does not switch the existing RunStore or
Dashboard to the new database; the legacy JSON remains live until a later cutover.

Store large payloads using `BlobStore(root / 'evolis' / 'blobs')`. `put` writes
an independent file, registers the digest and size in `blob_objects`, and returns
a SHA-256 reference. `get` checks the file against the digest. Failed DB writes can
leave an unregistered file; files are never removed automatically in this release.
A future GC must retain all referenced objects and preserve unreferenced files for
at least the fixed 30-day grace period before considering deletion.
