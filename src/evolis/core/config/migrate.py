"""Explicit, non-secret conversion of legacy Profile configuration."""
import json
import os
from collections.abc import Callable, Mapping
from io import StringIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from dotenv import dotenv_values
from ruamel.yaml import YAML, YAMLError

from evolis.contracts import config as contract

from .project_context import PROJECTS, PROJECTS_YAML

__all__ = ['MigrationError', 'legacy_dotenv_names', 'migrate_config']

# Never inspect the names/values of arbitrary credential settings for output.
_LEGACY_FIELDS = {
    'EVOLIS_PROFILE': 'profile',
    'HERMES_PYTHON': 'hermes_python',
    'HERMES_TUI_DIR': 'hermes_tui_dir',
    'EVOLIS_ALLOW_LOCAL_CLI_WAKE': 'allow_local_cli_wake',
    'EVOLIS_SECRET_ALLOW_KEYFILE': 'secret_allow_keyfile',
    'EVOLIS_DASHBOARD_LISTEN_HOST': 'dashboard.listen_host',
    'EVOLIS_DASHBOARD_LISTEN_PORT': 'dashboard.listen_port',
    'EVOLIS_DASHBOARD_EXPOSURE_MODE': 'dashboard.exposure_mode',
    'EVOLIS_DASHBOARD_PUBLIC_ORIGIN': 'dashboard.public_origin',
    'EVOLIS_DASHBOARD_BASE_PATH': 'dashboard.base_path',
    'EVOLIS_DASHBOARD_ALLOW_TAILSCALE_USERS': 'dashboard.allow_tailscale_users',
    'EVOLIS_DAEMON_CONNECT_TIMEOUT_MS': 'daemon.connect_timeout_ms',
    'EVOLIS_DAEMON_REQUEST_TIMEOUT_MS': 'daemon.request_timeout_ms',
}


class MigrationError(ValueError):
    """An operator-safe migration error (does not contain input values)."""


def legacy_dotenv_names() -> frozenset[str]:
    """Recognized non-secret assignments in the legacy Profile dotenv file."""
    return frozenset(_LEGACY_FIELDS)


def _member(obj: object, name: str) -> Any:
    return getattr(obj, name)


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise MigrationError('Duplicate key in legacy project registry.')
        result[key] = value
    return result


def _read_env(env_file: Path) -> dict[str, str]:
    # Explicit import only. No interpolation from ambient secrets.
    if env_file.is_symlink():
        raise MigrationError('Legacy .env must not be a symbolic link.')
    try:
        with env_file.open(encoding='utf-8-sig') as stream:
            entries = dotenv_values(stream=stream, interpolate=False)
    except FileNotFoundError:
        return {}
    return {name: value for name, value in entries.items() if name in _LEGACY_FIELDS and value is not None}


def _values(env: Mapping[str, str]) -> dict[str, Any]:
    if not env:
        return {}
    resolve: Callable[..., contract.EvolisConfig] = _member(contract, 'resolve_config')
    effective = resolve(env=env).model_dump()
    result: dict[str, Any] = {}
    for name, path in _LEGACY_FIELDS.items():
        if name not in env:
            continue
        parent, sep, child = path.partition('.')
        if sep:
            result.setdefault(parent, {})[child] = effective[parent][child]
        else:
            result[parent] = effective[parent]
    return result


def _yaml(data: dict[str, Any]) -> str:
    writer = YAML(typ='safe', pure=True)
    writer.default_flow_style = False
    output = StringIO()
    dump: Callable[[dict[str, Any], StringIO], None] = _member(writer, 'dump')
    dump(data, output)
    return output.getvalue()


def _create(path: Path, text: str) -> None:
    # Publish complete bytes without replacing an existing file or symlink.
    with NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            os.link(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def _project_plan(root: Path) -> tuple[Path, Path, Path, str] | None:
    old = root / PROJECTS
    new = root / PROJECTS_YAML
    if old.is_symlink() or not old.is_file() and old.exists():
        raise MigrationError('Legacy projects.json must be a regular file.')
    if not old.is_file():
        return None
    backup = old.with_suffix('.json.bak')
    if os.path.lexists(new) or os.path.lexists(backup):
        raise MigrationError('Refusing to replace projects.yaml or the existing projects.json backup.')
    registry = json.loads(old.read_text(encoding='utf-8-sig'), object_pairs_hook=_unique)
    model = contract.ProjectsConfig.model_validate(registry)
    return old, new, backup, _yaml(model.model_dump(by_alias=True, exclude_unset=True))


def _publish_projects(plan: tuple[Path, Path, Path, str]) -> None:
    old, new, backup, text = plan
    os.link(old, backup)
    created = False
    try:
        _create(new, text)
        created = True
        # During the transition the reader rejects ambiguity and retains its
        # current snapshot; do not briefly present an empty project registry.
        old.unlink()
    except OSError:
        if created:
            new.unlink()
        backup.unlink()
        raise


def migrate_config(root: Path, *, env_file: Path | None = None) -> Mapping[str, str]:
    """Copy allowlisted settings and convert JSON. Leave .env and all credentials intact."""
    try:
        config = root / 'evolis.yaml'
        # Existing YAML is authoritative; never merge older values into it.
        values = {} if os.path.lexists(config) else _values(_read_env(env_file or root / '.env'))
        plan = _project_plan(root)
        results: dict[str, str] = {}
        if values:
            _create(config, _yaml(values))
            results['config'] = 'created evolis.yaml'
        if plan is not None:
            _publish_projects(plan)
            results['projects'] = 'created evolis/projects.yaml; retained projects.json.bak'
        return results
    except MigrationError:
        raise
    except (OSError, ValueError, TypeError, YAMLError, RecursionError):
        raise MigrationError('Migration stopped: invalid legacy settings or unable to publish Profile files.') from None
