"""Claude Code host capabilities and explicit same-session resume."""

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID

from evolis.ports.host import HostCapability, Tier2HostAdapter
from evolis.ports.payloads import JsonObject, JsonValue

__all__ = ['ClaudeCodeAdapter', 'ResumeCommand', 'session_uuid']

_SESSION = re.compile(r'[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}')


def session_uuid(value: object) -> str:
    if not isinstance(value, str) or not _SESSION.fullmatch(value):
        raise ValueError('Expected a Claude Code session UUID.')
    return str(UUID(value))


@dataclass(frozen=True)
class ResumeCommand:
    argv: tuple[str, ...]
    cwd: Path
    stdin: str = field(repr=False)


class ClaudeCodeAdapter(Tier2HostAdapter):
    """Configured per workspace; callers own session binding and authorization."""

    def __init__(self, executable: Path, workspace: Path,
                 mcp_call: Callable[[str, JsonObject], JsonValue] | None = None,
                 resume_runner: Callable[[ResumeCommand], None] | None = None):
        if not executable.is_absolute() or not workspace.is_absolute():
            raise ValueError('Claude Code executable and workspace must be absolute paths.')
        self.executable = executable
        self.workspace = workspace
        self.mcp_call = mcp_call
        self.resume_runner = resume_runner
        self.callbacks: dict[str, list[Callable[[JsonObject], None]]] = {}

    @property
    def capabilities(self) -> frozenset[HostCapability]:
        return frozenset({'mcp', 'hooks', 'resume', 'approval_events'})

    def call_mcp(self, tool: str, arguments: JsonObject) -> JsonValue:
        if self.mcp_call is None:
            raise RuntimeError('Claude Code MCP transport is not configured.')
        return self.mcp_call(tool, arguments)

    def register_hook(self, event: str, callback: Callable[[JsonObject], None]) -> Callable[[], None]:
        callbacks = self.callbacks.setdefault(event, [])
        def registration(payload: JsonObject) -> None:
            callback(payload)

        callbacks.append(registration)

        def unsubscribe() -> None:
            if registration in callbacks:
                callbacks.remove(registration)

        return unsubscribe

    def emit_hook(self, event: str, payload: JsonObject) -> None:
        """Deliver metadata in an embedding process; command Hooks use RPC instead."""
        for callback in tuple(self.callbacks.get(event, ())):
            callback(dict(payload))

    def resume(self, session_id: str, message: str) -> None:
        session = session_uuid(session_id)
        if not message.strip():
            raise ValueError('A continuation message is required.')
        if self.resume_runner is None:
            raise RuntimeError('Claude Code resume runner is not configured.')
        self.resume_runner(ResumeCommand((str(self.executable), '--resume', session, '--print'),
                                         self.workspace, message))
