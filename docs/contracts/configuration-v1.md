# Evolis configuration and secrets v1

These schemas are additive. They do not introduce a new config loader, change the existing routing order, read or migrate vault data, or enable a daemon. Configuration contains references and policy, never credential values.

## Configuration

`evolis.contracts.config.EvolisConfig` describes the optional Profile-root `evolis.yaml` (POLA-182/POLA-201). An empty mapping is valid; no daemon or project file is required. The model does not select or create a Profile, launch Hermes, bind a listener, enable a wake fallback, or change secret storage. Existing CLI, `.env`, Profile, and preview loaders are unchanged.

```yaml
profile: evolis
hermes_python: null   # optional path override for HERMES_PYTHON
hermes_tui_dir: null  # optional path override for HERMES_TUI_DIR
dashboard:
  listen_host: 127.0.0.1
  listen_port: 8765
  exposure_mode: local
allow_local_cli_wake: false
secret_allow_keyfile: false
daemon:
  connect_timeout_ms: 500
  request_timeout_ms: 5000
```

Resolve per field in descending priority: explicit CLI override, recognized environment override, YAML, then the built-in default. `resolve_config` takes already-parsed mappings, not filenames, argv, or ambient environment. Pass only explicitly supplied CLI values, with the same nesting and field names as YAML; the original flat daemon-only CLI mapping is also supported. Lists replace rather than append. The environment names below are recognized by this resolver; this does not add environment support to existing runtime commands.

| Field | Environment override |
| --- | --- |
| `profile` | `EVOLIS_PROFILE` |
| `hermes_python`, `hermes_tui_dir` | `HERMES_PYTHON`, `HERMES_TUI_DIR` |
| `dashboard.listen_host`, `dashboard.listen_port`, `dashboard.exposure_mode` | `EVOLIS_DASHBOARD_LISTEN_HOST`, `EVOLIS_DASHBOARD_LISTEN_PORT`, `EVOLIS_DASHBOARD_EXPOSURE_MODE` |
| `dashboard.public_origin`, `dashboard.base_path`, `dashboard.allow_tailscale_users` | `EVOLIS_DASHBOARD_PUBLIC_ORIGIN`, `EVOLIS_DASHBOARD_BASE_PATH`, `EVOLIS_DASHBOARD_ALLOW_TAILSCALE_USERS` |
| `allow_local_cli_wake`, `secret_allow_keyfile` | `EVOLIS_ALLOW_LOCAL_CLI_WAKE`, `EVOLIS_SECRET_ALLOW_KEYFILE` |
| `daemon.connect_timeout_ms`, `daemon.request_timeout_ms` | `EVOLIS_DAEMON_CONNECT_TIMEOUT_MS`, `EVOLIS_DAEMON_REQUEST_TIMEOUT_MS` |

Environment integers are ASCII decimal strings; booleans are `0` or `1`; the login list is comma-separated without spaces (empty string means an empty list). YAML and CLI use native integer, boolean and list values. Dashboard ports are `0..65535` (`0` chooses a free local port); daemon timeouts are `1..120000` ms. Unknown YAML/CLI fields and malformed recognized overrides are errors, even if a higher layer supplies that field. Unrelated environment variables and credential values (including `EVOLIS_SECRET_MASTER_KEY`) are not consumed. A file-reading consumer must use a safe YAML parser and reject duplicate/merge keys; it must not log raw documents or raw validation errors.

The Dashboard defaults to loopback-only `local`. The `tailscale_serve` and `tailscale_direct` modes describe the existing [disposable, read-only tailnet preview](../dashboard-tailnet-preview.md), not public sharing or production exposure. They require `public_origin` (HTTPS on a dedicated tailnet port other than 443) and an explicit `allow_tailscale_users` list; `base_path` is optional. Local mode does not accept remote preview settings. Validation operates on the combined settings and does not prove port availability, fixture ownership, live identity, or reachability. Only changes to the Dashboard listen address, listen port, or remote exposure mode require a Dashboard restart under this contract. This does not implement a watcher or live reconfiguration.

`ProjectsConfig` describes Profile-owned `evolis/projects.yaml`, with the same fields as the existing `evolis/projects.json` registry. Configure exactly one; the existing loader reports ambiguity if both are present. No default project, routing rules, or host policy is mandatory. Omit `default_project` if there is no default; explicit `null` is invalid. For the registry wire format use `model_dump(by_alias=True)` or `model_dump_json(by_alias=True)`, which preserve the `global` name and omit nested fields whose absence is meaningful. Pass `exclude_unset=True` as well to avoid emitting defaults.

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
