# Experimental PR smoke adapter (POLA-55)

This unregistered host-side example has no configured accounts or live transport. A fixture port supplies issue, PR, reviewer and delivery operations. The experiment uses Evolis's workflow loader, SessionBinding, RunStore and Checkout without changing or registering production tools.

Run the entirely local regression from the checkout root:

```sh
PYTHONPATH="$PWD/src" python -m unittest discover -s tests -p test_multica_pr_smoke_recovery.py -v
```

Call `Driver(root, port).run()` with a fresh, private fixture root and a fixture Git repository at `root/fixture`. Restart with `Driver(root, port).run(resume=True)` using that same root and the same fixture configuration. Do not use the example to repair a run created by the old adapter: those starts have no durable request marker.

Before sending the review, the driver commits the original Call ID and exact request text, which includes the Run ID and Call ID. A restart reads that operation and, if its outcome is unknown, looks up the original reviewer run and thread without reposting. The reviewer run must match the issue, workspace, reviewer, and exact original trigger text. A unique direct reviewer reply must explicitly approve the exact PR head and contain verification evidence. Inconclusive evidence leaves the run unchanged with merge and close locked; retry the read later, not the write.

If the original tool finish was lost, the driver records a distinct adapter-local reconciliation linked to the original Call ID and claim. The original lookup stays `unknown`; only a successful Checkout referencing the reconciliation unlocks the next stage. A committed receipt can be used after another process restart without another reviewer read. This adapter never retries an unknown write in another stage or takes over a run from another controller.

The port remains responsible for checking the live target and approvals at the time of any external write. In particular, merge must use a head guard for the reviewed SHA, and close must verify the landed commit. A local test receipt is not authorization for a live write.
