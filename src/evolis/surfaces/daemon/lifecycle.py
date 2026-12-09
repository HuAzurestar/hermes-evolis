"""Explicit Profile-scoped daemon ownership, readiness, and shutdown."""

import asyncio
import fcntl
import os
import signal
import stat
import sys
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from time import monotonic, sleep

from evolis.contracts.rpc import ProtocolError
from evolis.core.config.environment import process_environment

from .client import LocalRPCClient
from .dashboard_worker import LocalDashboard, dashboard_responds
from .dispatch import ProductionDispatch
from .runtime import daemon_runtime
from .train_worker import prepack_loop

__all__ = [
    'DaemonError', 'daemon_status', 'run_worker', 'socket_path', 'start_daemon', 'start_dashboard', 'stop_daemon',
]

_WAIT = 8.0
_INTERVAL = 0.05
_READY = b'R'
_STOP = b'S'
# Byte zero is the existing daemon control. A separate slot requests the
# Dashboard and reports a bound ephemeral port or an error, under the same lock.
_DASHBOARD_OFFSET = 1
_DASHBOARD_REQUEST = b'D\0\0'
_DASHBOARD_ERROR = b'E\0\0'
_DASHBOARD_PORT = b'P'
_DASHBOARD_SIZE = 3
_WORKER = ('import sys; sys.path[0] = sys.argv.pop(1); '
           'from evolis.surfaces.daemon.lifecycle import run_worker; run_worker()')


class DaemonError(RuntimeError):
    """Fixed operator-facing lifecycle diagnostic."""


def socket_path(profile_root: Path) -> Path:
    state = profile_root.resolve() / 'evolis'
    if os.path.lexists(state):
        info = state.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise DaemonError('Evolis state requires an owner-controlled directory')
    return state / 'daemon' / 'rpc.sock'


def _prepare(profile_root: Path, directory: Path) -> None:
    if not profile_root.is_dir():
        raise DaemonError('Profile directory does not exist')
    directory.parent.mkdir(mode=0o700, exist_ok=True)
    socket_path(profile_root)
    directory.mkdir(mode=0o700, exist_ok=True)


def _check_directory(directory: Path) -> None:
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise DaemonError('Daemon requires a private owner-controlled directory')


@contextmanager
def _open_lock(path: Path, *, create: bool = False) -> Iterator[int]:
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(path, flags | (os.O_CREAT if create else 0), 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or info.st_mode & 0o077):
            raise DaemonError('Daemon requires private owner-controlled lock files')
        yield fd
    finally:
        os.close(fd)


def _locked_elsewhere(fd: int) -> bool:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    fcntl.flock(fd, fcntl.LOCK_UN)
    return False


def _probe(path: Path) -> bool:
    try:
        LocalRPCClient(path, timeout=0.25).probe()
    except ProtocolError:
        return False
    return True


def _status(path: Path) -> str:
    try:
        with _open_lock(path.parent / 'owner.lock') as owner:
            if _locked_elsewhere(owner):
                return 'running' if os.pread(owner, 1, 0) == _READY and _probe(path) else 'unavailable'
    except FileNotFoundError:
        pass
    # Do not adopt, replace, or remove an unowned or stale socket (including symlinks).
    return 'unavailable' if os.path.lexists(path) else 'stopped'


def daemon_status(profile_root: Path) -> str:
    path = socket_path(profile_root)
    try:
        _check_directory(path.parent)
    except FileNotFoundError:
        return 'stopped'
    return _status(path)


def _spawn(profile_root: Path, owner: int) -> int:
    package_parent = Path(__file__).resolve().parents[3]
    inherited = max(owner + 1, 3)
    return os.posix_spawn(
        sys.executable,
        [sys.executable, '-E', '-c', _WORKER, str(package_parent), str(profile_root), str(inherited)],
        process_environment(),
        file_actions=[
            # The lock may occupy a standard descriptor the caller had closed.
            (os.POSIX_SPAWN_DUP2, owner, inherited),
            (os.POSIX_SPAWN_OPEN, 0, os.devnull, os.O_RDONLY, 0),
            (os.POSIX_SPAWN_OPEN, 1, os.devnull, os.O_WRONLY, 0),
            (os.POSIX_SPAWN_DUP2, 1, 2),
        ],
        setsigmask=(), setsigdef=(signal.SIGTERM, signal.SIGINT),
    )


def _reaped(pid: int) -> bool:
    return os.waitpid(pid, os.WNOHANG)[0] == pid


def _abort_start(pid: int) -> None:
    if not _reaped(pid):
        with suppress(ProcessLookupError):
            os.kill(pid, signal.SIGTERM)
        deadline = monotonic() + 2
        while monotonic() < deadline:
            if _reaped(pid):
                return
            sleep(_INTERVAL)
        with suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)


def _launch(profile_root: Path, path: Path, owner: int) -> None:
    os.ftruncate(owner, 0)
    pid = _spawn(profile_root, owner)
    deadline = monotonic() + _WAIT
    finished = False
    try:
        while monotonic() < deadline:
            if _reaped(pid):
                finished = True
                break
            if os.pread(owner, 1, 0) == _READY and _probe(path):
                finished = True
                return
            sleep(_INTERVAL)
        raise DaemonError('Daemon failed to become ready; check its socket path and environment')
    finally:
        if not finished:
            _abort_start(pid)


