# Inspect and migrate Profile configuration

`evolis config show --profile <name>` (or `--profile-root <directory>`) reports the effective non-secret values and their sources. Explicit CLI values override recognized process variables; those override `evolis.yaml`, then built-in defaults. `--profile-root` always wins as the directory selection. A value in the selected Profile's YAML cannot redirect the caller to a different directory. Credential fields in the report indicate presence only.

`evolis config migrate --profile-root <directory>` converts recognized non-secret settings from that Profile's `.env` and moves the legacy project registry from `evolis/projects.json` to `evolis/projects.yaml`. It saves the old registry as `evolis/projects.json.bak`; it never overwrites a destination. To import an old checkout-local `.env`, explicitly pass `--env-file <path>`. Normal launcher startup does not load the current directory's `.env`.

Use `{}` to clear all Profile overrides; an empty or comment-only YAML file is invalid and leaves the last valid snapshot in effect.

The local CLI wake fallback is off by default. To opt in, set `allow_local_cli_wake: true` in the selected Profile's `evolis.yaml`. The plugin uses its current valid snapshot for each fallback attempt; malformed edits leave the last valid snapshot in effect. The deprecated `EVOLIS_ALLOW_LOCAL_CLI_WAKE` process override still takes precedence (`1` enables, `0` disables). Neither setting authorizes a wake on its own: the existing consent, session and delivery checks still apply.

Migration leaves the original `.env`, tokens, vault, and integrations unchanged. Keep the current credential source until each integration supports and has verified the replacement. Do not configure both registry formats. The project registry can register multiple candidates; a v0.4 Run admits only one repository. See the [configuration contract](contracts/configuration-v1.md) for field names and the [Workflow configuration](workflow-config.md) for repository-level landing overrides.
