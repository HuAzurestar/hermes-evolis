# Evolis daemon JSON-RPC v1

The contract and codec live in `evolis.contracts.rpc`. `evolis.surfaces.daemon.server.UnixRPCServer` implements the opt-in Linux/macOS listener; importing the package starts nothing and the managed macOS plugin registers a daemon client rather than a second Run owner.

The caller supplies an absolute or relative socket path with a trusted parent path (the immediate directory must be owner-controlled and private). Keep the path short enough for the OS Unix socket address limit. The server does not overwrite an existing endpoint; after an unclean exit, an operator must verify no daemon is listening before removing a stale socket. A normal shutdown closes client connections and removes the socket. Connections are capped and incomplete reads and blocked writes time out. Connections process frames in order; a new connection starts unnegotiated. Without an injected dispatcher all non-handshake operations are denied. A dispatcher is responsible for validating tool arguments and binding calls to an authorized session; peer UID equality alone does not authorize a tool call.

`evolis.surfaces.daemon.runtime.daemon_runtime` composes the listener with a POSIX child supervisor, without loading Hermes. On exit it stops RPC ingress before terminating owned process groups and reaping direct children. This is not a general orphan reaper: children must keep their group leader alive while work is active and must not leave their group. The core does not yet provide log redirection or rotation.

## macOS business owner and cutover

`evolis hook` and `evolis mcp` use the existing Profile lifecycle controller. Cold start happens before sending the operation, not in response to an ambiguous write. `evolis_daemon_status` remains a transport probe, not evidence of business ownership. The remaining catalog is collected from the same registration function that supplies the host tools. MCP correlation IDs do not make an MCP process a main Hermes Session. Without a grant only status, workflow discovery, an empty unbound Run listing and non-authoritative Hook observations are available. An arbitrary caller cannot reconnect, claim, infer a Run from a session ID, or approve a protected action.

| Source | Destination | Owner / receipt |
| --- | --- | --- |
| Managed plugin | private `rpc.sock` → production dispatcher | Verify Profile, parent context, route and original call IDs on the host. Use one registered schema/handler pair in the daemon. |
| Native events and Guide middleware | `host.forward` → registered handlers | `kind`, `name`, `session_id`, `route`, worker capability and optional turn/call/submission IDs, selected `facts`; response `output`. No provider history is needed for Guide restoration. |
| Run / Checkout / continuation | Profile SessionBinding, RunStore and observations | Claim and binding fences, not a transport receipt, determine progress. Native call IDs are reserved before mutation. Read the original Run on ambiguous loss. |
| External waits / child results | resident supervisor → native host callback or configured local Gateway | The existing `wake.lease` kernel lock spans dispatch, reconciliation and shutdown. Read pending operations, do not relaunch. Native acceptance is not consumption. |
| Diagnostic projection | existing Gateway history and System readers | Display persisted, redacted observations separately from current worker reachability. Never put routes, capability files, prompt text or tool arguments into history. |

The `evolis up` diagnostic checks only RPC readiness. Read `X-Evolis-Daemon-Owner` and `X-Evolis-Daemon-Ingress` on the Profile System response for a live worker: missing is unknown, not zero. A bad initial Profile configuration leaves diagnostics available but business operations disabled. The worker retries configuration loading without using fallback settings. Repairing the configuration allows the same worker to acquire ownership.

The native channel is a local trust boundary, not a sandbox against arbitrary code executing as the Profile owner. The host retains delegated-child and viewer checks. Its private callback link is separate from command ingress so a synchronous continuation can obtain the host's admission response. The resident worker never treats an unconfirmed send as a refusal that permits automatic fallback. Dashboard interaction remains the fallback without a verified foreground surface. Live interaction and wake capabilities must not be inferred from catalog availability.

For an operator-controlled upgrade, drain the previous host first, preserve the original Profile and its Run, wake and Await records, install matching CLI/plugin assets, then start the worker and reload the host. A pre-cutover plugin installation or a competing live lease prevents business activation; do not force an unlock. Verify the owner and the original Run before proceeding. After a conflict clears, stop and start the standby worker and reconnect the host. For rollback, drain and stop the worker before restoring the legacy host. Never run the two delivery supervisors by hand or delete a receipt to obtain a retry. These instructions do not authorize changing a shared deployment. Windows named pipes and WSL are outside this change.

## Hermes client

`evolis.adapters.hermes.shim.HermesShim` is a standard-library Unix client, not the installed plugin entry point. An embedding host supplies the socket path and a private directory dedicated to that Profile and endpoint. It can use `tools()` to build a new tool snapshot, `proxy()` to forward an invocation with its original IDs, and `hook()` to receive a validated v1 decision. For tool hooks, pass `tool=(original_call_id, tool_name)`. The host remains responsible for registration and verification before applying authoritative decisions. The daemon remains responsible for tool authorization.

