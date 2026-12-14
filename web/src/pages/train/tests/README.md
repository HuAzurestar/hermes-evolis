# Train workbench checks (POLA-241)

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
