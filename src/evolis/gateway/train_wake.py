"""Best-effort, profile-local hints. Only the daemon reads; no commands or grants."""

import asyncio
import logging
import os
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

__all__ = ['listen_train', 'notify_train']

_LOG = logging.getLogger(__name__)
_PIPE = 'train-develop.fifo'
_FRAME = 33  # One atomic write, even at the minimum POSIX PIPE_BUF.


def _open(path: Path, flags: int) -> int:
    info = path.lstat()
    if not stat.S_ISFIFO(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise OSError('Unsafe train endpoint')
    fd = os.open(path, flags | os.O_NONBLOCK | os.O_NOFOLLOW)
    if not os.path.samestat(info, os.fstat(fd)):
        os.close(fd)
        raise OSError('Train endpoint changed')
    return fd


def notify_train(directory: Path, run_id: str = '') -> None:
    """Never wait for a reader, create files, or fail a committed publication."""
    if os.name != 'posix':
        return
    with suppress(OSError, ValueError):
        fd = _open(directory / _PIPE, os.O_WRONLY)
        try:
            os.write(fd, run_id.encode('ascii')[:32].ljust(32) + b'\n')
        finally:
            os.close(fd)


@contextmanager
def listen_train(directory: Path, receive: Callable[[str], None]) -> Iterator[None]:
    """Called once under the daemon owner lock; stale private FIFOs are reusable."""
    loop = asyncio.get_running_loop()
    path = directory / _PIPE
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with suppress(FileExistsError):
            os.mkfifo(path, 0o600)
        # Keep a writer open to avoid a permanent EOF readiness notification.
        fd = _open(path, os.O_RDWR)
    except (AttributeError, OSError):
        _LOG.warning('Train notifications unavailable; using reconciliation')
        yield
        return

    def drain() -> None:
        with suppress(BlockingIOError):
            data = os.read(fd, _FRAME * 256)
            for key in set(data.splitlines()):
                receive(key.strip().decode('ascii', errors='replace'))

    try:
        loop.add_reader(fd, drain)
        try:
            yield
        finally:
            loop.remove_reader(fd)
    finally:
        with suppress(OSError):
            if os.path.samestat(path.lstat(), os.fstat(fd)):
                path.unlink()
        os.close(fd)