Only a failed connection before sending a request enables the last-good catalog or best-effort observation spooling. The spool keeps at most 32 metadata-only events; the host may call `flush_observations()` off the hot path after reconnecting. Replay cannot apply a decision and an unacknowledged observation may be replayed again. Tool invocations are never retried automatically. The managed host uses `forward()` for its authenticated calls; no capability or user content may be cached in the metadata spool.

## Transport and negotiation

- Local IPC only. On Unix use a Profile-owned Unix domain socket in a private directory, with socket mode `0600` and a peer UID check against the daemon owner. On Windows use a local named pipe with an owner-only ACL and remote clients rejected. A path, request ID, session ID, or Run ID is not authentication. No TCP fallback.
- Each frame is one UTF-8 JSON object followed by LF (`\n`), at most 1,048,576 bytes including the delimiter. Embedded newlines must be escaped. No CR, BOM, duplicate keys, non-finite numbers, batches, or notifications. The receiver must enforce the limit before buffering an unbounded line.
- Every request has exactly `jsonrpc: "2.0"`, `id`, `method`, and `params`. IDs are nonempty bounded strings without whitespace/control characters or integers in the JSON safe-integer range; they are unique among outstanding requests on a connection. A response has `jsonrpc`, the same typed `id`, and exactly one of `result` or `error`. A `null` response ID is reserved for parse and invalid-request errors when correlation is unavailable.
- The first request on each connection is `handshake` with `{"versions":[1]}`; a successful result is `{"version":1}`. Only an offered and implemented version may be selected. v1 is the first daemon version; there is no implicit v0. No overlap yields `-32002` and no negotiated session. Non-handshake requests before negotiation yield `-32001`; reconnects negotiate again. Future implementations supporting v1 must speak this exact contract when selecting 1. Clients predating daemon RPC keep their existing in-process entry points; do not silently reinterpret rejected v1 requests as legacy calls.

## Methods

| Method | `params` | `result` |
| --- | --- | --- |
| `handshake` | `versions`: nonempty array of positive integer versions | `version`: integer `1` |
| `hook.event` | Context plus `hook`, optional `observe_only` (default `false`); tool hooks also require `call_id` and `tool_name` | One Hook Decision below |
| `tool.list` | Context | `tools`: array of `name`, `description`, `input_schema` (JSON Schema object) |
| `tool.proxy` | `context` (Context plus required `call_id`), `name`, `arguments` (JSON object) | `output`: validated, public JSON tool result |

Context requires `session_id` and `turn_id`; `run_id` is optional (32 lowercase hex characters when present). `call_id` is the original host tool-call identifier, not the JSON-RPC request ID. Turn hooks are `pre_llm_call` and `post_llm_call`; tool hooks are `pre_tool_call` and `post_tool_call`. Hook events carry metadata, not prompts, raw host facts, args, or tool outputs. Only the native adapter supplies `capability` and `route` from the Profile-private channel and host context; `tool.proxy` and decision hooks check them before business execution. Neither field is part of the model tool schema. Listing a tool is not an execution grant. The proxy must validate arguments against the negotiated tool's contract and must not accept credentials as arguments or return them as output.

| Hook Decision | Extra fields | Meaning |
| --- | --- | --- |
| `{"decision":"pass"}` | none | Continue normally |
| `{"decision":"intercept",...}` | `reason` | Stop the normal path and present a safe reason |
| `{"decision":"resume",...}` | `continuation_id` | Resume the identified continuation after host verification |
| `{"decision":"prompt",...}` | `prompt` | Deliver an approved prompt through the host, not a shell or executable |

Observe-only events can only receive `pass`. When offline, a host may spool their nonsecret metadata for bounded best-effort observation and allow the original operation to continue. Replayed observations cannot apply a decision. Never treat a missing authoritative decision as `pass`; surface unavailability and do not proceed with daemon-controlled work. Tool listing/proxy failures surface as errors, not empty successes, and must not fall back to an unverified tool or automatically resend a potentially mutating call after an ambiguous disconnect. This document specifies host behavior; the codec does not implement spooling, authorization, transport, or retries.

## Errors

Errors have exactly `code` and the fixed `message` below; there is no `data` field. Do not include raw input, validator messages, exceptions, credentials, or subprocess output in diagnostics.

| Code | Message |
| --- | --- |
| `-32700` | Parse error |
| `-32600` | Invalid request |
| `-32601` | Method not found |
| `-32602` | Invalid params |
| `-32603` | Internal error |
| `-32001` | Handshake required |
| `-32002` | Unsupported protocol version |
| `-32003` | Daemon unavailable |
| `-32004` | Tool not allowed |
| `-32005` | Tool execution failed |
