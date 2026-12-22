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

## Offline receipt comparison

`evolis.train.migration.reconcile_snapshot(snapshot, snapshot_sha256=..., target=..., evidence=...)`
rebuilds the inventory from the same detached file. Never provide a live Profile. The
inventory now distinguishes `deferred_pin` from `observed_pin` and includes the observed
landing SHA and promotion owner. Regenerate an older manifest before comparison.

The input is an independent, normalized fixture, not a provider adapter. Set `repository`
to `HuAzurestar/hermes-evolis`, `target` to the inspected target and `manifest_digest`
to the exact inventory digest. Four lists are required, even when empty:

* `deliveries`: `{run_id, head, tag}`. Pins are immutable; a second Run ID does not
  undo consumption of a fixed `(head, tag)`.
* `landings`: `{delivery, landing_sha, promotion_run_id}`. Include the full delivery.
  The promotion owner may be null for an external landing, not a multi-car merge.
* `intents`: `{operation_id, kind, attempt, base_sha, head_sha, members}`. A positive
  attempt and ordered, nonempty delivery records identify the proposed write. Kinds:
  `publish`, `draft`, `ready`, `merge`, `tag`, `revert`.
* `outcomes`: `{operation_id, intent_digest, status, result_sha}`. Use the canonical
  `train.graph.digest([manifest_digest, intent])`. A `confirmed` merge needs the
  landing SHA of each exact member under one owner. Other confirmed outcomes refer to
  the intent head, not proof of landing. `unknown` and `not_written` require review,
  never another send. Missing or conflicting outcomes are not evidence of absence.

The digest uses sets of canonical records for each outer list, preserving inner member
order. Equal redeliveries have no effect. Distinct operations of the same kind touching
one pin require review. `matched_history` describes agreement of delivery and landing
records only, not agreement with the queue. Inspect `node_issues`, `writes`, and the
union of `blockers`; no previous inventory fence is cleared. The report never grants
replay or cutover. A digest is not authentication or proof that the fixture is complete.
This stage neither reads actual journals nor updates consumed markers or reservations.

## Disposable writer rehearsal

`train.rehearsal.prepare_rehearsal` is read-only. It regenerates both reports and
requires an existing, archive-only queue with no unresolved blockers. It binds target,
backup hash, revision, normalized archive order, matched consumption proofs and report
to the proposed owner and generation. This is not a production grant or a migration.

Only `tests/train_rehearsal_fixture.py` implements writes. `Drill` creates its own
private temporary SQLite database, with no path argument or host registration. It
models the develop queue only. Run `python -B -m unittest discover -s tests -p
'test_train_rehearsal.py'` against the installed package to reproduce the checks.

* Under `BEGIN IMMEDIATE`, verify the backup and old revision, reject pending work,
  import archive entries and consumption proofs, read back their digest, then compare
  and swap the owner generation and insert the event before committing. A second
  connection cannot update, replace or delete fenced legacy queue rows.
* An exact operation retry returns `recorded`, not a fresh claim. A different payload
  or owner cannot reuse an operation identity. The event, generation and new local
  fact share the transaction. Fault tests abort the event insert after the earlier
  mutations and inspect the reopened database, including transactional DDL.
* Restoration requires matching ownership, revision, inventory and no unresolved
  writes or new facts. Otherwise keep the fence and require forward repair. A clean
  return advances both queue revision and generation and preserves the event log.
  Replaying a historical switch cannot revive the old owner.

No trigger, table or migration from the harness ships in the package. This does not
fence real journal, admission or provider writers, prove crash recovery on the host,
or authorize an active-queue conversion or a maintenance window.
