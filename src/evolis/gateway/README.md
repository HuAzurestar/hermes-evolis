# CI wake handoff (local slice, not an installed dispatcher)

```
GitHub -- GET --> ReleaseObserver / AwaitEngine (239)
                      | terminal result + wake_requests
                      v
ExternalAwait (251, sole WakeLease) -- Q -> R + stable delivery ID --> RunStore
                      | after CAS, acknowledge only the engine outbox
                      v
GatewayClient -- durable send intent --> one Hermes transport
                      |                        |
                      |      Continuation.consume on the original Turn route
                      |                        v
                      +--- reconcile <--- Run delivery_consumed
```

| Existing owner | Gateway boundary | What stays with that owner |
| --- | --- | --- |
| GitHub connector | `GitHubRead` as the observer `run` port for public CI GETs | exact PR, head, check attempt, business result; no writes or driver fallback |
| Promotion adapter | `GatewayClient.watch(operation_id, delivery_id, owner=...)` on committed Q, before polling | use `release_delivery_id(op)`, frozen issue URL and Profile; start and deadline remain with AwaitEngine |
| ExternalAwait | `dispatch(operation_id, message, current=..., submit=...)` inside the existing lease | select only this operation via `external_candidate`, check route/consent; both native and local resume must use the same gate |
| Hermes bridge | `submit` takes the current binding and opaque token, returns `Submission`; only a confirmed admission is accepted | session identity, opt-in and WS receipt validation, no approval response |
| Run / storage | `pending()` then `reconcile(operation_id)` at startup and after host events | Run owns consumption; do not ACK the engine, mutate a Run, or start another injector here |

`HermesWake(client, operation_id, current=..., inject=..., resume=...)` supplies
both `deliver` and `resume` to the selected operation. `current(run, finish)`
must recheck lease, host consent and `external_candidate(run, task) == finish`.
Use the Profile-pinned local resume callback, not a new unguarded CLI call.
Pass `GitHubRead(GitHubReadError)` to the selected observer only for explicit
public REST reads. Unsupported endpoints and partial pages fail closed.
The projection's `run_path` is relative to the Dashboard mount; resolve it
under the configured prefix. `owner.issue_url` is the trusted binding link.

The adapter must enroll the wait before its first poll. Do not adopt historical R
records or run an unguarded fallback. Only the lease holder may invoke dispatch;
the durable reservation also fences concurrent calls across restarts. A crash
before reservation leaves ready work for the owner; after reservation, even a
lost submit receipt permits **readback only**. A missing receipt cannot prove
non-delivery. Never use an admission or journal ACK as proof of consumption.
This is an outbox handoff, not a transaction spanning SQLite and Run JSON.

Not switched here: plugin/daemon assembly, removal of legacy I/O, numbered
storage migration coordination with POLA-234, authenticated driver selection,
live status probes and real isolated Ready PR plus live Hermes acceptance. Cut over
all wake routes for a given claim together under the existing owner lease.

With the candidate installed, `python -m unittest discover -s tests -p test_gateway_delivery.py`
uses isolated fixtures. `python tests/gateway_ci_probe.py` additionally makes
public GETs to the pinned PR #225. This checks historical CI and the closed-PR
refusal separately; only the refusal is handed to the loopback Hermes peer.
Neither probe demonstrates a live Ready transition or real Hermes admission.

## Read-only operation history

`GET /api/v1/profiles/{profile}/gateway/operations` and its `/{operation_id}`
detail accept `window_hours` (1–720, default 24) and `endpoint` (`gateway`,
`github`, `hermes`, `multica`). The id is a Profile- and source-scoped digest,
not a delivery token. Both reads recompute the rolling window. An operation is
included by its last known UTC observation; earlier steps can supply context.
Undated steps sort last and are not proof of relative order. A disappearing
row may have aged out. The list shows the newest 200; `truncated` also flags
source budgets (2,048 rows per query, 256 recent Run files / 32 MiB). `partial`
indicates incomplete evidence, e.g. an unreadable journal or a missing index.

| Source | Authority and limit |
| --- | --- |
| `gateway_operations` + `gateway_events` | Ledger state and recorded transitions; submit intent is not delivery. |
| `await_engine/awaits.sqlite3` | Last persisted CI state, selected attempt and retained errors, not every poll. Match original operation, target, start, session and scope; never use the next due time as a receipt. |
| Committed Run decisions | Delegation, waits, terminal readback, local abort, host blocks and wake registration. Pair by operation and owner, not proximity. A review execution is not a verdict. |
| `wake.sqlite3` + exact Run event files | Last attempt per transport, then independently recorded acceptance/rejection/consumption. Validate delivery, binding, Task and revision. A wake can be inspected separately as well as within its originating wait. |
| Trajectory metadata index | Exact revision observation times, Multica child spans and Hermes approval hooks. No payload reads. Pair approval events only with session, turn and tool-call identity; no inference from a later successful tool. |

This is a projection of retained evidence, not a new writer or a single
transaction across stores. Missing historical records cannot be backfilled by
GET. It does not contact a provider, probe session health, respond to an
approval, repair a database or reissue a wake. Approval responses not recorded
by the host remain unknown. Use the existing owner for recovery.

## Multica CLI handoff

| Caller | Boundary | Retained responsibility |
| --- | --- | --- |
| `multica_intake` / tracker | `profile_command` → `gateway.multica.read_json` | Validate connection, workspace, issue and thread. Standalone project discovery has no Run outbox and stays read-only. |
| Review / role delegation | `_multica_cli` → `Delivery.execute` | Reserve the existing Run write key **first**. The connector verifies the exact body, target, reviewer, execution and verdict. |
| `MulticaRuntimeObserver` | `gateway.multica_observer.observe` → `exchange` | AwaitEngine supplies the remaining deadline; the observer interprets status and heartbeat. |

`Endpoint` carries the trusted Profile and route generation through argv expansion.
The gateway owns CLI launch and transport observations, not permission to send.
Each Profile uses `evolis/gateway/multica.sqlite3`, a separate outbox available
also to the relocated plugin. Run reservation and gateway intent are ordered,
not one atomic transaction. A crash between them leaves the Run reservation
in force: recover by reading the original target, never by clearing the key.

Before invoking a write, the outbox commits `SUBMIT_INTENT` and an
`OUTCOME_UNKNOWN` state under a unique request digest. On restart a duplicate
write is refused. Subsequent full comment reads on the same route match the
exact issue and unique root body, plus receipt ID when known. A child GET
must match the staged request; a status read must match the owner and target.
A Run binding carries its owner on the local workspace value, including for
calls without a working directory. The subprocess only receives plain strings.
For unbound commands the fallback recognizes flat and nested worktree paths.
Paper review status writes and GETs share the committed parent review round;
only a committed review revision advances that slot. A child retirement also
requires explicit null parent and stage on readback.
Ambiguity or missing evidence stays unknown. A read can race a late response;
`RECONCILED` cannot regress. A transport receipt is not an execution or PASS.
The existing Gateway list/detail GETs read this journal without opening a
writer, contacting Multica or displaying arguments, bodies or stderr.
This slice adds no HTTPS driver, daemon takeover or shared installation.
