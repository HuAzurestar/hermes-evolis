"""Immutable, Profile-local configuration and atomic last-known-good reloads."""

import json
import logging
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from copy import deepcopy
from dataclasses import dataclass, field, replace
from math import isfinite
from pathlib import Path
from threading import Event, Lock, Thread, current_thread
from types import MappingProxyType
from typing import Any, Literal, cast

from ruamel.yaml import YAML, YAMLError
from ruamel.yaml.constructor import SafeConstructor
from ruamel.yaml.events import AliasEvent
from ruamel.yaml.nodes import MappingNode, Node

from . import project_context
from .environment import process_environment
from .project_context import PROJECTS, ProjectRegistry
from .project_context import config_contract as contract

__all__ = [
    'ConfigError', 'ConfigSource', 'ConfigStore', 'DaemonSettings', 'DashboardSettings',
    'ProfileSettings', 'ProfileSnapshot', 'load_snapshot',
]

ConfigSource = Literal['default', 'yaml', 'env', 'cli']
_log = logging.getLogger(__name__)
# Wire names from configuration-v1. The contract resolver owns conversion and validation.
_ENV_FIELDS: dict[str, str] = {
    'profile': 'EVOLIS_PROFILE',
    'hermes_python': 'HERMES_PYTHON',
    'hermes_tui_dir': 'HERMES_TUI_DIR',
    'allow_local_cli_wake': 'EVOLIS_ALLOW_LOCAL_CLI_WAKE',
    'secret_allow_keyfile': 'EVOLIS_SECRET_ALLOW_KEYFILE',
    'dashboard.listen_host': 'EVOLIS_DASHBOARD_LISTEN_HOST',
    'dashboard.listen_port': 'EVOLIS_DASHBOARD_LISTEN_PORT',
    'dashboard.exposure_mode': 'EVOLIS_DASHBOARD_EXPOSURE_MODE',
    'dashboard.public_origin': 'EVOLIS_DASHBOARD_PUBLIC_ORIGIN',
    'dashboard.base_path': 'EVOLIS_DASHBOARD_BASE_PATH',
    'dashboard.allow_tailscale_users': 'EVOLIS_DASHBOARD_ALLOW_TAILSCALE_USERS',
    'daemon.connect_timeout_ms': 'EVOLIS_DAEMON_CONNECT_TIMEOUT_MS',
    'daemon.request_timeout_ms': 'EVOLIS_DAEMON_REQUEST_TIMEOUT_MS',
}


def _untyped_member(obj: object, member: str) -> Any:
    """Adapt members of the legacy loaders and ruamel to typed call sites."""
    return getattr(obj, member)


class ConfigError(project_context.WorkspaceError):
    """A config load error safe to surface without including file contents or inputs."""


@dataclass(frozen=True, slots=True)
class DashboardSettings:
    listen_host: str
    listen_port: int
    exposure_mode: Literal['local', 'tailscale_serve', 'tailscale_direct']
    public_origin: str | None
    base_path: str
    allow_tailscale_users: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DaemonSettings:
    connect_timeout_ms: int
    request_timeout_ms: int


@dataclass(frozen=True, slots=True)
class ProfileSettings:
    profile: str
    hermes_python: str | None
    hermes_tui_dir: str | None
    dashboard: DashboardSettings
    allow_local_cli_wake: bool
    secret_allow_keyfile: bool
    daemon: DaemonSettings

    @classmethod
    def from_config(cls, config: contract.EvolisConfig) -> 'ProfileSettings':
        dash, daemon = config.dashboard, config.daemon
        return cls(
            config.profile, config.hermes_python, config.hermes_tui_dir,
            DashboardSettings(dash.listen_host, dash.listen_port, dash.exposure_mode,
                              dash.public_origin, dash.base_path, tuple(dash.allow_tailscale_users)),
            config.allow_local_cli_wake, config.secret_allow_keyfile,
            DaemonSettings(daemon.connect_timeout_ms, daemon.request_timeout_ms),
        )


@dataclass(frozen=True, slots=True)
class ProfileSnapshot:
    root: Path
    settings: ProfileSettings
    sources: Mapping[str, ConfigSource]
    project_source: Path | None  # Profile-relative path
    generation: int
    _projects_json: str = field(repr=False)

    @property
    def projects(self) -> contract.ProjectsConfig:
        """Return a detached typed model; the stored project data cannot be mutated."""
        return contract.ProjectsConfig.model_validate_json(self._projects_json)

    def project_registry(self) -> ProjectRegistry:
        """Return a detached registry in the legacy routing shape."""
        validate: Callable[[object], ProjectRegistry] = _untyped_member(project_context, 'validate_project_registry')
        return validate(json.loads(self._projects_json))


