"""Standalone composition of the local listener and owned process groups."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from .children import ChildSupervisor
from .server import Dispatch, UnixRPCServer

__all__ = ['daemon_runtime']


@asynccontextmanager
async def daemon_runtime(path: Path, *, dispatch: Dispatch | None = None,
                         grace_seconds: float = 1.0) -> AsyncIterator[ChildSupervisor]:
    """Close RPC ingress and active sessions before stopping owned children."""
    children = ChildSupervisor(grace_seconds=grace_seconds)
    try:
        async with UnixRPCServer(path, dispatch=dispatch):
            yield children
    finally:
        await children.close()
