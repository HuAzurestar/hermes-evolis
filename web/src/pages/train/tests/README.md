# Train v10 integrated acceptance (POLA-274)

Build the Dashboard and run the tests from the repository root. Use a private,
standalone SQLite backup with a sibling runs directory containing the matching
run.json files. Keep screenshots and the database outside the repository.

```sh
pnpm --filter @evolis/dashboard test
pnpm --filter @evolis/dashboard build
python scripts/train_v10_snapshot.py "$BACKUP/storage.sqlite3" "$REPORT" --bundle src/evolis/surfaces/dashboard/static/react
```

Inspect browser_complete in trace.json and compare the five pairs per viewport
in index.html. The test uses disposable copies and local HTTP only. Verify the
single navigation row, active cards, archive, DAG focus, Run pagination and
round trip to the selected Run. The HTML includes playback controls and sample
data. Actual counts, statuses and panel height follow the snapshot. PR and tag
selections are references only. Live dispatch and approval require separate
operator checks.

## Historical slice 3 fixture


Run `pnpm -C web test` and `pnpm -C web build`. Use a disposable lab under the Run worktree, with `REPO` set to the checkout and `PYTHON` to an isolated candidate interpreter with Playwright. `TRAIN_CHROMIUM` may point at its matching Chromium executable.

```sh
mkdir -p home/.hermes tmp
env -i PATH="$PATH" HOME="$PWD/home" HERMES_HOME="$PWD/home/.hermes" TMPDIR="$PWD/tmp" PYTHONPATH="$REPO/tests" TRAIN_CHROMIUM="$TRAIN_CHROMIUM" "$PYTHON" -B "$REPO/web/src/pages/train/tests/v10_browser.py" fresh-output
```

Compare `reference` (unaltered HTML, frames 37, 21, 1, 7) and `actual` for each scene in `trace.json`. The trace includes PNG hashes, panel bounds, HTTP paths, revisioned commands and SQLite-backed readbacks. This is a structural and visual comparison, not a pixel-equality claim. The three viewports use the production route under a loopback operator proxy. Only disposable fixture Runs and upstream pin registration are used; dispatch and protected writes are not tested.

- The global shell stays responsive and respects the Dashboard theme; no playback, architecture tabs, voice or mock controls. At 960px the header wraps and graph nodes narrow. Large graphs scroll inside their own map. The panel stops growing at 1640px.
- A new train opens the blank composer directly. The repository is fixed, a target is optional, and the connector lists only hot-test Runs. Projects are UUIDs and Profile bindings are membership metadata. Cursor pagination has no invented total. Saves use separate CAS writes, never dispatch.
- The actual four-item diamond has one solo and a server-planned group, not the demo's two shipped packs. Only confirmed pins are shown; no synthetic progress or receipts. Nodes without a loaded workbench title fall back to their ID. The DAG shows actual dependencies and the inspector links to the global Runs list. If the selected Run is outside the loaded page, no unrelated detail is auto-selected.

# Historical Train workbench checks (POLA-241, pre-v10 only)

Run `pnpm --filter @evolis/dashboard test` for the projection, transport/readback,
DAG and project/train fixture isolation checks. `Train.tsx` binds the live v1 read and operator write adapters. Without operator CSRF the desk is read-only. Simulation has neither a transport nor a query client.

## Disposable browser harness

Build `pnpm --filter @evolis/dashboard build` and install the candidate wheel and Playwright in an isolated environment. Use the matching Chromium. Set `REPO` to this checkout and `PYTHON` to the absolute venv Python. Run in a fresh lab below the Run worktree; never connect to a managed Profile.

```sh
mkdir -p home/.hermes tmp
TESTS="$REPO/web/src/pages/train/tests"
env -i PATH="$PATH" HOME="$PWD/home" HERMES_HOME="$PWD/home/.hermes" TMPDIR="$PWD/tmp" PYTHONPATH="$REPO/tests" "$PYTHON" -B "$TESTS/verify_operator.py" operator-output "$REPO/src/evolis/surfaces/dashboard/static/react"
```

- `verify_operator.py`: direct read-only, authenticated prefix fixture, SPA, mobile scroll,
  server batch selection, graph edits, policy prefill, cancel, revision conflict and
  readback. Source registration for add/bind is stubbed; other queue writes go only
  to disposable storage. One click timing is diagnostic, not a performance SLA.
- `workbench.py BUILD FRESH_OUTPUT` (venv `python -IB`, same isolated paths):
  direct read-only lane and demo walkthrough; the mock sequence is not evidence of
  a live dispatch. This is separate from the operator suite.
- `pola241_acceptance.py`: historical fixed-wheel regression, not a test of the new UI.

## POLA-246 integration boundary

The live scope is Profile + develop. Graph lifecycle/startable and plan batches come
from the server. A solo car bypasses the combined lane. Multi-car membership is not
a dependency. Never derive a successful landing from a plan or dispatch reservation.

Before replacing the explicit examples, verify the frozen DTOs and scope keys for
project/train identity, immutable logical nodes vs. optional Run IDs, per-workflow
edges, shared Pack and promotion Runs, per-source landing receipts, target slot and
actual dispatch order. Key reads, edits, selection and confirmation by that scope.
Keep operator confirmation separate from approval. Recheck B+C (with and without
A), failed Pack, A/B gating F/G independent of E, concurrent pack while the target
is occupied and the fourth car taking the free slot. Do not enable bare ejection,
rollback or dispatch in place of the missing native flow.