class _ConfigConstructor(SafeConstructor):
    def flatten_mapping(self, node: MappingNode) -> None:
        entries: list[tuple[Node, Node]] = _untyped_member(node, 'value')
        if any(_untyped_member(key, 'tag') == 'tag:yaml.org,2002:merge' for key, _ in entries):
            raise ValueError('YAML merge keys are not supported.')
        flatten: Callable[[MappingNode], None] = _untyped_member(super(), 'flatten_mapping')
        flatten(node)


def _read(path: Path) -> str | None:
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    if not path.is_file():
        raise ValueError('Expected a regular config file.')
    return path.read_text(encoding='utf-8')


def _yaml(raw: str) -> object:
    parser = YAML(typ='safe', pure=True)
    parser.allow_duplicate_keys = False
    parser.Constructor = _ConfigConstructor
    # Aliases are unnecessary for these documents and can form cyclic graphs.
    parse: Callable[[str], Iterator[object]] = _untyped_member(parser, 'parse')
    if any(isinstance(event, AliasEvent) for event in parse(raw)):
        raise ValueError('YAML aliases are not supported.')
    load: Callable[[str], object] = _untyped_member(parser, 'load')
    return load(raw)


def _json_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('Duplicate JSON key.')
    return result


def _has_field(mapping: Mapping[str, object], name: str) -> bool:
    head, _, tail = name.partition('.')
    if not tail:
        return head in mapping
    nested = mapping.get(head)
    return isinstance(nested, Mapping) and tail in cast(Mapping[object, object], nested)


def _sources(document: Mapping[str, object], env: Mapping[str, str],
             cli: Mapping[str, object]) -> Mapping[str, ConfigSource]:
    if cli.keys() <= contract.DaemonConfig.model_fields.keys():
        cli = {'daemon': cli}
    sources: dict[str, ConfigSource] = {}
    for path, env_name in _ENV_FIELDS.items():
        if _has_field(cli, path):
            sources[path] = 'cli'
        elif env_name in env:
            sources[path] = 'env'
        elif _has_field(document, path):
            sources[path] = 'yaml'
        else:
            sources[path] = 'default'
    return MappingProxyType(sources)


def _environment(env: Mapping[str, str] | None) -> dict[str, str]:
    selected = process_environment() if env is None else env
    return {name: selected[name] for name in _ENV_FIELDS.values() if name in selected}


_INPUT_ERRORS = (OSError, ValueError, TypeError, YAMLError, RecursionError, OverflowError)


def _settings(root: Path, env: Mapping[str, str], cli: Mapping[str, object]
              ) -> tuple[ProfileSettings, Mapping[str, ConfigSource]]:
    try:
        raw = _read(root / contract.DAEMON_CONFIG)
        payload = _yaml(raw) if raw is not None else dict[str, object]()
        if not isinstance(payload, dict):
            raise ValueError('Expected a configuration mapping.')
        document = cast(dict[str, object], payload)
        resolve: Callable[..., contract.EvolisConfig] = _untyped_member(contract, 'resolve_config')
        config = resolve(yaml=document, env=env, cli=dict(cli))
        return ProfileSettings.from_config(config), _sources(document, env, cli)
    except _INPUT_ERRORS:
        raise ConfigError('Invalid evolis.yaml or recognized configuration override.') from None


def _projects(root: Path) -> tuple[Path | None, str]:
    yaml_path, json_path = Path(contract.PROJECTS_CONFIG), PROJECTS
    try:
        yaml_text, json_text = _read(root / yaml_path), _read(root / json_path)
        if yaml_text is not None and json_text is not None:
            raise ConfigError('Configure only one of evolis/projects.json or evolis/projects.yaml.')
        if yaml_text is not None:
            projects = contract.ProjectsConfig.model_validate(_yaml(yaml_text))
            source = yaml_path
        elif json_text is not None:
            projects = contract.ProjectsConfig.model_validate(json.loads(json_text, object_pairs_hook=_json_pairs))
            source = json_path
        else:
            return None, '{"projects":{}}'
        project_context.require_registered_projects(root, projects)
        return source, json.dumps(projects.model_dump(by_alias=True, exclude_unset=True), sort_keys=True)
    except ConfigError:
        raise
    except _INPUT_ERRORS:
        raise ConfigError('Invalid Profile project registry or repository registration.') from None


