# Dashboard API v1

This is a wire contract, not a running API. The legacy Dashboard and its form
routes are unchanged. The [OpenAPI 3.1 document](dashboard-openapi.v1.json)
is generated from `src/evolis/contracts/dashboard.py`.

All paths below are relative to `/api/v1/profiles/{profile}`. A Profile name
is not a path; Run IDs are 32 lowercase hexadecimal characters.

| Method | Path | Operation ID | Purpose |
| --- | --- | --- | --- |
| GET | `/runs` | `listRuns` | Filtered, paginated committed Runs |
| GET | `/runs/{run_id}` | `getRun` | Run revision, task state, and visible pending interaction |
| GET | `/runs/{run_id}/trajectory/tree` | `getTrajectoryTree` | Narrated nodes in parent-first order; `parent_id: null` marks a root |
| GET | `/runs/{run_id}/trajectory/events` | `listTrajectoryEvents` | Redacted raw event timeline, oldest first with event ID breaking timestamp ties |
| GET | `/insights` | `getInsights` | Profile health KPIs, optionally bounded by `since` (inclusive) and `until` (exclusive) |
| POST | `/runs/{run_id}/interactions/{interaction_id}/answer` | `answerInteraction` | Commit an approval or input response |
| GET | `/system` | `getSystem` | Safe Profile, version, access mode and health summary |
| GET | `/events` | `subscribeInvalidations` | Same-origin SSE invalidations; not a trajectory endpoint |

## Read semantics

- Lists return `{items, next_cursor}`. A `null` cursor ends pagination. Treat
  cursors as opaque, reuse the same resource and filters, and request the first
  page again to refresh. The default limit is 50 (allowed range 1–200).
- Run sorting defaults to active first then newest creation. The other sorts
  use newest creation or last update; missing timestamps sort last within a
  group, and ties use ascending Run ID. Filters intersect. `active` and
  `completed` match their control states; `inactive` matches all other control
  states. `state` filters by Task state, independently of control state.
- Timestamps are RFC 3339 with an offset. Omitted Insights bounds are open;
  an inverted or empty window is invalid. The `HealthInsights` payload includes
  observed Runs, completion rate, friction-free first-pass rate, friction
  density, waste rate, and silent false Run count. Rates are fractions, not
  percentages. Rates and density are `null` when not computable; a measured
  zero is `0`. KPI derivation belongs to the trajectory/statistics boundary.
- “Raw” means the redacted event-level view, not raw stored data. Public DTOs
  are allowlists, not copies of Run snapshots. Do not expose prompts, tool
  arguments/results, payload references, secret values or secret-entry forms,
  host session metadata, tokens, credentials, or local paths. Free-text fields
  such as labels and interaction reasons must be safe for display. Unknown
  event kinds are allowed; render a generic label rather than failing.

## Access and writes

The operator API is same-origin on loopback. A tailnet preview is separately
scoped and read-only; the API must not widen that preview's authorization or
expose operational or production data. Preview must omit pending interactions
(`null`) and may disable entire reads/streams. No cross-origin credentialed access.

The one mutation is operator-only: require the exact expected `Origin`,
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

Non-success API results use `{code, message}` with a safe display message;
branch on status or `code`, never on message text. `400` means invalid input,
`403` forbidden, `404` absent resource, `409` stale state, `413` oversized
body, `415` wrong media type, `500` internal error, `503` unavailable service.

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
artifacts to regenerated output without rewriting them. The Dashboard and Pi
workspace packages are scaffolds only: no UI, HTTP router, or Pi adapter is
started by these commands.
