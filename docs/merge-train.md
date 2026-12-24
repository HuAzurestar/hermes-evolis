# Merge train integration (v0.4)

## Independent trains (POLA-274 slice 2)

Within one managed Profile, use `evolis train fleet show --output json` or
`GET /api/v1/profiles/{profile}/train/fleet`. An empty store returns no trains;
reads never create a queue or run an upgrade. Filter by `train_id`, `project`
(project UUID) and `profile_id` (membership, not a path). The CLI uses `--train-id`,
`--project` and `--profile-id`. Bindings are many-to-many labels: a train appears
once, in its owning database. They never grant access to another Profile. Plans
show dependencies and potential batches even when paused; check `paused`,
`target` and `target_busy` separately. No preview is an admission receipt.

Use `evolis train fleet apply '<JSON>' --output json` or operator-only POST to
that same fleet URL with Origin and CSRF. See the generated `controlTrainFleet`
request types. Each operation needs a fresh UUID `idempotency_key` and the
train's exact `expected_revision`. Start with `action=create`, a nonblank
`name` and revision 0. The receipt supplies the stable server ID and revision.
On uncertain delivery repeat only the identical body with the original key;
a replay returns the original receipt, not today's state. Refetch before edits.

* New trains are paused drafts. `edit` replaces name, nullable target, `projects`
  and `profiles`; it never changes the ID. `pause` requires a reason. `resume`
  requires a target. Neither starts a workflow nor cancels an existing owner.
* Operator `GET .../train/sources` or `evolis train fleet sources --output json`
  searches committed local hot-test deliveries by `project`, `issue` (UUID or
  key), or `keyword`. Use `limit` (1–100) and the returned `next_cursor` as
  `cursor` with unchanged filters. CLI flags have the same names. Restart on
  an invalidated cursor. The list is a local preview, not proof of an unlanded
  remote tag. Host observations distinguish acceptance from consumption and
  confer no wake or resume authority.
* `add` takes `train_id`, `run_id` and the item's `version`, plus optional
  `after`, `priority` and `no_pack`. It rechecks the committed Run, live fixed
  tag, branch, merge SHA and admission before the revision-fenced write. Heat
  sources may be staged without a target but can only proceed to develop.
  `dependencies` replaces `after` for one member. Missing, duplicate and
  cyclic dependencies are rejected.
* `reserve` on an enabled train with a ready member acquires the local
  repository/branch slot. `release` needs its original operation ID as
  `reservation`. Pausing retains the lock. Existing dispatch reservations and
  named trains exclude each other in both directions. This slot coordinates
  the owning Profile, not independent installations or external Git writers.
  It grants no approval, promotion, merge or automatic dispatch. Existing
  target-only graph, pack, dispatch and receipt routes remain on the default
  train. Default pause/resume in either API shares one queue revision.

### Upgrade and recovery rehearsal

Before deploying, stop old writers and take a full SQLite online backup
(including committed WAL frames), retaining the matching Profile files and
Run history. Never copy a live `.sqlite3` file alone. Migration 0004 snapshots
`train_queue` and `train-*` state in two immutable backup tables, then maps
old queues to `default-develop` / `default-main`. These are pointers to the
original queue and dispatch journal, not two writable copies. The private
allocation-only v4 rehearsal database is not a production fleet database.

Run `python -B -m unittest discover -s tests -p 'test_fleet*.py' -v` on a
disposable installation. The upgrade tests compare queue bytes, dependency
order, pause and in-flight promotion IDs, inject a late failure, reopen v3,
retry, and restore the full backup into a separate database. On a production
failure stop writes and verify schema version, integrity, foreign keys and
receipts before restarting. Do not downgrade `user_version` or overwrite a
live store. A restore after new writes requires separate reconciliation and
operator approval; never run both schedulers during recovery.

## Promotion host

`evolis.workflows.merge_train.service.ReleaseTrain` is the Python integration point for a trusted promotion host. It does not register a scheduler, start a train on import, or merge a protected branch. The host supplies exact-candidate gates, a current list of fixed version tags, a Draft authorization verifier, and a landing verifier.

