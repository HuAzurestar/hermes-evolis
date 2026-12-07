# Pi extension: daemon RPC v1 fixture

From the workspace root, run `pnpm install --frozen-lockfile`, `pnpm typecheck`,
`pnpm --filter @evolis/pi-extension lint`, and
`pnpm --filter @evolis/pi-extension test`. The tests use a disposable Unix
socket and boot pinned Pi in RPC mode without a model call.

With an explicitly trusted test listener, load the extension using
`EVOLIS_PI_SOCKET=/absolute/path/to/socket pi -e adapters/pi/extension/src/index.ts`.
The socket must have mode `0600` and live in a private directory owned by the
current user. Keep its path within the OS Unix socket length limit. Without the
variable the extension is inert.

Tool call and result hooks send only v1 observation metadata. Before Pi settles,
an authorized `post_llm_call` prompt may request one more provider call per agent
run. An unavailable or unsupported decision does not inject a continuation.
The fixture does not authorize operations against a real Run.

Frozen v1 does not carry parent tool relationships, usage, UI waits, or host wake
commands. This adapter neither invents wire fields nor substitutes observations
for persisted trajectories. Production MCP, dispatcher integration, telemetry,
and daemon-driven Pi session wake are outside this slice.
