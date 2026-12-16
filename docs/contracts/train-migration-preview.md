# Train migration preview (B2, inventory only)

`evolis.train.store.preview_migration(snapshot, snapshot_sha256=..., target=...)`
reads a trusted, quiescent **detached backup** of the schema-3 queue. The caller supplies
a `Path`, an independently recorded SHA-256 of the whole backup and `develop` or `main`.
There is no default Profile, command, HTTP mutation, writer, approval or migration mode.
Do not pass a live database, copy a live WAL file, or remove sidecars to force admission.
The isolated tests create a standalone backup with the SQLite backup API and select
rollback journaling on the disposable destination only. The source is never converted.

The reader rejects missing or linked files, WAL format, recovery sidecars, wrong schema
and digest mismatch before reading. It rechecks the file after the existing read-only
`QueueStorage.snapshot(require_schema=True)` transaction. The digest checks detect drift;
they are not a lock. The backup directory must be private and immutable during inspection.

* `revision` is the target queue revision, not the board revision. `entries` retain FIFO,
  priorities, no-pack, edges and history. IDs are the first 32 hex digits of the canonical
  digest of `["legacy-train/v1", target, legacy_run_id]`, generation 1. These are proposed
  mappings, not registered nodes. `run_id` stays null. No placeholder is promoted to a Run.
* `observed_pin` is **not** a verified delivery. Completed sources need reconciliation;
  pending sources stay unresolved. Landed, ejected and replaced rows are archive only.
  Deferred pins must match a pending node and its policy; they do not append a car or
  change its status. Pending dispatch, failed smoke, tail reservations, existing board,
  paused state and deferred admissions require review. Raw records are not exported.
* `manifest_digest` covers the report excluding itself. `snapshot_sha256` covers the entire
  file, while state, component and lineage digests support comparison. A changed digest,
  invalid graph, unknown queue field or exception invalidates the preview.
* `cutover_allowed` is always false, even with no blockers. Inventory does not scan all
  external journals, validate remote tags or receipts, resolve in-flight writes, reissue
  old approvals, or attest consumed history. A future migration requires those checks,
  writer fencing, separate authorization and an independently verified rollback path.

The pre-commit SQL hook and release CI explicitly scan storage and `train/store.py` with
`--ignore-noqa`. Neither root admits S608 baseline entries. Fixture tests use only static
analysis for negative SQL. The Pack provider workflow is unchanged; it still runs the
quality guard. No production SQL or ownership changes in this stage.
