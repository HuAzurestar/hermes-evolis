# Cross-process I/O inventory (POLA-255, batch 1)

Run the inventory from the checkout; it parses source without importing or running Evolis:

```sh
python scripts/cross_process_inventory.py --ref HEAD
python scripts/cross_process_inventory.py             # review local edits before committing
```

The JSON lists transport families, source paths, qualified owners, lines, APIs, normalized AST fingerprints, and proposed gateway ownership. Import findings represent access to a transport capability, not proof of a connection. Multiple sites can implement one endpoint. The scanner tracks statically identifiable library calls, aliases and direct handle use conservatively; it is not a Python runtime sandbox. Treat ambiguous transport entries as review prompts, not as production reachability or actual runtime receipts. SQLite connects are tracked conservatively; the next table identifies which known sites read an external owner's database as opposed to an Evolis-owned store. Pure `evolis.ports`/`contracts` imports, router declarations, ordinary filesystem data reads and local thread scheduling are not transports in themselves.

## Entrypoints, callers and ownership

Paths in this table are relative to `src/evolis/`. Current and proposed owners differ; none of these paths are moved in this batch.

| Direction and caller | Current path / protocol | Scope, timeout/retry, state and effect | Proposed boundary |
| --- | --- | --- | --- |
| CLI / installation | `surfaces/cli/{cli,bootstrap,up_command,daemon_commands}.py`; child launches, local RPC and stdio | Profile setup and daemon lifecycle; can start a process and modify local installation/Profile; command-specific deadlines and error handling | Lifecycle transport and RPC; CLI still parses and renders |
| Hermes → plugin | `_plugin/__init__.py`, `_plugin/host_signals.py`, `adapters/hermes/trajectory_hermes.py`; in-process host callbacks | Host session/turn; synchronous observation and decisions; no network transport timeout for registration; can advance Run and write telemetry | Inventory as inbound host boundary; keep event interpretation in the adapter |
| Hermes → shim → daemon | `adapters/hermes/shim.py`, `surfaces/daemon/{client,server,unix_socket}.py`; Unix RPC | Profile-local socket/credentials; handler-specific deadlines and possible dispatch side effects; binding/ownership are not transport delivery | Gateway inbound listener and thin client; no dispatcher switch here |
| Claude Code → `evolis hook` → daemon | `surfaces/cli/hook_command.py`, `adapters/claude_code/{hooks,rpc_client,spool}.py`; stdio, Unix RPC, SQLite spool | `PostToolUse` observes and spools on temporary unavailability; later successful send replays one event. `Stop` asks once and reports unavailable without applying a continuation. RPC client defaults to 250 ms. Profile/session and event ID scope | Gateway inbound framing/RPC and observation spool; decision ownership stays with adapter/daemon |
| MCP host → `evolis mcp` → daemon | `surfaces/cli/daemon_commands.py`, `adapters/mcp_generic/stdio.py`, `surfaces/daemon/client.py`; framed stdio and Unix RPC | Session-scoped tool-list/tool-call proxy; daemon client defaults to 30 seconds; tool calls can write Run state; proxy delivery is not approval | Gateway inbound framing and transport; keep schema and tool authorization outside transport |
| Browser / old plugin relay → Dashboard | `surfaces/daemon/dashboard_worker.py`, `surfaces/dashboard_api/{transport,routes,stream}.py`, `surfaces/dashboard/dashboard.py`, `_plugin/__init__.py`; HTTP/SSE and legacy `POST /events` | Loopback/profile; daemon-owned thread or existing foreground hosting; legacy telemetry may be recorded; API mutations can affect Runs; Uvicorn graceful shutdown default here is five seconds, not a request deadline | Gateway inbound listener; keep route/schema/auth logic and business effects with their owners |
| Evolis → Hermes | `adapters/hermes/{gateway_bridge,external_wake_cli,hermes_runtime}.py`; WebSocket and CLI | Host/Profile lanes; operation-specific timeout policies; wake, answer and session operations can write remote state | Gateway WebSocket and process transports; adapter retains host semantics |
| Evolis → process probe / external store | `_plugin/host_signals.py`, `surfaces/dashboard_api/read_turn_lease.py`; `sqlite3` Hermes `state.db` in read-only mode and `os.kill(pid, 0)` | Session/host lease read only; SQLite timeout 50 ms (plugin) or 5 ms (Dashboard); signal zero is an existence check, not a cancellation | Gateway probe and external state readers |
| Evolis → Git / GitHub / Multica | `connectors/{git,github,multica}/`, `core/await_engine/provider_io.py`; CLI execution and HTTPS where implemented | Repository/workspace/Run; operation-specific deadlines, retries and evidence. Observations are distinct from writes such as push, merge and issue changes | Gateway process/HTTP; connector retains service operations and effect semantics |
| Credential verification subprocess | `core/secrets/secret_executor.py`; Python child with embedded read-only GitHub HTTPS | Approved credential consumer; HTTPS connect timeout 8 s, child timeout 12 s. The static launch site covers the subprocess; the child payload is not a standalone Python module in the scan | Gateway process and HTTP transport later; do not capture credentials or expand the approved consumer |

For the Windows continuation, compare the originally documented POLA-232 source (`29611a4a1ed1dcac1f9a6b24daf728950c2ef5cc`) and the later local candidate (`75a7379f11ec75eb18832d45622d5c915f1d49eb`) using `--ref`. These objects are reference material, not a production observation, and do not feed the POLA-255 allowlist. In particular, named pipe and Windows process lifecycle require their own runtime evidence when migrated.

## Ratchet

The architecture guard scans `src/evolis/` only for `cross_process_io`. Inside the exact `src/evolis/gateway/` subtree it permits transport operations, not production dependencies on `tests/` or `scripts/`. Imports of those packages, statically recognizable fixture launch paths, unresolved dynamic code loading and symlinked production sources are hard failures. Test files outside the package are not scanned or added as exemptions; other architecture rules retain their previous scope.

The identity combines source path, lexical owner, site kind, canonical API, normalized AST digest and a duplicate occurrence number. CI independently compares source against the committed baseline and that baseline against the trusted PR base. For a pre-rule base, the guard derives the ceiling from that commit's immutable production source only. Once the key has landed, even an empty list is authoritative. When a site is migrated or removed, delete its corresponding entries; do not refresh the list from the candidate. Use the existing `EVOLIS_QUALITY_BASE_REF` CI input locally to check the second comparison.

Later migrations must select drivers by Profile configuration, reconcile unknown write outcomes without resending, separate health from operation results, and preserve one resident Evolis process per Profile. This batch does not change daemon assembly, scheduling, host configuration, or production transport ownership.
