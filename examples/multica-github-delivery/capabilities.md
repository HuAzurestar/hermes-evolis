# Delivery capabilities and asynchronous recovery

The Evolis registry is a narrow, task-scoped delivery adapter, not the complete GitHub or Multica API. CLI availability is not a Task capability or authorization to write.

| Platform operation | Current delivery workflow | Recovery / additional coverage |
| --- | --- | --- |
| Git: read refs, fetch, validate candidate, push | `evolis_github_prepare`, `evolis_github_candidate`, `evolis_github_push` | Exact ref/head readback. An absent Run branch permits one create-only retry after a typed spawn failure or settled timeout under the same claim, unchanged base, and same head. An unknown legacy receipt, new owner, other head, nonzero exit or an outstanding write does not authorize replay. |
| Git: general ref create/update/delete and pull | No generic write tool. Push can create only the Run ref; prepare fetches a pinned commit. | Test each verb on disposable refs, with expected-old-SHA guards and independent readback. Avoid treating a worktree removal as a remote ref deletion. |
| GitHub: Draft PR and review/merge | `evolis_github_draft`, `evolis_github_verify_merge`; automated ready/merge only for the exact opted-in smoke fixture. | Draft readback by head/base/Run marker; merged commit and Git tree readback. Ordinary merge, checks, and merge-queue waits are not subscribed by this workflow. |
| GitHub: PR/issue comments and reviews | No general Evolis API for these operations or subscriptions. | Separate bounded reads and explicit comment writes from waits for an expected reply/check, keyed to the original object, author, exact revision where applicable, and cursor. |
| Multica: issue and status/assignment | `evolis_multica_issue_bind`, `evolis_multica_issue_read`, `evolis_multica_issue_details` read an authorized issue; no generic issue mutation. | Identify workspace and issue before every operation. Assigning, mentioning and changing status can produce a separate Run; the mutation receipt is not subsequent execution completion. |
| Multica: comments, Run status and wakeups | `evolis_multica_review_request`, `evolis_multica_review_await`, `evolis_multica_review_read` implement the exact original review thread. | Do not replay an unknown comment write. Match trigger, agent, Run and scoped result. Comment CRUD, wakeup administration, and arbitrary subscriptions are not exposed by the delivery workflow. |

## Completion delivery

On a capable, consenting host, both the child lifecycle and Multica observer save a stable delivery ID at `Q → R` and use the same Evolis completion supervisor. The authorized original session consumes a single scoped continuation, reads the original result, and performs normal Checkout. Without child lifecycle recovery or a transport route, preserve the operation rather than launching a replacement.

Transport scheduling and actual consumption are separate. A scheduling refusal by one process must not delay a serving owner; the same completion ID can be retried and consumed only once. The current plugin uses the host’s keyed next-turn injection. Native in-turn steering is a separate transport capability; any future implementation must preserve durable next-turn fallback and must not use a user message, target a different execution generation, or bypass Checkout.

For verification, use a fresh scoped issue and an isolated base and source ref, instrument the Windows Dashboard, verify the native `Q → R` transition, completion delivery and Checkout, and independently check remote refs and worktree cleanup. A component transport double cannot establish the route on Windows.
