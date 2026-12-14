"""Read-only Hermes approval ingress. No host response or retry capability."""

from collections.abc import Callable
from typing import Protocol

__all__ = ['observe_approval_requests']


class _HookPort(Protocol):
    def register_hook(self, name: str, callback: Callable[..., None], /) -> object: ...


def observe_approval_requests(host: _HookPort, start: Callable[..., None], request: Callable[..., None]) -> None:
    """Pair a tool's original owner with the actual host prompt, independently of tracing."""
    host.register_hook('pre_tool_call', start)
    host.register_hook('pre_approval_request', request)