- For `develop`, pass heat-release sources pinned to their fixed tags and full commit IDs. For `main`, pass the published `develop` commit and its fixed preview tag. The actual Draft source is a fresh same-repository `release-promote-develop-*` or `release-promote-main-*` ref; a direct `develop` PR is not exempt from Release CI.
- Plan one conflict-graph component at a time, taking the live target tip only when preparing that batch. A Git conflict rejects the conflicting input and its dependants. The only automatic conflict resolution is an otherwise byte-identical `pyproject.toml` with different project version lines. The existing release version policy supplies the final version. Verification bisection requires a reproducible single-car failure and a passing remainder; ambiguous or dependency-invalid probes block rather than eject.
- Publish only after the host binds an explicit Draft grant to repository, branch, target, base and head. The adapter creates only fresh refs and opens Drafts; it does not merge. The existing release checks and a separate approval still govern landing. GitHub's Draft API does not atomically compare the target SHA; reconcile an uncertain write by reading the exact branch and PR rather than reposting.
- Before post-merge verification, the host must confirm the exact PR, Ready CI integration tree and ordered parents, landed target, fixed tag and installation. A failed exact post-merge gate can prepare a first-parent revert at the current target and request a separately authorized Draft with a new legal version. It does not reset the target, move tags, or authorize merging the revert. Pending or mismatched verification does not initiate rollback.
- SQLite records phase transitions and write reservations. A stale or uncertain reservation blocks replay; inspect the last committed state and reconcile the external outcome before opening another proposal. Serializing landings across trains is a host responsibility.

The isolated tests use real Git commits and SQLite, with an in-process PR transport for the three-car and rollback scenarios and mocked GitHub HTTPS for the concrete adapter. They do not establish live GitHub ruleset enforcement, reviewer or CI provenance, or a production landing.

## Reconcile a car delivered outside the train

`train queue` and `train graph show` are read-only. A completed delivery stays in the queue until an operator reviews **one** external landing and applies its exact plan. Do not dispatch or eject a suspect car to work around the queue.

```sh
evolis train queue --target develop --profile-root "$PROFILE" --output json
evolis train reconcile "$RUN_ID" --target develop --profile-root "$PROFILE" --revision "$REVISION" --output json
# Only after reviewing a `reviewable` result for this exact car:
evolis train reconcile "$RUN_ID" --target develop --profile-root "$PROFILE" --revision "$REVISION" --apply "$PLAN_ID" --output json
evolis train graph show --target develop --profile-root "$PROFILE" --output json
```

Review the repository, source Run, heat branch, fixed tag, exact source commit, target tip, proof method and landing commit; compare them with the approved change and Git history, not a PR number or package version. For a native receipt, also review the named promotion Run. The plan binds the Profile, target tip and queue revision. A successful apply archives the car as `landed`, keeps its graph edges, and writes the proof and new revision in the same transaction. If the response was lost, repeat the **same** apply to read the committed receipt without another write. A new car needs a fresh queue revision and plan. If a revision, pin or target moved, re-plan and review again; do not recycle the prior plan. If a reservation already exists, reconcile its original outcome via the normal release/recovery flow first. No direct database edit or bulk deletion is needed.

The landing check accepts a verified point of entry on the target history with the source changes present, an exact Git tree delta for a cherry-pick or squash with the resulting paths still present, or a checkout-backed native promotion receipt verified against the landed parents, integration tree and published fixed tag. Version-only packaging churn is ignored; substantive packaging edits are not. `dispatch` (CLI and HTTP) and native promotion binding share the check. A non-ancestor alone is not clearance: the gate checks the target’s first-parent history in common-fork line coordinates, so unrelated edits to the same file do not block dispatch. It treats non-text and structural changes conservatively. Partial or overlapping edits (even if later reverted), a history limit, changed or missing pins and unavailable evidence block dispatch. A `blocked` preview does not authorize a state change. Keep the car queued while resolving the evidence. If the target is rewritten, a dispatch also rechecks any externally reconciled prerequisites against the new history. A provider ref read and a local transaction are not atomic with each other; dispatch and the existing protected promotion checks read the target again rather than inheriting proof from an old plan.
