# Trajectory and redacted friction Dataset v1 (POLA-188)

`src/evolis/ports/trajectory.py` is the Python contract. This is additive: the existing `evolis.trajectory` recorder and its `evolis.trajectory/v1` and `/v2` JSONL formats are unchanged. New v1 records use distinct schema names. This freeze does not implement detectors, an exporter, a storage adapter, migrations, or a new CLI.

## Store and run header

`TrajectoryStore` is the port for writing/reading `RunHeader` and appending/iterating a run's `TrajectoryEvent` records in append order. Reading an unknown header returns `None`; iterating an unknown run is empty. The event's `run_id` links it to its header, not to repository authorization. Callers validate records before writing; the port does not prescribe a backend or start a recorder.

A header has `schema: evolis.trajectory_run_header/v1`, `run_id`, `repository` (repository identity, not a checkout selector), `sha` (run's recorded commit), and `prompt_fp` (null if unavailable). Its `experiment_vector` contains `asset_refs` (asset key to versioned reference), `fingerprints` (asset key to content fingerprint), `runtime`, `model` (null if unavailable), `tier` (integer 1–3), and `baseline` (repository key to baseline commit). `work_snapshot.repositories` separately maps active repository keys to `head_sha` and optional `branch` and `dirty`; the snapshot SHA describes the checkout and need not equal the experiment baseline.

All commit fields use full lowercase Git object IDs (40 hex characters for SHA-1 or 64 for SHA-256). Both maps preserve distinct repository keys. At v0.4 execution entry, call `RunHeader.validate_v04_execution()` (or `WorkSnapshot.validate_v04_execution()` when validating the snapshot alone). Only one active checkout, keyed by `primary`, is allowed. The baseline map can retain references to other repositories; parsing a record does not authorize executing against it.

## Event envelope

| Field | Meaning |
| --- | --- |
| `schema` | `evolis.trajectory_event/v1` |
| `run_id`, `turn_id`, `tool_call_id` | Run ID required; turn/call IDs are null when not applicable or unknown. Do not infer missing IDs. |
| `event_type` | Required event identifier; this envelope does not restrict ordinary event kinds to the diagnostic kinds below. |
| `ts` | Timezone-aware timestamp, serialized in UTC. |
| `host_runtime`, `model_id` | Host and model identifiers if reported. |
| `tokens` | Null or an object with `input`, `output`, `cache_read`, `cache_write`, `reasoning`. Counts are nonnegative integers or null. Input excludes cache buckets; reasoning is part of output and is not priced twice. Null is not zero. |
| `cost` | Null if unavailable, otherwise `{usd, source}`: a finite nonnegative USD amount and a pricing/measurement source identifier. |
| `account_label` | A non-secret label, not a credential or authorization reference; null when unavailable. |
| `error_class` | One of `network_transient`, `host_approval`, `state_desync`, `idle_spin`, `validation_contract`, `model_provider`, `timeout`, `permission_policy`; null when not applicable or unclassified. |
| `friction_code` | Required on `friction_detected`, absent or null on every other kind. |
| `duration_ms` | Optional nonnegative integer duration, such as a measured human wait. |

Diagnostic observations have separate event types: `friction_detected`, `budget_guard_triggered`, `human_wait_span`, `host_approval_event`, `delivery_lifecycle`, `secret_used`, `human_decision`. They are not aliases for error classes or evidence that an approval was granted. No secret material, raw prompt, tool payload, or decision text belongs in this envelope. `friction_detected` carries one of `F1`–`F7`; `F4` is long hang and `F7` is false-running. The other codes are reserved here without assigning meanings or defining detector thresholds.

## Redacted YAML Dataset

The document is a plain YAML mapping with `schema: evolis.friction_dataset/v1` and `cases` (possibly empty). Each case contains a nonempty list of observations. An observation carries a diagnostic `event_type`, `offset_ms` relative to the case origin, and only the optional `duration_ms`, `error_class`, `friction_code` fields above. Offsets are nonnegative and nondecreasing within the case. A dataset can hold observations that are not themselves friction detections, without turning them into friction labels.

```yaml
schema: evolis.friction_dataset/v1
cases:
  - events:
      - event_type: friction_detected
        offset_ms: 120000
        friction_code: F4
      - event_type: human_decision
        offset_ms: 180000
```

An exporter must construct these rows from an explicit allowlist; it must not dump the trajectory or try to scrub arbitrary text with regexes. Omit original IDs, absolute timestamps, repository/commit/asset information, model/account metadata, secret and grant information, and all free text, payloads and credential material. Array position suffices for local case/event identity. Strict validation rejects extra keys even in nested rows and rejects unknown diagnostic kinds/codes. The shape does not by itself guarantee anonymity: review whether timing and event sequences can identify a case before sharing. Consumers should use a safe YAML loader with duplicate keys disabled and validate the resulting mapping with `FrictionDataset.model_validate`; emit JSON-compatible values with `model_dump(mode='json', exclude_none=True)` for YAML serialization.
