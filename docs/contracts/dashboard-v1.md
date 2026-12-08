# Dashboard API v1

`evolis dashboard` serves this API alongside the legacy HTML and form routes
on the same loopback listener (port 8765 by default). `/openapi.json` serves
the frozen [OpenAPI 3.1 document](dashboard-openapi.v1.json) generated from
`src/evolis/contracts/dashboard.py`. The separate Tailscale read-only preview
does not serve v1. Profile-scoped operator mutations use the existing trusted
operator proxy and its scoped CSRF token. Without a trusted daemon supervisor,
restart reports `503`; it never invokes an arbitrary local process.

All paths below are relative to `/api/v1/profiles/{profile}`. A Profile name
is not a path; Run IDs are 32 lowercase hexadecimal characters.

| Method | Path | Operation ID | Purpose |
| --- | --- | --- | --- |
| GET | `/runs` | `listRuns` | Filtered, paginated committed Runs |
| GET | `/runs/{run_id}` | `getRun` | Latest or exact committed Run revision, activity, task state and visible wait details |
| GET | `/runs/{run_id}/trajectory/tree` | `getTrajectoryTree` | Narrated nodes in parent-first order; `parent_id: null` marks a root |
| GET | `/runs/{run_id}/trajectory/events` | `listTrajectoryEvents` | Redacted raw event timeline, oldest first with event ID breaking timestamp ties |
| GET | `/insights` | `getInsights` | Profile health KPIs, breakdowns and friction hotspots, optionally bounded by `since` (inclusive) and `until` (exclusive) |
| POST | `/runs/{run_id}/interactions/{interaction_id}/answer` | `answerInteraction` | Commit an approval or input response |
| GET | `/system` | `getSystem` | Safe Profile, version, access mode and service status |
| GET | `/release-notice` | `getReleaseNotice` | Cached, read-only CLI version notification |
| POST | `/system/restart` | `restartDaemon` | Request local daemon restart (operator only) |
| GET | `/events` | `subscribeInvalidations` | Same-origin SSE invalidations; not a trajectory endpoint |

## Read semantics

- Lists return `{items, next_cursor}`. A `null` cursor ends pagination. Treat
  cursors as opaque, reuse the same resource and filters, and request the first
  page again to refresh. The default limit is 50 (allowed range 1–200).
- Run sorting defaults to actively progressing Runs first, then newest creation. The other sorts
  use newest creation or last update; missing timestamps sort last within a
  group, and ties use ascending Run ID. Filters intersect. `active` matches
  `activity: active`; `completed` matches `control_state: completed`; `inactive`
  matches the remainder. `state` filters independently by Task state.
- `control_state` records persisted control state; `activity` describes observed
  progress. A false-running (F7) projection is `awaiting_human` if blocked on a
  human, otherwise `stalled`, never `active`. An ended session with a pending
  wake has `control_state: session_ended`, `activity: pending_wake`, and is not
  active. `wait_cause` is a safe diagnostic (`host_approval_timeout`,
  `ci_not_triggered`, or `work_budget_exhausted`), or `null` when unknown or inapplicable.
  A budget pause is awaiting human recovery, not an approval.
  For the Evolis heat-test approval preflight, `ci_not_triggered` means a
  successful Release CI lookup found zero workflow runs for the reviewed head.
  It displays as `stalled`, not as a pending approval; a later observation can
  supersede it. Pending or failing checks and provider read failures are not
  evidence of zero runs.
- `queued_delegation` is a nullable detail for Task state `Q`: safe target label,
  elapsed wait in milliseconds from the current queued delegation's start, and
  number of retries (excluding the first attempt). The optional link value is
  the canonical Multica issue URL from the configured connection, after scope
  and visibility checks; otherwise return `null`. Never forward URL userinfo,
  query strings, fragments, or unverified links from logs or tool data.
- Timestamps are RFC 3339 with an offset. Omitted Insights bounds are open;
  an inverted or empty window is invalid. The `HealthInsights` payload includes
  observed Runs, completion rate, friction-free first-pass rate, friction
  density, waste rate, and silent false Run count. Rates are fractions, not
  percentages. Rates and density are `null` when not computable; a measured
  zero is `0`. `breakdowns` use the same KPIs per workflow, model, and agent
  runtime. `error_classes` count observations using the eight trajectory error
  classes, and `friction_codes` count detections using F1–F7. The two dimensions
  are independent. Each `hotspots` row groups detections by the composite
  `(repository, workflow, task, subtype)` key. `task` is null for Run-level
  detections; `subtype` is a safe detector-defined label. Aggregate only
  observations visible to the caller; omit absent buckets and use `[]` when
  nothing is observed. Do not use account or host identifiers as grouping keys.
  Each `drilldown` entry is a visible `{run_id, revision}`: fetch
  `/runs/{run_id}?revision=<revision>` in the same Profile. Return `404` if that
  revision is missing or not visible, never silently substitute a newer revision.
  `pending_interaction` is `null` on historical revisions. KPI derivation belongs
  to the trajectory/statistics boundary.
