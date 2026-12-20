"""Discover installed hosts and prepare a local diagnostic Profile."""

import os
import re
import shutil
import stat
import subprocess
import sys
from importlib import import_module
from pathlib import Path
from uuid import uuid4

from evolis.adapters.hermes.lifecycle_payload import LifecycleError
from evolis.core.config.environment import environment_value
from evolis.core.config.profile import OWNER, OWNER_FILE, is_managed, validate_managed_name

from .config_command import select_profile

__all__ = ['add_up_parser', 'up_command']

_HOSTS = {'Hermes': 'hermes', 'Claude Code': 'claude', 'Pi': 'pi'}
_MAX_PORT = 65535


def add_up_parser(commands) -> None:
    parser = commands.add_parser('up', help='Start the local diagnostic daemon and Dashboard')
    target = parser.add_mutually_exclusive_group()
    target.add_argument('--profile', help='Managed Profile name (default: EVOLIS_PROFILE or evolis)')
    target.add_argument('--profile-root', type=Path, help='Use this managed Profile directory instead')


def _discover_hosts() -> dict[str, str | None]:
    hosts = {host: shutil.which(command) for host, command in _HOSTS.items()}
    if configured := environment_value('HERMES_PYTHON'):
        hosts['Hermes'] = str(Path(configured).expanduser().absolute())
    return hosts


def _directory(path: Path, *, create: bool = False) -> None:
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError(f'requires an owner-controlled directory: {path}')


def _hermes_root(launcher: str) -> Path:
    if environment_value('HERMES_PYTHON'):
        return import_module('evolis.adapters.hermes.lifecycle').resolve_root(Path(launcher))
    return import_module('evolis.adapters.hermes.hermes_runtime').cli_root(Path(launcher).absolute())


def _target(profile: str | None, root: Path | None, hermes: str | None) -> Path:
    if root is not None:
        explicit = root.expanduser().absolute()
        if explicit.name in ('', '..'):
            raise ValueError('--profile-root must name a dedicated Profile directory')
        return explicit.parent.resolve() / explicit.name
    name = select_profile(profile)
    validate_managed_name(name)
    base = _hermes_root(hermes) if hermes else Path.home().resolve() / '.evolis'
    _directory(base, create=True)
    profiles = base / 'profiles'
    _directory(profiles, create=True)
    return profiles / name


def _regular_owned_file(path: Path) -> os.stat_result:
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o022 or info.st_nlink != 1):
        raise ValueError(f'requires an owner-controlled file: {path}')
    return info


def _check_target(home: Path) -> None:
    if home.name == 'default':
        raise ValueError("the 'default' Profile cannot be managed by Evolis")
    _directory(home.parent)
    if home.parent.name == 'profiles' and os.path.lexists(home.parent / '.deleted' / home.name):
        raise ValueError(f'Profile is marked deleted; left untouched: {home}')


def _initialize(home: Path) -> None:
    _check_target(home)
    try:
        home.mkdir(mode=0o700)
    except FileExistsError:
        _directory(home)
        marker = home / OWNER_FILE
        if (not os.path.lexists(marker) or _regular_owned_file(marker).st_size != len(OWNER)
                or not is_managed(home)):
            raise ValueError(f'existing Profile is not managed by Evolis; left untouched: {home}') from None
    else:
        # Exclusive creation never blesses a pre-existing directory or file.
        _create_file(home / OWNER_FILE, OWNER)
    settings = home / 'evolis.yaml'
    if os.path.lexists(settings):
        _regular_owned_file(settings)
    config = home / 'config.yaml'
    try:
        _create_file(config, b'{}\n')
    except FileExistsError:
        _regular_owned_file(config)


def _create_file(path: Path, data: bytes) -> None:
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), 'wb') as stream:
        stream.write(data)


def _start_services(home: Path, lifecycle) -> str:
    client = import_module('evolis.surfaces.daemon.client')
    rpc = import_module('evolis.contracts.rpc')
    url = lifecycle.start_dashboard(home)
    endpoint = re.fullmatch(r'http://127\.0\.0\.1:([1-9][0-9]{0,4})/', url)
    if not endpoint or int(endpoint[1]) > _MAX_PORT:
        raise RuntimeError('Dashboard did not return a valid local address')
    # A handshake alone does not prove that a reused worker serves the status tool.
    context = rpc.CallContext(session_id=f'up-{uuid4().hex}', turn_id='startup', call_id='health')
    request = rpc.ToolProxyParams(context=context, name='evolis_daemon_status', arguments={})
    daemon = client.LocalRPCClient(lifecycle.socket_path(home), timeout=2.0)
    try:
        status = daemon.call_tool(request).output
    except rpc.ProtocolError:
        raise RuntimeError('Daemon health check failed; check the Profile daemon and retry `evolis up`') from None
    version = status.get('rpc_version') if isinstance(status, dict) else None
    if type(version) is not int or version != rpc.PROTOCOL_VERSION or status.get('status') != 'ready':
        raise RuntimeError('Daemon not ready or incompatible; check its version before retrying `evolis up`')
    return url


def up_command(args, *, on_missing) -> int:
    if sys.platform not in {'linux', 'darwin'}:
        sys.stderr.write('evolis up: the local daemon requires Linux or macOS.\n')
        return 1
    try:
        lifecycle = import_module('evolis.surfaces.daemon.lifecycle')
        hosts = _discover_hosts()
        for host, path in hosts.items():
            sys.stdout.write(f'{host}: {path or "not found"}\n')
        home = _target(args.profile, args.profile_root, hosts['Hermes'])
        _initialize(home)
        sys.stdout.write(f'Managed Profile: {home}\n')
        url = _start_services(home, lifecycle)
    except ModuleNotFoundError as exc:
        return on_missing(exc)
    except (ValueError, RuntimeError, LifecycleError, subprocess.SubprocessError) as exc:
        sys.stderr.write(f'evolis up: {exc}\n')
        return 1
    except OSError as exc:
        sys.stderr.write(f'evolis up: {exc.strerror or "local I/O failed"}\n')
        return 1
    except KeyboardInterrupt:
        return 130
    sys.stdout.write(f'Daemon: running (diagnostics only)\nDashboard: {url}\n')
    sys.stderr.write(f'Optional setup: {url}integrations (connections), {url}projects (repositories)\n')
    return 0
