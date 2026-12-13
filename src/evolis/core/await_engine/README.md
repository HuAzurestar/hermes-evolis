# AwaitEngine composition contract

- Register `GitHubCIObserver` as `github_ci` and an authorized `MulticaRuntimeObserver` as
  `multica_runtime` with `register_await_observers(registry, observers)`. The engine has no
  host imports and performs no provider writes. Run synchronous probes off the host event loop.
- The host supplies a stable Await ID, its trusted Run/claim/session scope, and the exact target.
  GitHub takes `repository`, `pr_number`, `head_sha`, optionally `run_id` and `not_before`
  (GitHub UTC `YYYY-MM-DDTHH:MM:SSZ`, for a fresh CI start on an unchanged head). Multica uses
  the frozen issue binding and `runtime_id`, optionally `condition`: `runtime_online`,
  `issue_done`, `child_done` (`child_id`), or `reply` (`thread_id` and `reply_id`, or `author_id`
  and `after`). Use a pinned `run_id` when same-head Actions histories are ambiguous.
- `trigger` writes the spec before its first observation; retrying that ID never resets the
  deadline or replaces the target. `store.due(now)` lists IDs to pass to `poll` after restart.
  Terminal readbacks and pending wake requests are written in one revision-checked transaction.
- `pending_wakes` is an outbox read, not a lease or a remote success receipt. The unique host
  dispatcher fences by Run/claim/session. For promotion, verified handoff means the Run ledger
  has committed the exact result and stable delivery ID together with Q → R. Only then may the
  owner ACK the journal. That ACK is neither host admission nor `delivery_consumed` by a Turn.
  The Run, journal and host wake database do not share a transaction. Recovery reconstructs a
  missing journal row from the original Q target, start and deadlines, reuses terminal evidence
  without polling again, and matches the committed result before repairing a missing ACK.
  A disconnected non-detached session keeps Q and its terminal outbox until reconnect. An
  accepted native delivery awaits consumption under the original ID, not a second injection.
  Fenced requests are archived with reason and Run revision, not acknowledged as successes.
  Stop never grants resume: only an explicit provider resume fence can reuse the original
  observation under the same claim. Unrecognized owners remain pending for investigation.
  Neither acknowledgement nor retirement erases the readback or authorizes a provider write.
- Native Q/idle-budget transitions, ownership checks, and Gateway WS consumption are provided
  by the host integration (POLA-231), not by the independent journal.
