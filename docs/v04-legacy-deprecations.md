# Evolis v0.4 compatibility freeze

These paths stay available in v0.4; do not add features or new consumers to them. Removal is planned for v0.5.

| Legacy path | Replacement / timing |
| --- | --- |
| Exact-hash recognition of pre-receipt Hermes installs | Upgrade the old install to v0.4 before upgrading further. Do not add ordinary release hashes. |
| `TEST_REPO_DIR` / `WORKSPACE_ROOT` fallback and the launcher's current-directory `.env` | Migrate with `evolis config migrate` when the v0.4 configuration rollout (POLA-201) makes it available. Existing precedence is unchanged. |
| `evolis dashboard --profile` and `--platform-preview` | Omit the flags. Choose a Profile in the Dashboard; the workflow console is on by default in Profile mode. |
| `/trajectory?view=legacy` | Use Insights (`/trajectory`), including under a Profile prefix. |
| `/requests` | Keep the service-level and hooks-only views unchanged until the React System panel takes over live service diagnostics (POLA-193). Then add the deprecation banner; keep a hooks-only diagnostics entry until it has a replacement. |
| HTML pages replaced by React | Move only pages that have actually switched to React under `/legacy`, with a visible v0.5 removal banner. Keep the original URLs as the HTML fallback if no frontend bundle is available. The current baseline has no switched pages; do not add a blanket alias. |
