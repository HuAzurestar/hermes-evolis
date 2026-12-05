# Scoped vault and Grant core (POLA-202)

This is an internal foundation, not a credential cutover. Existing GitHub, Multica and Dashboard credential paths are unchanged. No agent-facing management tools or CLI commands are added here.

- `core.secrets.env_secrets` supports exact `profile`, `project` and `run` slots with no automatic fallback in the scoped API. Management returns names and scope only. The trusted operator boundary must validate project ownership. Rekey reseals the index and all entries before replacing the vault; switching to a keyfile requires explicit opt-in. Rekey and revoke do not erase old backups or rotate the service credential itself.
- `core.secrets.grants.GrantStore` binds approved requests to a Profile and exact live claim, tracks TTL and spend, and exposes explicit revocation fences. Callers must derive claims and policies from trusted Run state, verify the human approval receipt, and serialize use with claim changes. A grant ID is not a credential.
- Each committed spend is appended to the existing A5 audit table before credential resolution; the typed result is a separate append, linked by grant and use number. A crash may leave an attempted use with no result. Audit records do not contain credential values or child output.
- `core.secrets.redaction.erase_exact` erases raw literal values from decoded JSON text and keys before publication. On a key collision the caller must suppress the entire result. It does not decode transformed values; do not expose untrusted child output or assume later log scrubbing can repair an earlier leak.

Integration still needs an operator-only approval path, static tool/workflow wiring, Task/Run lifecycle hooks, trusted consumers and trajectory events, operator CLI commands, and migration of the old token configuration. Those paths require separate end-to-end verification before claiming the original acceptance criteria.
