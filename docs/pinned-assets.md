# Pinned assets and v1 Run headers

Use `evolis.connectors.git.github_assets.github_asset_resolver(cache_root)` with an operator-owned, private cache directory. Resolve `github:owner/repo@<full-commit>:path` with `resolve_asset`. `resolve_version(repository, path, version)` prefers the asset-scoped tag and uses the repository tag only if the scoped tag is absent. Persist the resulting commit reference; branch names are not accepted as pins. The resolver reads Git objects, not a working checkout, and does not execute asset content.

For a pinned Skill descriptor, the asset object is the descriptor directory and the content comes from the verified upstream directory. Its `SKILL.md` and support files are returned together. No branch lookup or descriptor-body fallback is used. The descriptor's license does not cover the upstream files.

Use `load_packaged_task_guide(task_id)` for the installed YAML bytes and their distribution-version plus SHA-256 fingerprint. Profile copies may be customized and must not be attributed to packaged bytes merely because their IDs match. Use `git_asset_identities` for the verified Git references and blob/tree fingerprints; a pointer has separate `<key>` and `<key>.upstream` entries. The commit is encoded in each immutable reference.

Call `write_asset_header(store, header, assets)` before appending events to the v1 port. The caller supplies the Run's runtime, model and repository baseline. Conflicting identities are rejected; an already stored header is not amended. These APIs do not change the legacy Workflow loader or automatically migrate its live JSONL stream into SQLite. See [local Benchmark candidate export](benchmark-candidate-export.md) for the separate stdout-only export boundary.