- “Raw” means the redacted event-level view, not raw stored data. Public DTOs
  are allowlists, not copies of Run snapshots. Do not expose prompts, tool
  arguments/results, payload references, secret values or secret-entry forms,
  host session metadata, tokens, credentials, or local paths. Free-text fields
  such as labels and interaction reasons must be safe for display. Unknown
  event kinds are allowed; render a generic label rather than failing.
- System status exposes daemon state/version, a typed list of subprocess
  states/versions, numeric Dashboard/preview ports, typed config errors and an
  operator-only `restart_required` flag. Unknown or withheld scalar status is
  `null`; use `[]` for unavailable or withheld lists. Do not expose PID, argv,
  bind addresses, socket/config paths, env values, or raw diagnostics.
- The release notice reports `current_version`, `checking`, and a nullable
  `update` with `channel` (`stable` or `preview`) and `version`. The highest
  version strictly newer than the running CLI is shown; heat-test releases are
  not checked. No notice is shown when the comparison fails or finds nothing
  newer. The first read and later reads after a 15-minute cooldown can start
  one bounded, asynchronous lookup per listener. The Dashboard polls only to
  display the result. Neither the read nor the notice installs or restarts anything.

## Access and writes

The operator API is same-origin on loopback. A tailnet preview is separately
scoped and read-only; the API must not widen that preview's authorization or
expose operational or production data. Preview must return `null` for pending
interactions, queued delegations, wait causes, daemon and restart status, and
`[]` for subprocesses, ports and config errors. It may disable entire
reads/streams. No cross-origin credentialed access.

Both mutations are operator-only: require loopback, Profile operator scope, the exact expected `Origin`,
`Content-Type: application/json`, and a valid operator-bound `X-Evolis-CSRF`
header. The CSRF header does not grant operator access. No GET mutates state.

An answer is either `kind: approval` with `decision: approve | decline`, or
`kind: input` with an `answers` map keyed by zero-based question index. Text and
single-select questions take one value; multi-select questions can take more.
Validate known questions, required answers, choices and `allow_other` against
the current offer. Enforce the path interaction ID, body claim ID, kind, and
`expected_revision` against the committed Run in the same transaction as the
answer. A stale, expired or already answered interaction returns `409`; the
first committed answer is retained. A receipt reports the resulting revision,
not success of any downstream action.

For a one-click restart, send `{"component":"daemon"}`. The implementation must
hand off only that fixed Profile component to a trusted local supervisor (no
client-selected process, command, arguments, or config edits). `202` with
`{"component":"daemon","status":"accepted"}` means the request was accepted,
not that the daemon restarted or is healthy. Refetch `/system` to observe status.
An in-progress restart returns `409`; an unavailable supervisor returns `503`.
Do not automatically retry after a disconnect or timeout.

Non-success API results use `{code, message}` with a safe display message;
branch on status or `code`, never on message text. `400` means invalid input,
`403` forbidden, `404` absent resource, `409` stale state or restart in progress, `413` oversized
body, `415` wrong media type, `500` internal error, `503` unavailable service.
Validate JSON with strict wire DTOs: no scalar coercion, non-finite numbers or
unknown fields. Decode timestamps from JSON strings, not numeric epochs. Never
return or log raw validator records (including embedded input values).

## Invalidation stream

`text/event-stream` sends `event: invalidate` with one JSON `Invalidation`
object in `data`. `run_id` is set for `run` and `trajectory`, and `null` for
Profile-level resources. These are refetch hints, not authoritative data or
mutation receipts. There is no replay; refetch visible views after reconnect.
A preview stream may emit hints only for resources visible in that preview.

## Regenerate and verify

From the repository root, use an activated Python environment with the editable
package installed, Node.js (verified with Node 24), and pnpm 12.15.0:

```sh
python -m pip install -e .
pnpm install --frozen-lockfile
pnpm run generate:dashboard
pnpm run check:dashboard
pnpm run typecheck
python -m unittest discover -s tests -p 'test_v04_dashboard_contract.py' -v
```

Check both the OpenAPI JSON and `web/src/generated/dashboard-api.v1.ts` into
version control. Do not edit either directly. `check:dashboard` compares both
artifacts to regenerated output without rewriting them. These commands do not
start the Dashboard listener or a Pi adapter.
