"""Explicit, non-secret conversion of legacy Profile configuration."""
import os
from collections.abc import Callable, Mapping
from io import StringIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, cast

from dotenv.parser import parse_stream
from ruamel.yaml import YAML, YAMLError

from evolis.contracts import config as contract
from evolis.gateway.train_wake import notify_train

from . import workflow_config
from .profile_document import parse_yaml, split_projects
from .project_context import PROJECTS, PROJECTS_YAML
from .snapshot import ProfileSnapshot, load_snapshot

__all__ = ['MigrationError', 'legacy_dotenv_names', 'migrate_config', 'migration_report', 'policy_sources']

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
            raise MigrationError('Duplicate setting in legacy .env.')
        result[key] = value
    return result


def _present(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    if path.is_symlink() or not path.is_file():
        raise MigrationError('Expected a regular, non-symlink configuration file.')
    return True


def _read_env(env_file: Path) -> dict[str, str]:
    # No interpolation or process environment, even for an explicit --env-file.
    if not _present(env_file):
        return {}
    with env_file.open(encoding='utf-8-sig') as stream:
        pairs: list[tuple[str, str]] = []
        for entry in parse_stream(stream):
            if entry.error:
                raise MigrationError('Invalid legacy .env syntax.')
            if entry.key in _LEGACY_FIELDS and entry.value is not None:
                pairs.append((entry.key, entry.value))
        return _unique(pairs)


def _values(env: Mapping[str, str], settings: dict[str, object]) -> dict[str, Any]:
    if not env:
        return {}
    resolve: Callable[..., contract.EvolisConfig] = _member(contract, 'resolve_config')
    effective = resolve(yaml=settings, env=env).model_dump()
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
    writer = YAML(typ='rt', pure=True)
    writer.default_flow_style = False
    output = StringIO()
    dump: Callable[[dict[str, Any], StringIO], None] = _member(writer, 'dump')
    dump(data, output)
    return output.getvalue()


# These sources have independent readers and permissions. They cannot safely
# be folded into a workflow override (e.g. a repository fallback is not a pin).
_EXTERNAL = ('repositories.json', 'multica.json', 'multica-roles.json', 'integrations/multica.json',
             'preview.json', *(f'{name}.json' for name in workflow_config.WORKFLOWS))


def _check_paths(root: Path) -> None:
    directories = (root, root / 'evolis', root / workflow_config.DIRECTORY)
    if not root.is_dir() or any(path.is_symlink() for path in directories):
        raise MigrationError('Invalid or redirected Profile configuration directory.')
    for path in (PROJECTS, PROJECTS_YAML, Path('evolis/repositories.json')):
        _present(root / path)
    if (root / PROJECTS).exists() and (root / PROJECTS_YAML).exists():
        raise MigrationError('Refusing to replace projects.yaml: choose one legacy project registry.')


def _policies(snapshot: ProfileSnapshot) -> tuple[dict[str, str], dict[str, object]]:
    sources: dict[str, str] = {}
    additions: dict[str, object] = {}
    if snapshot.project_source:
        sources['projects'] = snapshot.project_source.as_posix()
        if snapshot.project_source == PROJECTS:
            additions = snapshot.projects.model_dump(by_alias=True, exclude_unset=True)
    workflows: dict[str, object] = {}
    for name in workflow_config.WORKFLOWS:
        key = f'workflow_configs.{name}'
        if snapshot.inline_override(name) is not None:
            sources[key] = contract.DAEMON_CONFIG
        elif (value := workflow_config.legacy_override(snapshot.root, name)) is not None:
            workflows[name] = value
            sources[key] = (workflow_config.DIRECTORY / f'{name}.json').as_posix()
    if workflows:
        additions['workflow_configs'] = workflows
    return sources, additions


def _inventory(root: Path, sources: dict[str, str]) -> dict[str, object]:
    legacy = sorted(path for path in sources.values() if path.endswith('.json'))
    return {
        'policy_sources': sources,
        'legacy_json': legacy,
        'separate_sources': [f'evolis/{name}' for name in _EXTERNAL if (root / 'evolis' / name).is_file()],
        'warnings': ['Legacy JSON fallback is deprecated. Run evolis config migrate --dry-run.'] if legacy else [],
    }


def policy_sources(snapshot: ProfileSnapshot) -> dict[str, object]:
    """Show only fixed paths, never project, provider or workflow values."""
    try:
        sources, _ = _policies(snapshot)
        return _inventory(snapshot.root, sources)
    except (OSError, ValueError, TypeError, RecursionError, OverflowError):
        raise MigrationError('Invalid or unreadable workflow configuration.') from None


def _editable(original: bytes | None) -> dict[str, object]:
    if original is None:
        return {}
    # Only round-trip already validated YAML. Preserve operator comments when adding fields.
    text = original.decode('utf-8')
    safe = parse_yaml(text)
    load: Callable[[str], dict[str, object]] = _member(YAML(typ='rt', pure=True), 'load')
    document = load(text)
    if not isinstance(safe, dict) or document != safe:
        raise MigrationError('Cannot safely edit evolis.yaml.')
    return document


def _merge(document: dict[str, object], additions: dict[str, object]) -> None:
    for key, value in additions.items():
        if key in ('workflow_configs', 'dashboard', 'daemon') and key in document:
            existing = cast(dict[str, object], document[key])
            for field, item in cast(dict[str, object], value).items():
                existing[field] = item
        else:
            document[key] = value


def _render(document: dict[str, object]) -> str:
    text = _yaml(document)
    parsed = parse_yaml(text)
    if not isinstance(parsed, dict) or parsed != document:
        raise MigrationError('Cannot preserve settings in evolis.yaml.')
    candidate = cast(dict[str, object], parsed)
    workflow_config.inline_overrides(candidate)
    registry = split_projects(candidate)
    if registry:
        contract.ProjectsConfig.model_validate(registry)
    contract.EvolisConfig.model_validate(candidate)
    return text


def _original(path: Path) -> bytes | None:
    return path.read_bytes() if _present(path) else None


def _publish_profile_yaml(path: Path, text: str, original: bytes | None) -> None:
    with NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            if original is None:
                os.link(temp, path)  # Never clobber a concurrent first writer.
            elif _original(path) != original:
                raise MigrationError('evolis.yaml changed during migration; preview again.')
            else:
                os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def _plan(snapshot: ProfileSnapshot, env_file: Path, document: dict[str, object]
          ) -> tuple[dict[str, str], dict[str, str]]:
    sources, additions = _policies(snapshot)
    changes = {key: path for key, path in sources.items() if path.endswith('.json')}
    settings = document.copy()
    split_projects(settings)
    settings.pop('workflow_configs', None)
    env = _read_env(env_file)
    missing = {k: v for k, v in env.items() if snapshot.sources[_LEGACY_FIELDS[k]] == 'default'}
    for key in missing:
        changes[_LEGACY_FIELDS[key]] = key
    _merge(document, _values(missing, settings))
    _merge(document, additions)
    return sources, changes


def migration_report(root: Path, *, env_file: Path | None = None, dry_run: bool = False) -> dict[str, object]:
    """Validate the complete plan first; the only publication is the Profile YAML."""
    try:
        _check_paths(root)
        config = root / contract.DAEMON_CONFIG
        original = _original(config)
        if env_file is not None and not _present(env_file):
            raise MigrationError('Explicit --env-file does not exist.')
        snapshot = load_snapshot(root, env={})
        document = _editable(original)
        preserved = sorted(key for key, source in snapshot.sources.items() if source == 'yaml')
        sources, changes = _plan(snapshot, env_file or root / '.env', document)
        action = 'create' if original is None else 'update'
        # A preview describes current readers; a successful write switches them to YAML.
        active = {k: config.name if not dry_run and k in changes else v for k, v in sources.items()}
        report = {
            **_inventory(root, active), 'target': config.name, 'dry_run': dry_run,
            'action': action if changes else 'unchanged', 'planned': changes,
            'migrated': {} if dry_run else changes, 'credentials': 'unchanged',
            'preserved_settings': preserved, 'legacy_files': 'unchanged',
            'rollback': 'Remove migrated policy sections to use JSON again. Dotenv requires explicit import.',
        }
        if changes:
            text = _render(document)
            if not dry_run:
                _publish_profile_yaml(config, text, original)
                notify_train(root / 'evolis')
        return report
    except MigrationError:
        raise
    except (OSError, ValueError, TypeError, YAMLError, RecursionError, OverflowError):
        raise MigrationError('Migration stopped: invalid settings or unable to publish evolis.yaml.') from None


def migrate_config(root: Path, *, env_file: Path | None = None, dry_run: bool = False) -> Mapping[str, str]:
    """Return the changed fields and their non-secret sources (planned fields for dry runs)."""
    report = migration_report(root, env_file=env_file, dry_run=dry_run)
    return cast(dict[str, str], report['planned'])
