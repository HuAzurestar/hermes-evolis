"""Host capability discovery and tier-specific entry points."""

from collections.abc import Callable, Iterable
from enum import IntEnum
from typing import Literal, Protocol

from .payloads import JsonObject, JsonValue

__all__ = ['HostAdapter', 'HostCapability', 'HostTier', 'Tier2HostAdapter',
           'Tier3HostAdapter', 'host_tier']

HostCapability = Literal['mcp', 'hooks', 'resume', 'native_prompt', 'approval_events']


class HostTier(IntEnum):
    MCP = 1
    HOOKS_AND_RESUME = 2
    NATIVE_PROMPT_AND_APPROVAL = 3


def host_tier(capabilities: Iterable[HostCapability]) -> HostTier | None:
    """Return the highest complete tier, or None without baseline MCP."""
    offered = frozenset(capabilities)
    if 'mcp' not in offered:
        return None
    if not {'hooks', 'resume'} <= offered:
        return HostTier.MCP
    if not {'native_prompt', 'approval_events'} <= offered:
        return HostTier.HOOKS_AND_RESUME
    return HostTier.NATIVE_PROMPT_AND_APPROVAL


class HostAdapter(Protocol):
    """Tier 1 baseline. Capability flags advertise support, not authorization."""

    @property
    def capabilities(self) -> frozenset[HostCapability]: ...

    def call_mcp(self, tool: str, arguments: JsonObject) -> JsonValue: ...


class Tier2HostAdapter(HostAdapter, Protocol):
    """A host advertising MCP, hooks and same-session resume."""

    def register_hook(
        self, event: str, callback: Callable[[JsonObject], None],
    ) -> Callable[[], None]:
        """Register a hook and return its unsubscribe function."""
        ...

    def resume(self, session_id: str, message: str) -> None: ...


class Tier3HostAdapter(Tier2HostAdapter, Protocol):
    """Tier 2 plus native prompts and approval event delivery."""

    def native_prompt(self, session_id: str, prompt: JsonObject) -> JsonValue: ...

    def subscribe_approval_events(
        self, session_id: str, callback: Callable[[JsonObject], None],
    ) -> Callable[[], None]:
        """Subscribe to approval events and return an unsubscribe function."""
        ...
