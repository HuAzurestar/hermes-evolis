# Evolis configuration and secrets v1

These schemas are additive. They do not introduce a new config loader, change the existing routing order, read or migrate vault data, or enable a daemon. Configuration contains references and policy, never credential values.

## Configuration

`evolis.contracts.config.EvolisConfig` describes the optional Profile-root `evolis.yaml`. An empty mapping is valid; no daemon or project file is required by this contract.

```yaml
daemon:
  connect_timeout_ms: 500
  request_timeout_ms: 5000
```

Resolve per field in descending priority: explicit CLI override, recognized environment override, YAML, then the built-in default. `resolve_config` accepts already-parsed mappings, not filenames or ambient environment. Its CLI mapping uses the YAML field names under `daemon` (passed directly as the `cli` argument); env keys are `EVOLIS_DAEMON_CONNECT_TIMEOUT_MS` and `EVOLIS_DAEMON_REQUEST_TIMEOUT_MS`. Environment values are ASCII decimal strings. YAML and CLI must supply real integer values in `1..120000`. Unknown YAML/CLI fields and malformed recognized overrides are errors, not fallback. Unrelated environment variables are ignored. A file-reading consumer must use a safe YAML parser and reject duplicate/merge keys; it must not log raw documents or raw validation errors.

`ProjectsConfig` describes Profile-owned `evolis/projects.yaml`, with the same fields as the existing `evolis/projects.json` registry. Configure exactly one; the existing loader reports ambiguity if both are present. No default project, routing rules, or host policy is mandatory.

```yaml
projects:
  demo:
    repositories:
      app: example/app
    defaults:
      repositories: app
    match:
      issue_prefix: DEMO
      label: [demo-app, demo-docs]
default_project: demo
```

An explicit project or `default_project` must name a registered entry. `match` accepts `multica_project_id`, `issue_prefix`, `title_prefix`, and `label` using a string or nonempty list per field; any criterion may qualify the project. The model reuses POLA-213 validation, not its routing code. Repository slugs must be present in the trusted Profile repository registry (`require_registered` checks its case-folded keys); aliases must resolve within the selected project. Ambiguous routing is not authorization to choose arbitrarily. For existing priority and fallback behavior see [Project context](../project-context.md#automatic-repository-selection-pola-213). The registry can describe many repositories, but v0.4 execution selects only one active repository, keyed `primary`. Registration, routing and snapshot data do not confer merge or execution permissions.

At Run creation, freeze the selected project/repository, resolved nonsecret Workflow configuration, and applicable Host policy and references; later config edits affect new Runs, not an existing Run's routing or snapshot. Snapshot secret references only, never values. Check live grants and any required live delivery authorization at use time.

## Secret authorization metadata

`evolis.contracts.secrets` describes grant requests, approval receipts, public errors, and auditing. The active authenticated Profile owns every grant. The scope identifies where the secret is stored, not how widely the grant may be used:

| Storage scope | Secret lookup subject |
| --- | --- |
| `profile` | Current Profile |
| `project` | Registered `project` in the current Profile |
| `run` | Exact `run_id` |

Every request binds the exact `run_id`, `task`, `tool`, and logical `secret` name, an aware `expires_at` (normalized to UTC), and positive `max_uses`. Authorize the request against the effective Task claim. The `SecretGrant` receipt binds a `grant_id` to that request after explicit initial human approval. A receipt or identifier is not a bearer credential. A trusted consumer must verify the actual Profile, project, Run, Task claim and tool context; pin the grant to the declared secret; check expiry, revocation and remaining uses atomically with consumption; and revoke automatically when the Task ends or is revised, or when the Run ends. A new claim cannot reuse the old grant even when its Task name is identical.

A Task must statically declare the logical names it needs in `requires_secrets` and allowlist the specific tool consuming them. Neither declaration is itself approval. Only a trusted, registered tool consumer can resolve material; no plaintext in agent context, prompts, tool arguments/results, ordinary terminal or shell commands, generic child environments, snapshots, or logs. Storage and injection still belong to the existing vault/trusted executor boundary; this contract implements neither. Do not log submissions or raw structured validation errors.

`SecretError` contains only a stable code: `approval_required`, `grant_not_found`, `scope_mismatch`, `expired`, `revoked`, `uses_exhausted`, `not_declared`, `tool_not_allowed`, or `secret_unavailable`. A successful consumption emits `SecretUsed`: `event: secret_used`, `grant_id`, `scope`, actual `run_id`, `task`, `tool`, logical `secret`, aware `used_at`, and one-based `use_number`. Errors, audit events, and receipts carry no material, secret fingerprints, arbitrary diagnostic text, or subprocess output.