def start_daemon(profile_root: Path) -> str:
    profile_root = profile_root.resolve()
    path = socket_path(profile_root)
    _prepare(profile_root, path.parent)
    _check_directory(path.parent)
    with _open_lock(path.parent / 'operation.lock', create=True) as operation:
        fcntl.flock(operation, fcntl.LOCK_EX)
        state = _status(path)
        if state == 'running':
            return state
        if state != 'stopped':
            raise DaemonError('Daemon endpoint is unavailable; verify ownership before removing any stale socket')
        with _open_lock(path.parent / 'owner.lock', create=True) as owner:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # The detached child inherits this lock and holds it through cleanup.
            _launch(profile_root, path, owner)
    return 'running'


def start_dashboard(profile_root: Path) -> str:
    """Start or reuse the owned loopback Dashboard and return its verified URL."""
    start_daemon(profile_root)
    path = socket_path(profile_root)
    with _open_lock(path.parent / 'operation.lock') as operation, _open_lock(path.parent / 'owner.lock') as owner:
        fcntl.flock(operation, fcntl.LOCK_EX)
        if _status(path) != 'running':
            raise DaemonError('Daemon stopped before Dashboard startup; retry `evolis up`')
        if os.pread(owner, _DASHBOARD_SIZE, _DASHBOARD_OFFSET) in (b'', _DASHBOARD_ERROR):
            os.pwrite(owner, _DASHBOARD_REQUEST, _DASHBOARD_OFFSET)
        return _wait_dashboard(owner)


def _wait_dashboard(owner: int) -> str:
    deadline = monotonic() + _WAIT
    while monotonic() < deadline and _locked_elsewhere(owner):
        state = os.pread(owner, _DASHBOARD_SIZE, _DASHBOARD_OFFSET)
        if state == _DASHBOARD_ERROR:
            raise DaemonError('Dashboard failed to start; check the local Dashboard configuration and retry')
        if len(state) == _DASHBOARD_SIZE and state.startswith(_DASHBOARD_PORT):
            port = int.from_bytes(state[1:], 'big')
            if port and dashboard_responds(port):
                return f'http://127.0.0.1:{port}/'
        sleep(_INTERVAL)
    raise DaemonError('Dashboard did not become ready; check the Profile or restart its daemon and retry')


def stop_daemon(profile_root: Path) -> str:
    path = socket_path(profile_root)
    try:
        _check_directory(path.parent)
        with _open_lock(path.parent / 'operation.lock') as operation:
            fcntl.flock(operation, fcntl.LOCK_EX)
            _stop_owned(path)
    except FileNotFoundError:
        if daemon_status(profile_root) != 'stopped':
            raise DaemonError('Daemon endpoint is not owned by the lifecycle controller') from None
    return 'stopped'


def _stop_owned(path: Path) -> None:
    with _open_lock(path.parent / 'owner.lock') as owner:
        if _locked_elsewhere(owner):
            # Address the lock holder, not a recorded (and potentially recycled) PID.
            os.pwrite(owner, _STOP, 0)
            deadline = monotonic() + _WAIT
            while _locked_elsewhere(owner):
                if monotonic() >= deadline:
                    raise DaemonError('Daemon did not finish shutting down')
                sleep(_INTERVAL)
    if os.path.lexists(path):
        raise DaemonError('Daemon endpoint remains; no socket was removed by the controller')


async def _serve(profile_root: Path, owner: int) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, stop.set)
    dashboard = None
    prepack = asyncio.create_task(prepack_loop(profile_root))
    try:
        async with daemon_runtime(socket_path(profile_root), dispatch=ProductionDispatch()):
            os.pwrite(owner, _READY, 0)
            while not stop.is_set() and os.pread(owner, 1, 0) != _STOP:
                dashboard = _dashboard_tick(profile_root, owner, dashboard)
                await asyncio.sleep(_INTERVAL)
    finally:
        prepack.cancel()
        with suppress(asyncio.CancelledError):
            await prepack
        deadline = monotonic() + 6
        while dashboard is not None and dashboard.running and monotonic() < deadline:
            dashboard.request_stop()
            await asyncio.sleep(_INTERVAL)


def _dashboard_tick(profile_root: Path, owner: int, dashboard: LocalDashboard | None) -> LocalDashboard | None:
    if dashboard is not None and not dashboard.running:
        os.pwrite(owner, _DASHBOARD_ERROR, _DASHBOARD_OFFSET)
        return None
    if os.pread(owner, _DASHBOARD_SIZE, _DASHBOARD_OFFSET) != _DASHBOARD_REQUEST:
        return dashboard
    if dashboard is None:
        try:
            return LocalDashboard(profile_root)
        except RuntimeError:
            os.pwrite(owner, _DASHBOARD_ERROR, _DASHBOARD_OFFSET)
        return None
    if (port := dashboard.port) is not None:
        os.pwrite(owner, _DASHBOARD_PORT + port.to_bytes(2, 'big'), _DASHBOARD_OFFSET)
    return dashboard


def run_worker() -> None:
    """Enter the detached worker with an inherited, held ownership descriptor."""
    profile_root, owner = Path(sys.argv[1]), int(sys.argv[2])
    try:
        os.setsid()
        os.set_inheritable(owner, False)
        asyncio.run(_serve(profile_root, owner))
    finally:
        os.close(owner)
