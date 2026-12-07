# Pi compatibility

| Host | Release CI pin | Node.js | Tier 1 | Tier 2 |
| --- | --- | --- | --- | --- |
| `@earendil-works/pi-coding-agent` | `1.8.0` | `>=22.19.0` | Built-in stdio MCP; Evolis server pending | Unix RPC v1 fixture on macOS/Linux |

Pi 1.8.0 was the stable npm version at the start of POLA-198. Update the workspace pin and repeat the host smoke test when upgrading.

## Tier 1: built-in MCP (no extension)

These instructions require an Evolis build that exposes `evolis mcp`. Check `evolis mcp --help` first. If it is absent, stop: the existing Hermes tool route is not an MCP server.

```sh
pi mcp add evolis -- evolis mcp
pi mcp list
pi
```

Copy `skills/evolis/SKILL.md` to `~/.pi/agent/skills/evolis/SKILL.md` or `.pi/skills/evolis/SKILL.md` in a trusted project, then restart Pi or use `/reload`. Use the server under the name `evolis` and the tool names it actually advertises. Start with an isolated Evolis Profile and a harmless local workflow. Check its committed state after each checkout; if it waits for input, use the Run Dashboard and verify the recorded answer before resuming. Listing an MCP server does not verify this flow.

## Tier 2: opt-in fixture adapter

See [extension/README.md](extension/README.md). This slice does not install or start the daemon, wire a production dispatcher, persist trajectories/usage or UI waits, or deliver daemon wakes.
