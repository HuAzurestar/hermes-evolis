# Evolis v0.4 contract freeze (POLA-188)

These interfaces are the shared boundary for parallel v0.4 development. They are additive: this freeze does not activate a new daemon, replace the current Dashboard, migrate data, or change repository routing. `MemoryBackend` and the public `Topology` / `Train` configuration are not frozen.

| Boundary | Source of truth |
| --- | --- |
| Host, tracker, VCS, workflow/node execution, delegation, trajectory, cost | `src/evolis/ports/` |
| Local daemon and host proxy | [JSON-RPC v1](daemon-rpc-v1.md) |
| Dashboard and client generation | [Dashboard API v1](dashboard-v1.md), [OpenAPI](dashboard-openapi.v1.json) |
| Config and secret authorization | [Configuration and secrets v1](configuration-v1.md) |
| Trajectory and redacted friction data | [Trajectory v1](trajectory-v1.md) |

## Single repository, extensible shapes

`WorkItem` can describe multiple repositories, branches and pull requests; those collections are tracker data, not authority to choose a checkout. VCS operations are explicitly scoped by `repo_key`, and trajectory baselines are mappings keyed by repository. The v0.4 active execution policy accepts only the `primary` repository, so the execution limit does not require flattening the wire format or discarding linked tracker resources.

## SQLite migration reservations

This numbering is for the new shared SQLite store only, not the existing trajectory index or its `user_version`. POLA-192 owns the initial migration runner and `001`; this freeze ships no migration SQL.

| Reserved IDs | Owner |
| --- | --- |
| `001`–`009` | Shared storage foundation |
| `010`–`019` | Daemon |
| `020`–`029` | Trajectory and statistics |
| `030`–`039` | Merge train |
| `040`–`049` | Secrets and grants |

These ranges are planning reservations, not executable migration IDs. The shipped [SQLite runner](../sqlite-storage.md#migration-contract) requires consecutive four-digit IDs, starting with `0001_foundation.sql`. Allocate the next consecutive ID at integration, regardless of module range. Activating sparse ranges would require a separate contract change and runner support; a `user_version` high-water mark alone cannot identify which out-of-order IDs were applied. Never edit or renumber an already-shipped migration.
