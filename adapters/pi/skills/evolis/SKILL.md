---
name: evolis
description: Use when working on an Evolis Run from Pi through a connected Evolis MCP server.
---

# Evolis from Pi

Use the connected `evolis` MCP server's advertised tools and follow the current Run's Task Guide. If it is unavailable, tell the operator and stop; do not reproduce server writes through shell commands.

1. Open or resume the operator's exact Run using a confirmed issue or workflow reference. Inspect its current task and claim it before acting.
2. Work only in the Run worktree and use the claimed task's allowed tools. Report receipts and evidence from actual verification.
3. Read the committed state after checkout. If waiting for human input or external work, stop and direct the operator to the Run Dashboard. A Pi continuation is not approval of a protected action.
4. Resume the same Run only after checking its committed state and original wait. Do not blindly repeat a write after an ambiguous result.
