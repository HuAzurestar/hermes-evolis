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

## Execution evidence · v1 at 0.3.56 (POLA-246 handoff)

`workbench.py` uses loopback GETs against a disposable synthetic Fleet. Build with
`pnpm --filter @evolis/dashboard build --outDir "$LAB/bundle"` for a fresh absolute
scratch directory, not the tracked static bundle. In the isolated lab above run
`"$PYTHON" -IB "$TESTS/workbench.py" "$LAB/bundle" walk-output` with Chrome available.
The script seeds B solo and A+C as candidates, then applies synthetic external
landings for B and C only, through the fixture writer. D becomes startable only
when the server says so. A is not a prerequisite. Screenshots and the temporary
listener trace are fixture evidence, not real pack, promotion or production acceptance.

- `GET graph`: join `nodes` and `dag.nodes` by exact `run_id`. The DAG supplies
  `source_run_id`, `lifecycle`, waits and `startable`; `status=completed` is not
  `landed`. `fixed_tag` and `head_sha` identify the source, not the target.
  A reconciled external landing need not imply a pack. No joins on display names,
  branch conventions, timestamps, abbreviated IDs or list position.
- `GET queue` and `GET plan` return `TrainPlan`; `can_prepack` is not a result.
  `GET config` supplies policy. `POST pack` returns a preparation receipt and
  `POST dispatch` only a reservation (`pending_promotion`). Neither is a history
  lookup. Never send a mutation to recover missing evidence.
- Backend owner: expose a read-only, revision-consistent train projection from
  committed pack manifests, dispatch bindings/outcomes and verified promotion
  landings. See `storage/train_dispatch.py`, `workflows/release_promote/train_landing.py`
  and `workflows/merge_train/projections.py` under `src/evolis/`. Include the
  following semantics in the Dashboard DTO, OpenAPI and generated TS together;
  these are requirements, **not** an assumed endpoint or wire format:
  1. Profile, project/repository, train, target and revision; stable node, source
     Run and pinned source SHA/tag; exact per-source binding to an attempt.
  2. Pack ID, Pack Run ID if one exists, actual accepted/excluded members, phase,
     base/head/tree and failure reason. Distinguish solo, external and unknown.
  3. Dispatch identity, server order/slot and phase, promotion Run ID, PR URL
     and exact head. Preserve retries and superseded attempts rather than picking
     the latest by time. Allow multiple sources to reference one promotion.
  4. Per-source verified landing, merge/tree SHA, target fixed tag, smoke status
     and evidence reference, and recovery/revert PR if any. Keep unavailable,
     failed and not-applicable distinct. Do not derive eligibility from receipts.

After contract freeze, verify shared promotion, failed or replaced packs, external
landing, failed smoke, revision skew and cross-scope isolation. Rebuild the shipped
bundle and verify the packaged route separately under release authorization.

## Local read-only board — 0349e00f14d331b584ef02983b4193ae52196e4b

`docs/design/POLA-246-A0-r3-board-v1.md` explicitly freezes **local Board v1**.
The read-side additions follow `docs/contracts/train-pack-actions-plan.md` under
POLA-241, the r303 handoff and the r315 pinned OpenAPI/TypeScript evidence.
This is **not** a freeze of the whole 246 candidate, scheduler, public Train
configuration, deployment or production acceptance. The earlier gap list above
describes the 0.3.56 baseline, not the capabilities of this additional view.

| GET relative to `/api/v1/profiles/{profile}/train` | Display and limits |
| --- | --- |
| `/dag` | Per-workflow cards. Identity is node ID + generation. Heat landing = source tag; promotion landing = merge SHA. Do not add membership edges to `after`. |
| `/assembly?target=develop` | Preview vs queue **in order**, waiting and active slot. Missing comparison means unknown, null queue means unavailable, not empty. No authorization from an aligned preview or an empty slot. |
| `/assembly-tail?target=develop` | On `tail_reserved` only: compare snapshot, slot and revisions; show separately pinned next owner. Never promote the new preview over the reservation. |
| `/assembly/{operation_id}` | Exact known ID only, historical selection and receipt, not a new claim. Stale is a selection property. A missing receipt does not disprove execution. Only completed with matching owner, SHA and passed smoke is successful. |

The 241 branch does not own the shared generated files. `board-wire.ts` is a
**temporary type-only projection** from those four `operations` at the pinned Git
object, not a fork of the Dashboard schema. From the checkout run
`node web/src/pages/train/tests/board-contract.mjs --check`. It checks both file
hashes before reading the 200 JSON type closure. After the shared contract lands,
replace this bridge with imports from the regenerated Dashboard operations. Do not
copy the whole 246 generated client or merge the older 246 tree into 241.

Browser: export the pinned Git tree into an empty lab (not another worktree),
install that exact backend with package metadata and Playwright into a disposable
venv. Set `PIN` to the export, `PYTHON` to that venv, `TESTS` to this directory,
`BUNDLE` to the absolute temporary 241 Vite build. From an empty scratch directory:

```sh
mkdir -p home/.hermes tmp
env -i PATH="$PATH" HOME="$PWD/home" HERMES_HOME="$PWD/home/.hermes" TMPDIR="$PWD/tmp" PYTHONPATH="$PIN/tests" "$PYTHON" -B "$TESTS/board_browser.py" "$BUNDLE" out
```

The pinned backend predates the `/train` HTML entry; use the 241 SPA from `/runs`.
Fixture setup writes only to the temporary SQLite store. The browser may GET only
from the private server. Empty, aligned, ordering, dependency and pause cases use
real loopback reads. Old/mixed snapshots and DTO-validated active/tail and history
responses are intercepted controls, **not live dispatch proof**. Run `workbench.py`
against 0.3.56 separately to check missing-board fallback. No queue data is copied.

Open: no authoritative source-to-historical-operation discovery, PR/revert links,
pre-reservation Pack CI/review progress, or complete independent dispatch timeline.
`/operations/{operation_id}` is a local action receipt, not a dispatch result. No
synthetic lookup for the earlier example train. No inferred authority, overtaking,
reordering, migration or protected actions. Local next options: (1) add an isolated
selection/recovery replay from native synthetic fixtures, or (2) wait for a new
pinned handoff covering historical lookup, links and relay policy, then update the
type checks and reverify. Neither option grants delivery authority.
