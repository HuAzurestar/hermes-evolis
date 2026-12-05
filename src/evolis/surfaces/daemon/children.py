"""POSIX subprocess ownership for the daemon, independent of RPC transport."""

from __future__ import annotations

import asyncio
import math
import os
import signal
import sys
from collections.abc import Mapping, Sequence
from contextlib import suppress

__all__ = ["ChildProcess", "ChildSupervisor"]

_REAP_INTERVAL = 0.05


def _spawn(argv: tuple[str, ...], env: Mapping[str, str] | None) -> int:
    actions = [
        (os.POSIX_SPAWN_OPEN, 0, os.devnull, os.O_RDONLY, 0),
        (os.POSIX_SPAWN_OPEN, 1, os.devnull, os.O_WRONLY, 0),
        (os.POSIX_SPAWN_DUP2, 1, 2),
    ]
    return os.posix_spawn(
        argv[0], argv, dict(env) if env is not None else {},
        file_actions=actions, setpgroup=0, setsigmask=(), setsigdef=(signal.SIGTERM, signal.SIGPIPE),
    )


class ChildProcess:
    """Read-only status and a cancellation-safe wait for a direct child."""

    def __init__(self, pid: int, exited: asyncio.Future[int]) -> None:
        self._pid = pid
        self._exited = exited

    @property
    def pid(self) -> int:
        return self._pid

    @property
    def returncode(self) -> int | None:
        return self._exited.result() if self._exited.done() else None

    async def wait(self) -> int:
        return await asyncio.shield(self._exited)


class ChildSupervisor:
    """Own direct children on one asyncio loop until they are reaped.

    Each child starts a new process group. On close, groups still
    owned by the supervisor get TERM and then KILL after the configured grace.
    A normally reaped leader's group is no longer owned: its numeric PGID can
    be reused. Children must keep their leader alive while their work is active;
    processes that leave the group are not supervised. Children must remain
    signalable by the daemon, which must not reap them through any other path.
    """

    def __init__(self, *, grace_seconds: float = 1.0) -> None:
        if os.name != "posix":
            raise NotImplementedError("ChildSupervisor requires POSIX")
        if not math.isfinite(grace_seconds) or grace_seconds < 0:
            raise ValueError("grace_seconds must be finite and nonnegative")
        self._grace = grace_seconds
        self._children: dict[int, asyncio.Future[int]] = {}
        self._reaper: asyncio.Task[None] | None = None
        self._shutdown: asyncio.Task[None] | None = None

    async def spawn(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
    ) -> ChildProcess:
        """Start trusted argv with an absolute executable and no shell.

        Standard streams are redirected to /dev/null. The environment is
        supplied explicitly and defaults to empty, not the daemon environment.
        """
        if self._shutdown is not None:
            raise RuntimeError("ChildSupervisor is closed")
        if isinstance(argv, str):
            raise ValueError("argv must be a sequence of arguments, not a command string")
        args = tuple(argv)
        if not args or not os.path.isabs(args[0]):
            raise ValueError("argv must start with an absolute executable path")
        # No await between process creation and registration: cancellation and
        # concurrent close cannot strand an unregistered child.
        loop = asyncio.get_running_loop()
        pid = _spawn(args, env)
        exited = loop.create_future()
        self._children[pid] = exited
        if self._reaper is None:
            self._reaper = loop.create_task(self._reap_running())
        return ChildProcess(pid, exited)

    async def close(self) -> None:
        """Stop accepting children and share one shutdown across all callers."""
        if self._shutdown is None:
            self._shutdown = asyncio.create_task(self._stop_groups())
        await asyncio.shield(self._shutdown)

    def _reap_child(self, pid: int) -> bool:
        waited, status = os.waitpid(pid, os.WNOHANG)
        if waited == 0:
            return False
        self._children.pop(pid).set_result(os.waitstatus_to_exitcode(status))
        return True

    async def _reap_running(self) -> None:
        try:
            while self._children and self._shutdown is None:
                for pid in tuple(self._children):
                    self._reap_child(pid)
                if self._children:
                    await asyncio.sleep(_REAP_INTERVAL)
        finally:
            self._reaper = None

    def _signal_groups(self, sig: signal.Signals) -> None:
        for pid in tuple(self._children):
            try:
                os.killpg(pid, sig)
            except ProcessLookupError:
                pass
            except PermissionError:
                # Darwin can return EPERM for a group containing only an
                # unreaped leader. For a live leader, surface the real error.
                if sys.platform != "darwin" or not self._reap_child(pid):
                    raise

    async def _stop_groups(self) -> None:
        if (reaper := self._reaper) is not None:
            reaper.cancel()
            with suppress(asyncio.CancelledError):
                await reaper
            self._reaper = None
        if not self._children:
            return
        # Don't reap between TERM and KILL. Even if a leader exits on TERM,
        # its unreaped PID prevents reuse while we signal surviving members.
        self._signal_groups(signal.SIGTERM)
        await asyncio.sleep(self._grace)
        self._signal_groups(signal.SIGKILL)
        while self._children:
            for pid in tuple(self._children):
                self._reap_child(pid)
            if self._children:
                await asyncio.sleep(_REAP_INTERVAL)