def load_snapshot(root: str | Path, *, env: Mapping[str, str] | None = None,
                  cli: Mapping[str, object] | None = None) -> ProfileSnapshot:
    """Validate the whole candidate; the selected root is never changed by config.

    With env omitted, use recognized process variables; pass {} for no environment
    overrides. Only supplied CLI overrides participate. No .env or vault is read.
    """
    root = Path(root).absolute()
    settings, sources = _settings(root, _environment(env), cli or {})
    project_source, projects = _projects(root)
    return ProfileSnapshot(root, settings, sources, project_source, 1, projects)


Subscriber = Callable[[ProfileSnapshot], None]


class ConfigStore:
    """One Profile's current snapshot. Polling is opt-in; initial load fails closed."""

    def __init__(self, root: str | Path, *, env: Mapping[str, str] | None = None,
                 cli: Mapping[str, object] | None = None, poll_interval: float = 2.0):
        if not isfinite(poll_interval) or poll_interval <= 0:
            raise ValueError('poll_interval must be finite and positive.')
        self._root = Path(root).absolute()
        self._env = None if env is None else _environment(env)
        self._cli = deepcopy(dict(cli or {}))
        self._current = load_snapshot(self._root, env=self._env, cli=self._cli)
        self._last_error: str | None = None
        self._poll_interval = poll_interval
        self._state = Lock()
        self._reload = Lock()
        self._stop = Event()
        self._thread: Thread | None = None
        self._subscribers: set[Subscriber] = set()
        self._pending: deque[tuple[ProfileSnapshot, tuple[Subscriber, ...]]] = deque()
        self._dispatching = False

    @property
    def current(self) -> ProfileSnapshot:
        return self.pin()

    def pin(self) -> ProfileSnapshot:
        """Capture once and use this object for the entire operation, even across reloads."""
        with self._state:
            return self._current

    @property
    def last_error(self) -> str | None:
        with self._state:
            return self._last_error

    def reload(self) -> ProfileSnapshot:
        """Publish only a changed, fully valid candidate. On error return the old snapshot."""
        with self._reload:
            if self._stop.is_set():
                return self.pin()
            try:
                candidate = load_snapshot(self._root, env=self._env, cli=self._cli)
            except ConfigError as error:
                with self._state:
                    self._last_error = str(error)
                    return self._current
            with self._state:
                old = self._current
                self._last_error = None
                candidate = replace(candidate, generation=old.generation)
                if candidate == old or self._stop.is_set():
                    return old
                new = self._current = replace(candidate, generation=old.generation + 1)
                self._pending.append((new, tuple(self._subscribers)))
                dispatch = not self._dispatching
                self._dispatching = True
        if dispatch:
            self._notify()
        return new

    def _notify(self) -> None:
        while True:
            with self._state:
                if not self._pending:
                    self._dispatching = False
                    return
                snapshot, subscribers = self._pending.popleft()
            for callback in subscribers:
                try:
                    callback(snapshot)
                except Exception:
                    # Subscriber diagnostics may contain config or other caller inputs.
                    _log.warning('Profile config subscriber raised an exception.')

    def subscribe(self, callback: Subscriber) -> Callable[[], None]:
        """Subscribe to subsequent publications; return an idempotent unsubscribe callback."""
        with self._state:
            if self._stop.is_set():
                raise RuntimeError('Profile config store is closed.')
            self._subscribers.add(callback)

        def unsubscribe() -> None:
            with self._state:
                self._subscribers.discard(callback)

        return unsubscribe

    def start(self) -> None:
        """Start periodic reloads. Calling start twice does not start another poller."""
        with self._state:
            if self._stop.is_set():
                raise RuntimeError('Profile config store is closed.')
            if self._thread is None:
                self._thread = Thread(target=self._poll, name='evolis-config', daemon=True)
                self._thread.start()

    def _poll(self) -> None:
        while not self._stop.wait(self._poll_interval):
            self.reload()

    def close(self) -> None:
        """Stop polling and wait for the worker, except when called by that worker."""
        with self._state:
            self._stop.set()
            self._subscribers.clear()
            self._pending.clear()
            thread = self._thread
        if thread is not None and thread is not current_thread():
            thread.join()
