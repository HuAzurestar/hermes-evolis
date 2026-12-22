# Pack CI: preflight, scoped dispatch, Await and triage

`train_pack_gate_plan` is a read-only tool for `evolis-train-pack` / `pack-gate`.
It takes **only** the `assembly_call_id` selected by the successful `pack-assemble`
Checkout. A matching tree from a different call is not enough. A conflict goes to
`train_pack_gate_read` instead. This stage is exercised in an isolated three-task
workflow; it does not install a complete Pack workflow or enable hosted CI.

The project declaration is `.evolis/train-ci.json` at the exact `develop` base.
This repository declares `pack-ci.yml` for a **future approved baseline**. It
will not work by adding the declaration to an assembled head alone. The
workflow must already be present on GitHub's default branch for dispatch and
both files must match the exact develop base and candidate. A local commit is
not an installation. Example:

```json
{
  "provider": "github_actions",
  "provider_workflow": "pack-ci.yml",
  "required_checks": ["integration"],
  "timeout_seconds": 1800
}
```

* The timeout is an integer in 1–3600 seconds, default 1800. The list names
  1–32 distinct static job IDs. The set must match the workflow jobs exactly.
* Both the declaration and `.github/workflows/<provider_workflow>` must be
  regular mode `100644` Git blobs, at most 64 KiB each, identical on base and
  assembled head. The tool does not use a working-copy override or fetch missing objects.
* Only a dedicated `workflow_dispatch` workflow with a single required string
  input `trigger_id`, run name `Evolis Pack: ${{ inputs.trigger_id }}` and
  `permissions: {contents: read}` is recognized. Job names must match their IDs;
  matrix, conditional jobs, job permission overrides, reusable jobs, job-level
  secrets and job-level `continue-on-error` are not supported. These checks
  identify the requested jobs; they do **not** review or authorize the steps.
  A PR-only Release CI job or a release tag/CD run cannot substitute.

The native tool result records `ready: false`, `triggered: false`,
`dispatchable: false` and the plan. `trigger_id` is the canonical SHA-256 of
all other plan fields, including phase, workflow and policy digests, exact
base/head/tree, selection and assembly digests, operation, owner, claim,
binding epoch and stop fence. Only the initial proposed epoch (1) is modeled;
recovery does not increment it. A repeat on the same verified inputs must
return the same ID. A plan is **not** an external write intent, approval,
provider Run ID, Await, verdict or dispatch reservation. No staging branch is
created. A missing declaration, changed input or missing Actions receipt blocks
progress; no local execution fallback is permitted.

The dedicated job accepts only first-attempt dispatches. A normal Pack uses
`pack-<trigger_id>` and requires a version tip above two or three ordered
merges rooted at the checked-out origin/develop. Both Pack and diagnostic
checks use the event SHA without persisting credentials, reject changes to
the policy or workflow, and run the same integration steps. Architecture and quality guards use
that exact base, not a mutable branch or a PR event. Pack CI does not run the
PR-only release gate, approve a promotion, publish assets, or replace Ready CI
and fixed-tag CD. Server-side protection of the staging ref remains mandatory.

## Correlating an initial Actions attempt (isolated tests only)

`match_attempt` is a pure check, not a provider reader. Its inputs are the
host plan, a trusted pin for that exact trigger (workflow ID, branch, run ID,
attempt, pre-trigger high-water run ID and UTC `not_before`), the run detail,
all jobs for that attempt and the Git commit object (`sha`, `tree.sha`).
A run name or matching head alone cannot establish a pin. The host obtains
and persists it independently; no pin or verdict is accepted via tool input.

Only the first attempt of a fresh dispatch qualifies. A rerun, even with a
matching attempt number supplied in all three records, is not a new dispatch.
The complete distinct job set must agree with the completed run. Exact success
and failure produce correlation data; absent, inconsistent, pending, cancelled
or skipped checks produce no match. The caller cannot infer a pass or a failure
from no match. `actions_receipt_required` still applies before a verified wait.

## Host boundary and recovery

`train_pack_gate_start` takes only the accepted `assembly_call_id` under a live
`pack-gate` claim. There is **no default write capability**. An authorized host
can bind `github_delivery.pack_dispatch(cwd, grant, reconcile)` to the existing
`ExternalAwait.pack_dispatch`. The grant must verify live, scoped approval for
the entire plan, protected immutable staging branch and CI policy at each call.
No credential, transport, permission or approval comes from the task arguments.
The stock host leaves this unset. This change does not create a branch or
install a workflow, grant or project policy on any host.

