"""Bounded, no-stdin Multica probe. Caller supplies the remaining observation budget."""

import asyncio
import json
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from shutil import which
from time import monotonic
from typing import Any

from .multica import Failure, exchange

__all__ = ['observe']

_LIMIT = 8 * 1024 * 1024


async def _capture(command: list[str], env: Mapping[str, str]) -> Any:
    executable = which(command[0])
    if not executable or not Path(executable).is_absolute() or Path(executable).suffix.lower() in ('.cmd', '.bat'):
        raise Failure('executable_missing')
    proc = await asyncio.create_subprocess_exec(executable, *command[1:], env=env, stdin=asyncio.subprocess.DEVNULL,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        if proc.stdout is None:
            raise Failure('spawn_error')
        raw = bytearray()
        while block := await proc.stdout.read(8192):
            raw.extend(block)
            if len(raw) > _LIMIT:
                raise Failure('output_limit')
        if code := await proc.wait():
            raise Failure('cli_exit', exit_code=code)
        return json.loads(raw.decode('utf-8-sig'))
    finally:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()
            await proc.communicate()


def observe(command: list[str], env: Mapping[str, str], budget: float) -> Any:
    deadline = monotonic() + budget

    def invoke():
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise Failure('timeout')
        try:
            return asyncio.run(asyncio.wait_for(_capture(command, env), remaining))
        except asyncio.TimeoutError:
            raise Failure('timeout') from None
        except OSError as exc:
            raise Failure('spawn_error', errno=exc.errno) from None
        except Failure:
            raise
        except (ValueError, RecursionError):
            raise Failure('invalid_json') from None

    return exchange(command, invoke)
