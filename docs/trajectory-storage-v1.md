# Trajectory schema v1 storage and statistics

`SQLiteTrajectoryStore.for_profile(root)` uses the A5 Profile database and BlobStore. Write a frozen `RunHeader` before appending events; repeat writes of an identical header and snapshot are idempotent. Optional caller-sanitized requirement snapshots and payloads are stored separately by SHA-256; normal queries never open blobs. Human decision, host approval and secret-use events accept no payload. Do not include plaintext credentials, raw prompts, tool output, or decision text in v1 metadata.

The shared `ingest_host_event` boundary accepts normalized `hermes`, `claude_code`, `pi`, and `multica:<agent>` records. The adapter must establish Run identity and source before calling it. The store immediately persists normalized observations, including F1–F7 and diagnostic event kinds. It does not detect these conditions itself. Existing JSONL recording remains unchanged. Live host producers, daemon wiring, and detector enforcement are verified separately in adapter and integration work; tests here exercise all four sources through the same SQLite schema.

The internal daemon helper `ingest_daemon_event(profile_root, payload)` accepts the existing JSON-ready `TrajectoryEvent` envelope, not raw RPC parameters. Dispatch must independently establish Run attribution and project only non-secret metadata. The helper writes no blob and returns `{"recorded": true}` after an append, or `{"recorded": false, "reason": "missing_run_header"}` if the v1 header does not exist. A legacy Run alone is not a trajectory header, and ingestion never creates one or changes Run state. An invalid envelope is rejected; an observation is not a permission, approval, or wake decision.

Catalog lookup is by exact provider and model, within the published rate scope recorded by the YAML snapshot. Adapter-reported cost takes precedence. Incomplete usage or unmatched price leaves `cost` null; explicit zero usage is distinct. For pricing, cache counts are disjoint from input and reasoning is already included in output.

`summarize_statistics` consumes selected Runs and their v1 events. Run-level KPIs are grouped by declared workflow, experiment model and runtime. Event cost/error totals instead use workflow ownership and observed event model/runtime so child activity is not attributed to the parent model. Cost totals are known subtotals, with reported priced and unpriced usage counts. `account_label` is not exposed. Missing data makes affected ratios null rather than zero; F7 counts distinct observed Runs, not proof that no unobserved false-running state exists.

```sh
evolis trajectory export-friction --profile-root /path/to/profile > friction.yaml
```

The export projects only allowlisted diagnostic fields into the frozen `evolis.friction_dataset/v1` schema and validates the result before serialization. No payloads, IDs, labels or absolute timestamps leave the Profile. Relative timing and sequences can still identify a Run; review the dataset before sharing it.
