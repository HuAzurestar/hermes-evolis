"""Bounded stdout and stderr for synchronous CLI observers run off the host event loop."""

import asyncio
from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path

__all__ = ['OutputLimitError', 'capture']

_JSON_LIMIT = 8 * 1024 * 1024
_STDERR_LIMIT = 8192


class OutputLimitError(Exception):
    """A provider exceeded the maximum readable JSON response."""


async def _read(stream: asyncio.StreamReader, cap: int, *, tail: bool) -> bytes:
    out = bytearray()
    while block := await stream.read(8192):
        out += block
        if len(out) > cap:
            if not tail:
                raise OutputLimitError
            del out[:-cap]
    return bytes(out)


async def _capture(command: Sequence[str], budget: float, env: Mapping[str, str] | None,
                   stdout_tail: int | None) -> tuple[int, bytes, bytes]:
    proc = await asyncio.create_subprocess_exec(*command, env=env, stdin=asyncio.subprocess.DEVNULL,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    if proc.stdout is None or proc.stderr is None:
        proc.kill()
        await proc.wait()
        raise OSError('Missing observer process pipes.')
    stdout = asyncio.create_task(_read(proc.stdout, stdout_tail or _JSON_LIMIT, tail=stdout_tail is not None))
    stderr = asyncio.create_task(_read(proc.stderr, _STDERR_LIMIT, tail=True))
    try:
        status, out, err = await asyncio.wait_for(asyncio.gather(proc.wait(), stdout, stderr), budget)
        return status, out, err
    finally:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()
        for task in (stdout, stderr):
            task.cancel()
        await asyncio.gather(stdout, stderr, return_exceptions=True)
        # Drain pipes after overflow so Process.wait cannot hang on a full pipe.
        await proc.communicate()


def capture(command: Sequence[str], budget: float, *, env: Mapping[str, str] | None = None,
            stdout_tail: int | None = None) -> tuple[int, bytes, bytes]:
    """No shell, no stdin; caller pins the executable and validates provider arguments."""
    if budget <= 0:
        raise asyncio.TimeoutError
    if not command or not Path(command[0]).is_absolute():
        raise ValueError('Observer requires a resolved executable path.')
    return asyncio.run(_capture(command, budget, env, stdout_tail))
