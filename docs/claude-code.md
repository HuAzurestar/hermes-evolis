# Claude Code Tier 2 adapter (opt-in preview)

This slice is for adapter integration against a fixture dispatcher over Unix RPC v1 on macOS/Linux. It does not ship a production dispatcher, permission events, MCP proxy, trajectory writes, or automatic resumption. No Claude settings are installed or changed automatically; existing Hermes entry points remain unchanged.

## Hook configuration template

For a disposable project, merge this into `.claude/settings.local.json` after replacing the paths. Use the installed Evolis executable and an explicitly trusted local socket under an owner-only directory (the socket must be `0600`). Keep socket paths short. Use a separate private spool directory per socket/Profile. Do not enable this against a shared or unverified daemon.

```json
{
  "hooks": {
    "Stop": [{"hooks": [{"type": "command", "timeout": 3,
      "command": "/absolute/path/evolis hook Stop --socket /private/evolis/rpc.sock --spool /private/evolis/claude-spool"}]}],
    "PostToolUse": [{"hooks": [{"type": "command", "timeout": 3,
      "command": "/absolute/path/evolis hook PostToolUse --socket /private/evolis/rpc.sock --spool /private/evolis/claude-spool"}]}]
  }
}
```

- `PostToolUse` sends only the session identifier, tool-call identifier and tool name as an observe-only `post_tool_call`. It does not send inputs, outputs, transcript paths, prompts or working directories. Unavailable transport allows the host to continue and attempts to retain the latest 128 observations. A later successful observation attempts to replay one oldest record after sending the current event. Delivery is best effort, potentially duplicated after an ambiguous disconnect; observations may not apply decisions.
- `Stop` maps to `post_llm_call`; an intercept may block the current Stop once. A subsequent Stop with `stop_hook_active` is allowed to settle. Unavailable or unsupported decisions emit a diagnostic and do not start any continuation. A hook response cannot launch a process or grant a permission.
- Claude does not provide an Evolis-bound turn identifier in these Hook payloads. The adapter uses the tool-use ID for observation correlation and a generated event ID for Stop. Neither is proof of an active Run binding. A production dispatcher must establish that binding separately.
- `ClaudeCodeAdapter.resume` accepts a verified session UUID and continuation text from its caller. It hands the configured `claude --resume <session-id> --print` argv, workspace and stdin text to an explicitly supplied runner. It fails if no runner is configured and never retries automatically. Production process supervision and routing Q-state wakes or human replies to that runner are not wired. No option to bypass host approvals is provided.

## MCP and Skill templates for later integration

Do not enable this `.mcp.json` entry until the installed profile actually provides `evolis mcp` and the daemon owns authorization:

```json
{"mcpServers":{"evolis":{"type":"stdio","command":"/absolute/path/evolis","args":["mcp"]}}}
```

Example `.claude/skills/evolis/SKILL.md` for that integration:

```markdown
---
name: evolis
description: Use for work in an authorized Evolis Run.
---

Use the configured Evolis MCP tools only when available. On entry, read the
current Run and its Task Guide. Claim the current Task before acting. Work in
its designated workspace, attach observed evidence, and verify each Checkout
receipt. When asked to wait for a person, stop and use the authorized Dashboard
interaction. Never substitute a permission prompt, tool result, or Hook event
for a human decision. If MCP is unavailable, report that and stop Evolis work.
```

Upstream interfaces: [Hooks reference](https://code.claude.com/docs/en/hooks) and [CLI reference](https://code.claude.com/docs/en/cli-reference). Fixture tests do not establish compatibility with a live Claude Code session.
