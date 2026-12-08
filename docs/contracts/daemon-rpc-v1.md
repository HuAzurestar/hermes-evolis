# Evolis daemon JSON-RPC v1

The contract and codec live in `evolis.contracts.rpc`. `evolis.surfaces.daemon.server.UnixRPCServer` implements the opt-in Linux/macOS listener; importing the package starts nothing and the installed Hermes plugin still uses its existing in-process routes.

The caller supplies an absolute or relative socket path with a trusted parent path (the immediate directory must be owner-controlled and private). Keep the path short enough for the OS Unix socket address limit. The server does not overwrite an existing endpoint; after an unclean exit, an operator must verify no daemon is listening before removing a stale socket. A normal shutdown closes client connections and removes the socket. Connections are capped and incomplete reads and blocked writes time out. Connections process frames in order; a new connection starts unnegotiated. Without an injected dispatcher all non-handshake operations are denied. A dispatcher is responsible for validating tool arguments and binding calls to an authorized session; peer UID equality alone does not authorize a tool call.

`evolis.surfaces.daemon.runtime.daemon_runtime` composes the listener with a POSIX child supervisor, without loading Hermes. On exit it stops RPC ingress before terminating owned process groups and reaping direct children. This is not a general orphan reaper: children must keep their group leader alive while work is active and must not leave their group. The core does not yet provide log redirection or rotation.

The CLI can start and stop the listener, and `evolis mcp` bridges stdio discovery and invocation to it. The production catalog currently advertises only `evolis_daemon_status`: it accepts an empty object and reports that the v1 listener is responding, not that any Run or host is ready. The listener does not infer Run ownership from caller-supplied IDs. Workflow tools, authoritative host hooks, native approvals and external wakes remain unavailable over this connection until their authorization and delivery contracts are reviewed. The Dashboard runs separately. Windows named pipes are not implemented. There is no earlier wire version than v1, and no second tool-schema revision is advertised. The future push protocol must be specified separately; v1 rejects notifications.

## Opt-in Hermes client

`evolis.adapters.hermes.shim.HermesShim` is a standard-library Unix client, not the installed plugin entry point. An embedding host supplies the socket path and a private directory dedicated to that Profile and endpoint. It can use `tools()` to build a new tool snapshot, `proxy()` to forward an invocation with its original IDs, and `hook()` to receive a validated v1 decision. For tool hooks, pass `tool=(original_call_id, tool_name)`. The host remains responsible for registration and verification before applying authoritative decisions. The daemon remains responsible for tool authorization.

Only a failed connection before sending a request enables the last-good catalog or best-effort observation spooling. The spool keeps at most 32 metadata-only events; the host may call `flush_observations()` off the hot path after reconnecting. Replay cannot apply a decision and an unacknowledged observation may be replayed again. Tool invocations are never retried automatically. Existing Hermes registration, native approval, and wake delivery remain on the legacy path. Daemon dispatch and approval round-trip integration, live cutover, and `reload-plugins` verification are deferred.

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

Context requires `session_id` and `turn_id`; `run_id` is optional (32 lowercase hex characters when present). `call_id` is the original host tool-call identifier, not the JSON-RPC request ID. Turn hooks are `pre_llm_call` and `post_llm_call`; tool hooks are `pre_tool_call` and `post_tool_call`. Hook events carry metadata, not prompts, raw host facts, args, or tool outputs. Future dispatch must verify active context, bindings and authorization rather than trusting these identifiers. Listing a tool is not an execution grant. The proxy must validate arguments against the negotiated tool's contract and must not accept credentials as arguments or return them as output.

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