### Owned staging capability (opt-in, isolated verification)

`train.staging.StagingHost(request, owners, grants, receipts, clock, principal)` can be
injected into a host's existing `pack_dispatch`, `pack_baseline` or `pack_subset`
port. It **consumes** pre-existing refs and independently trusted records;
it does not mint grants, create branches or install a production authority.
The callbacks are host capabilities, never task arguments. The legacy
adapter remains available for existing host contracts but cannot recover an
owned intent. Each invocation gets its own binding, not a shared mutable pin.

* `owners(full_ref)` must return exactly one immutable, bypass-disabled
  ownership record with a positive generation, numeric repository, workflow
  and actor IDs, and exact `ownership(plan)` scope. The scope includes the
  canonical trigger digest, owner Run, operation, task, claim, binding epoch,
  stop fence, assembly, policy, Git pins and full staging ref. A protected
  branch alone, or a formal Pack grant for a diagnostic ref, is insufficient.
* `grants(trigger_id)` must return exactly one independently approved,
  unrevoked `workflow_dispatch` grant bound to that owner digest and valid
  at the host clock (`valid_from <= now < expires_at`, Unix seconds).
  `principal()` must identify the authenticated sender of the same transport
  by numeric actor ID. The grant and owner must survive the final send fence
  without replacement.
  The original intent stores their digests and numeric pins, not credentials
  or the approval record. Provider reads check the repository ID and tree;
  the Await matcher also checks the numeric actor and repository on the run.
* `receipts(trigger_id)` is a read-only trusted lookup of the original
  dispatch result. It must return exactly one `workflow_dispatch` receipt
  whose `intent_digest` covers the entire committed `pack_scope` (including
  original time and watermark) and whose `response` contains the original
  GitHub ID and URLs. Verify these against independent provider reads and
  recheck the owner after reading refs. A grant expiring after the send does
  not prevent read-only recovery or authorize another POST. Missing, stale
  or ambiguous evidence leaves the intent unresolved, not a CI failure.

These checks assume an authoritative host ledger and server-enforced
immutability. Isolated tests exercise those interfaces with synthetic records;
they do not establish either production guarantee.

### Dispatch and readback

