# Train workbench checks (POLA-241)

Run `pnpm --filter @evolis/dashboard test` for the projection, transport/readback,
DAG and project/train fixture isolation checks. `Train.tsx` binds the v1 read
adapter and accepts the existing operator `submit` function via `connectTrain`.
Only `web/src/api/` can implement the HTTP write boundary. No operator transport
or CSRF means read-only. The simulation subtree has no transport or query client.

## Disposable browser harness

Use a new lab under the Run worktree, with a private venv, Chrome, Playwright,
a matching Evolis wheel and its source `tests/`. Never run against a managed Profile.
Run commands from the lab. Use new output directories and a matching compiled
bundle for each run. With the unpromoted #229 host, use its archived `web/`,
lockfile, workspace manifests and contracts at `0.3.46.20261213125726.40e`.
Overlay the local `pages/train` sources, copy the local `pages/Train.tsx` to
`pages/LocalTrain.tsx`, and bind its host `pages/Train.tsx` as follows **only in
the lab**. This validates integration against #229, not packaging on develop.

```ts
import { submit } from "../api/train.js";
import { connectTrain } from "./LocalTrain.js";
const { Train, trainQuery } = connectTrain(submit);
export { trainQuery };
export default Train;
```

Build in that archived workspace with its frozen lockfile and `pnpm --filter
@evolis/dashboard build --outDir ../bundle`. Set `TESTS` to the absolute path
of this test directory. `fixture229/tests` is the archived wheel's test suite.

```sh
mkdir -p home/.hermes tmp
env -i PATH="$PATH" HOME="$PWD/home" HERMES_HOME="$PWD/home/.hermes" TMPDIR="$PWD/tmp"   PYTHONPATH="$PWD/fixture229/tests" TRAIN_BROWSER_CHANNEL=chrome   ../bin/python -B "$TESTS/verify_operator.py" operator-output bundle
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
