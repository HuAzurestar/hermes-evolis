# Pack CI preflight (local only)

`train_pack_gate_plan` is a read-only tool for `evolis-train-pack` / `pack-gate`.
It takes **only** the `assembly_call_id` selected by the successful `pack-assemble`
Checkout. A matching tree from a different call is not enough. A conflict goes to
`train_pack_gate_read` instead. This stage is exercised in an isolated three-task
workflow; it does not install a complete Pack workflow or enable hosted CI.

The project declaration is `.evolis/train-ci.json` at the exact `develop` base.
Example for a project that already has a dedicated workflow:

```json
{
  "provider": "github_actions",
  "provider_workflow": "pack.yml",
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

## Correlating an initial Actions attempt (isolated tests only)

`match_attempt` is a pure check, not a provider reader. Its inputs are the
host plan, a trusted pin for that exact trigger (workflow ID, branch, run ID,
attempt, pre-trigger high-water run ID and UTC `not_before`), the run detail,
all jobs for that attempt and the Git commit object (`sha`, `tree.sha`).
A run name or matching head alone cannot establish a pin. The host must obtain
and persist the pin independently; no pin or verdict is accepted via tool input.

Only the first attempt of a fresh dispatch qualifies. A rerun, even with a
matching attempt number supplied in all three records, is not a new dispatch.
The complete distinct job set must agree with the completed run. Exact success
and failure produce correlation data; absent, inconsistent, pending, cancelled
or skipped checks produce no match. The caller cannot infer a pass or a failure
from no match. Synthetic rows exercise this boundary, not an installed observer,
Await, triage or authorization path. `actions_receipt_required` still applies.