The adapter checks the active workflow ID and path, exact develop and existing
`pack-<trigger_id>` refs and the prior run watermark. A Run CAS records the
`pack:<trigger_id>` intent and clock before any POST. A second preflight checks
assembly and current claim, then reads both Git refs and staging branch
protection again, followed by the grant and local execution fence. The
branch detail must report the exact name and commit and `protected: true`;
this is necessary but insufficient. Only host policy can establish that the
ref cannot be changed or bypassed during dispatch. The only write requests
`workflow_dispatch` with `return_run_details: true`. Both URLs and the returned
integer `workflow_run_id` must agree. Uncertain responses stay fenced. A retry
can only reuse a saved pin or call the host's **read-only** `reconcile(plan,
scope)` for independently verified original response data. On recovery, read
that ID directly and verify the workflow, attempt, title, timestamp, commit,
tree, branch protection and both refs before admitting Q. Without that proof,
remain blocked; never select the latest run by SHA or retry the POST.

The native tool receipt and Q admission share a Run transaction. A host outage
may leave only the receipt; reattachment uses its exact pin and original clock.
The existing supervisor and Await journal own polling and wake. The observer
reads run detail, Git commit/tree, first-attempt jobs, protection, both refs
and run detail again. A moved base, missing protection or rerun cannot be
credited even if the jobs endpoint returned green.
Neither a startup timeout, elapsed deadline, degraded provider, stale identity,
nor missing jobs is a CI verdict. `train_pack_gate_read` and Checkout compare
original claim, accepted assembly, exact intent, op, journal and wake identity.

`train_pack_diagnose` accepts only the successful gate's `gate_call_id` in
`pack-triage`. Green permits `no_ejection` only. Exact failed jobs or untriggered
conflicts produce same-base candidate/remainder comparison **requests**, not
attribution. Neither a red check nor a conflict authorizes exclusion or handoff. Comparison CI, human
confirmation and disposition remain separate gates. Tests use isolated native
Runs and synthetic GitHub transport responses, not a live dispatch.

For a verified Actions failure only, `comparison_plan` describes mutually exclusive
paths. `required` is a condition, **not** a result. Start with the empty subset
(the pinned base), bisect ordered prefixes, then require a reproducible failure
on the isolated source and a pass on the ordered remainder. Repeated subsets
share a probe. Each path has at most six checks; if a path exceeds this budget,
the entire plan is blocked. A probe ID binds the original trigger, exact gate
receipt, current triage claim, base and ordered source IDs. It is not an Actions
trigger ID. Do not run the union of paths or count a missing, timed-out or
infrastructure result as a failure. No path grants permission to eject.
The diagnostic ref is `pack-probe-<count>-<base_sha>-<trigger_id>`. The base
must equal the fetched develop commit. Count `0` checks that exact commit,
without a version change. Counts `1` and `2` require precisely that many
ordered merge commits under a version-only tip. The trigger must be fresh
and distinct from the original Pack trigger. A branch name alone is not proof
of membership or permission. The normal Pack matcher rejects diagnostic refs
even if the stored branch and the provider's head branch agree. The stock host has no diagnostic grant and creates no refs.

`train_pack_baseline_start` takes only `gate_call_id` in `pack-triage`.
The server reopens the original accepted red result and the exact assembly,
reads the base tree locally, and binds the empty probe to the original gate,
workflow ID, source selection and current triage claim. A host must explicitly
supply a separate `pack_baseline` capability for the protected ref. The
original Pack grant does not suffice. The baseline watermark must cover the
original run. A lost response permits only read-only reconciliation of that
same intent, never a replacement POST. The native Pack observer and journal
own both waits, using distinct providers, claims, operation IDs and wakes.

After the baseline wake use `train_pack_baseline_read` with that same
`gate_call_id`. A `baseline_passed` value describes only the pinned develop
commit; the response is never ready for Checkout, dispatch or ejection. A
failed base blocks attribution.

`train_pack_subset_prepare` takes only `gate_call_id` after an exact passing
baseline read. It replays the current claim's ordered comparison history,
selects just the next prefix, singleton or remainder, and builds that ordered
subset in a separate `probe-<probe_id>` worktree at the same base and version.
The successful tool receipt pins its merges, tree, workspace identity and
policy. A retry checks that tree; it cannot adopt an existing directory without
the matching receipt. Changed inputs and conflicts block further comparison.

`train_pack_subset_start` and `train_pack_subset_read` take `gate_call_id`
and the returned `probe_id` only. A distinct host `pack_subset` capability
must authorize the exact protected ref. The workflow ID stays pinned; each
watermark must cover the preceding Actions run. The trigger binds the evidence
history, including each earlier readback. Each probe uses a separate intent,
operation, journal record and read-tool wake. Never choose a different subset
after a timeout or unknown write. Recover the same intent without another POST.

Follow `progress.next_probe` only after verified readback. A terminal
`progress.blocked_by=inconclusive` identifies no member. A non-null
`progress.candidate` is a diagnostic result, not a disposition: the original
red attempt stays blocked even after an exact green remainder. No probe can
promote a manifest, remove a member or stand in for human confirmation.

### Triage decision (read-only)

Only a terminal `train_pack_subset_read` with a unique supported candidate
returns `disposition_offer`. Its `failure_comparison` binds the Run, claim,
binding epoch, stop fence, board and fleet revisions, original gate, base,
policy, source generation and tag, ordered remainder and both exact proofs.
Use `disposition_offer.evolis_ask` unchanged for one native interaction. Never
reinterpret a continuation, generic free text or a probe verdict as an answer.

`train_pack_disposition_read` takes only `gate_call_id`, terminal `probe_id`
and `interaction_id`. It reopens the fixed inputs, Git proofs and journals and
requires a matching committed offer followed by one exact native question and
its first submitted answer. `hold`, `repair` and `isolate` describe the human
decision, not a write. `applied`, `ready`, `dispatchable` and
`ejection_authorized` remain false. No red Checkout, queue change or automatic
replacement Run is permitted from this read.

Only after `isolate`, `train_pack_apply_disposition` takes the same three
IDs plus `read_call_id` (the committed disposition read). It checks the
exact offer and response, replays the Git and journal proofs, then fences the
Run and the queue. A changed revision, checkpoint, dependency, promotion
owner, active front or deferred admission prevents the write. A reserved
tail cannot eject a source from underneath the front. Hold and repair do
not change the queue.

One SQLite transaction marks just the confirmed source `ejected`, preserves
its pins and edges, advances the queue revision and records an immutable
`superseded` attempt and audit. The stale selection cannot be handed off.
After loss of the response, the same four IDs read the committed result;
never substitute another answer. The original Pack stays locked; this is
not a successful triage Checkout. `new_pack_run` needs human re-entry and
a fresh full gate; `native_single` needs native single-car admission.
Neither route dispatches automatically or inherits a comparison result.

After isolation, read the current assembly board again. The old selection
remains available as stale history; its operation ID and gate receipts are
not the next admission. For an eligible pair, preview the current ordered
pins and start a separate native Pack Run. Its new trigger plan is not a CI
verdict. For a single survivor, prepare that source at the new queue revision
through the single-car gate. Only its own tested manifest may be reserved;
the ejected source is not a valid promotion anchor. If the front, pins or
revision changed, re-evaluate eligibility instead of replaying the old list.

## Local green handoff

The opt-in `evolis-train-pack` workflow links intake, assembly, gate, triage
and handoff. It does not install itself or provide a host dispatch grant.
In `pack-handoff`, both `train_pack_manifest_write` and `train_pack_readback`
accept only the accepted `triage_call_id`. They recheck the entire accepted
chain, including ordered pins, Git checkpoint, current base, original journal
and exact green first attempt. A tail behind a reserved front cannot hand off.

The queue transaction rechecks selection and assembly under its writer lock.
It commits the manifest and Run index together, without updating the dispatch
slot or legacy cache. `manifest_digest` covers the body excluding itself,
`pack_id` (its first 32 hex characters) and SQLite's `run_id` and `revision`.
On uncertain response, read first. The write receipt is never sufficient for
Checkout; only a matching readback under the same claim can pass. A changed
queue blocks reuse without erasing the historical record.

## Explicit native reservation

`dispatch` is a separate operator action. A multi-car Pack needs a completed
five-stage Run, the accepted handoff readback, and the exact installed non-Git
workflow definition. Before reserving, replay the original green evidence and
check the current queue head, source refs, version, target and Git tree. Under
the queue writer lock, compare the full preview revision (including board,
admissions and dispatch epoch), owner index and terminal Run stamp. A new
preview alone can invalidate the selection without moving the fleet revision.

The reservation retains the Pack Run digest, revision, claim and readback call
under `pack_checkout`. An identical retry reads the existing reservation; it
cannot reuse the old preview for another selection. An unbound reservation
can be released without deleting the manifest. The reservation is **not** a
promotion binding or approval. Legacy multi-car artifacts cannot create a
fresh reservation.

## Consuming the reservation

The issue-backed `evolis-release-promote` Prepare tool accepts an exact
`train_pack_id` and `target=develop` only with a pinned source in that Pack.
Intake pins the issue and connection identity of every car, not just the
anchor. Prepare compares those identities, original ordered
receipts, DAG generations, installed definitions, Pack Checkout and green
Await journal. The existing live Git checks run before binding. The local
transaction compares the entire reserved row and repeats local provenance
and claim checks before storing the owner. A retry by that same owner may
reuse the exact branch and commit; a competing owner cannot take the slot.

Draft and merge scopes include the same `train.native` provenance, including
the anchor, owner, manifest, selection, trigger and readback digests. The
claim guard reopens the evidence on subsequent authorization checks. Neither
Prepare nor an existing reservation grants approval. Ready CI, merge, fixed-tag
CD and the existing limited rollback policy remain separate checks.

For native publication the push and Draft intents carry the same owner,
Pack, head/tree and immutable promotion scope digest. A matching branch or
PR number alone does not prove a write. Lost replies require exactly the
ordered intents under the current task, claim, binding and stop revision,
plus the existing repository, PR, Draft, base and head checks. Missing
provider state after an intent is unresolved, not permission to retry.
A push-only recovery may continue to Draft creation only with the exact
remote head and a still-valid authorization. No new approval endpoint.

## POLA-241: assembly and dispatch readback (Dashboard v1 / CLI JSON)

All paths below are relative to `/api/v1/profiles/{profile}/train`.

- `GET /assembly` / `train assembly show` retains `cars` and `blocked`.
  `batches[].members` follows the server's exact car order with node and
  generation, source Run, SHA, fixed tag, no-pack policy, project, issue,
  workflow and definition digest. Do not sort or infer eligibility. Batch
  `blocked_by` describes slot/pause/native requirements, not split reasons.
  `waiting[]` gives each blocked node's identity, workflow, nullable source,
  `reason` and outstanding predecessor node IDs (`blocked_by`, all required).
- `first_batch_comparison` is a read-only comparison of the **first** ordered
  `preview_source_run_ids` and `queue_source_run_ids` in that snapshot. Compare
  lists, not sets. The queue side uses the same pinned front and deferred
  admissions as intake. `aligned` means equal nonempty lists, `empty` means
  both lists are empty; neither grants execution. Their `reason` and
  `suggested_action` are null. A missing field on older servers is unknown.
- `conflict` does not reorder the queue or relax admission. Show the first
  applicable diagnostic and guidance, not a button that mutates state:
  `unlinked_source` → `review_bindings`; `waiting_for_landing` →
  `wait_for_landing` (inspect `waiting[].blocked_by`); `ineligible_source`
  or `missing_batch` → `review_dependencies`; `different_order` →
  `review_priorities`; `different_no_pack` → `review_no_pack`;
  `different_members` → `review_batch_rules`. An unrelated legacy source
  retains its existing rules. Recording a preview is not a successful claim.
- `unavailable` has **null**, not empty, `queue_source_run_ids`:
  `tail_reserved` → `inspect_tail` via `GET /assembly-tail` (the fresh preview
  may include later arrivals); `paused` → `inspect_pause`; `unverified_front`
  → `refresh_front`. Never count a reserved predecessor as landed. After a
  policy edit refetch both views and use the new node generation and revision.
- `POST /dispatch` / `train dispatch PACK_ID --revision REV` uses **queue**
  revision, not the board revision. This remains an explicit reservation,
  not a Run launch. `status=pending_promotion` is retained. A native
  `dispatch_receipt` is read back from committed state, never from a preview.
  The same projection is in `dispatch_slot.dispatch_receipt` on `/assembly`
  and `/assembly-tail` while active. Legacy reservations have null native
  receipts; their existing slot fields remain available.
- `GET /assembly/{operation_id}` / `train assembly selection OPERATION_ID`
  is the read-only recovery path after a lost response. `dispatch_receipt`
  is null before reservation or without a matching record. Match the exact
  operation, Pack Run, pack ID, manifest and selection digests, ordered
  source IDs and base/head/tree. `queue_revision` describes the recorded
  transition, not a fresh permission. Selection `stale` refers to its original
  preview, not the validity of historical facts. The original `/operations/`
  preview receipt never changes into a dispatch receipt. Never replay a POST
  to discover state. Missing historical evidence is not proof of non-execution.

| Native status | Meaning |
| --- | --- |
| `reserved` | No promotion owner; `reason=awaiting_promotion_binding`. |
| `promotion_bound` | Exact `promotion_run_id`; `reason=awaiting_promotion_outcome`, not proof of a push, approval or merge. |
| `completed` | Recorded merge SHA and successful fixed-tag smoke. |
| `post_smoke_failed` | Merge recorded, smoke failed; recovery required. |
| `rollback_reconciled` | Original failed smoke retained with separate rollback merge SHA. Not a successful landing. |
| `released` | Reservation retired without a verified landing. |

The projection reads one local SQLite snapshot, not a live provider. It
contains no claim/approval tokens or raw journal. Legacy nullable await and
approval fields do not establish live authority. Preview remains read-only
with respect to execution; no polling action starts or approves a Workflow.

### Manual single before a retired tail (POLA-241)

After the front lands with successful smoke, read `getTrainAssembly` or
`evolis train assembly show --output json`. A non-null `previous_tail_operation_id`
links to the **historical** selection; it does not mean the next source is eligible.
Read `getTrainSelection` and `getTrainDag` at the same revision. To explicitly
move the next independent, ready source before that exact expired group, submit
`editTrainDag` as an authenticated operator with CSRF. Send `action=select_first`,
`confirm=select-single-before-tail`, a new UUID `idempotency_key`, the observed
`expected_revision`, `expected_queue_revision`, `expected_target_epoch`,
`previous_tail_operation_id`, promotion `node_id` and `generation`, and `source_run_id`.
Never send this on refresh. This is a group-level decision, not an edit to the
old selection or a generic node eligibility action.

Both planners must still put the frozen pins before that source, in order.
This action breaks FIFO ties only: it never changes priorities, removes edges,
skips a different group, or overrides line overlap, a pause or a newer active claim.
It moves the selected source to the front as `no_pack` and increments the promotion
generation. Board and queue revisions each advance once in one transaction, so the
combined revision increases by two. `resource_ref` is the chosen source. Read back
`getTrainOperation`, DAG and assembly; on conflict refresh and require a new choice.
Identical retries return the original receipt, not a second change. The CLI reads
these receipts; it does not grant write authority.

This neither prepares nor reserves the car. Prepare on the new queue revision and
request dispatch separately after the normal live checks. Keep the old tail for
audit. Re-preview, claim and assemble it anew on the landed base, then obtain fresh
CI and approval; never reuse the historical operation, build or authorization.
