"""Operator-owned Multica configuration and narrowly projected CLI reads."""

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from ...core.config import environment
from ...gateway import multica  # noqa: TID252 - relocatable Hermes payload
from ..git import workspace

generic_child_env = environment.generic_child_env
WorkspaceError = workspace.WorkspaceError
github_repository = workspace.github_repository

_ASCII_SPACE = 32
_ASCII_DEL = 127
CONFIG = Path('evolis/integrations/multica.json')
_UUID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')
_NAME = re.compile(r'[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,127}')
_ENV = re.compile(r'[A-Z_][A-Z0-9_]{0,127}')
_SLUG = re.compile(r'[a-z0-9][a-z0-9-]{0,79}')
# Escape the literal hyphen for the HTML pattern attribute as well as Python.
ROLE_NAME_PATTERN = r'[a-z][a-z0-9\-]{0,63}'
_ROLE_NAME = re.compile(ROLE_NAME_PATTERN)
_CLI_PATH_ENV = 'MULTICA_CLI_PATH'


class MulticaReadFailure(WorkspaceError):
    """A fixed category and numeric codes, never command output or arguments."""

    def __init__(self, kind: str, **codes):
        self.facts: dict[str, str | int] = {'kind': kind, **{k: v for k, v in codes.items() if type(v) is int}}
        detail = ', '.join(f'{k}={v}' for k, v in self.facts.items() if k != 'kind')
        suffix = f'{kind}, {detail}' if detail else kind
        super().__init__(f'Could not read via the configured Multica CLI ({suffix}).')


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _uuid(value):
    return _matches(_UUID, value)


def _name(value):
    return _matches(_NAME, value) and not value.endswith('.')


def valid_role_name(value):
    return _matches(_ROLE_NAME, value)


def _repo(value):
    return (isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', value)
            and not set(value.split('/')) & {'.', '..'})


def _url(value):
    try:
        u = urlsplit(value)
        if (u.scheme == 'https' and u.hostname and u.username is None and u.password is None
                and u.port != 0 and not u.query and not u.fragment
                and re.fullmatch(r'(?:/[a-zA-Z0-9_-]+)*/?', u.path)
                and all(_ASCII_SPACE < ord(c) < _ASCII_DEL and c not in '\\%?#' for c in value)
                and re.fullmatch(r'(?:[a-zA-Z0-9.-]+|\[[a-fA-F0-9:]+\])(?::[0-9]+)?', u.netloc)):
            return u
    except (ValueError, TypeError, AttributeError):
        pass
    raise WorkspaceError('Expected a canonical HTTPS Multica URL without credentials or query.')


def _server(url):
    u = _url(url)
    host = f'[{u.hostname}]' if ':' in u.hostname else u.hostname
    return 'https://' + host + (f':{u.port}' if u.port not in (None, 443) else '') + u.path.rstrip('/')


def _text(value, limit=160):
    return (isinstance(value, str) and 0 < len(value) <= limit and bool(value.strip())
            and not any(ord(c) < _ASCII_SPACE or ord(c) == _ASCII_DEL for c in value))


def _cli_path(path):
    if (not isinstance(path, str) or any(ord(c) < _ASCII_SPACE or ord(c) == _ASCII_DEL for c in path)
            or not Path(path).is_absolute() or Path(path.rstrip(' .')).suffix.lower() in ('.cmd', '.bat')):
        raise WorkspaceError('Multica cli_path must be an absolute executable path, not a batch file.')
    return path


def _effective_cli(configured):
    if configured is not None:
        return configured
    override = environment.environment_value(_CLI_PATH_ENV)
    return _cli_path(override) if override is not None else 'multica'


def _credential(env_var):
    if env_var.upper() == environment.MASTER_KEY_ENV:
        return None
    token = environment.environment_value(env_var)
    return token if token and token.strip() and not any(c in token for c in '\x00\r\n') else None


def credential_available(env_var):
    """Expose only availability of a configured credential, never its value."""
    return _credential(env_var) is not None


def _policy_allows(connection, workspace_id):
    return connection['workspace_policy'] == 'all' or workspace_id in connection['allowed_workspace_ids']


def _connection(raw):
    if not isinstance(raw, dict) or raw.keys() - {
            'label', 'server_url', 'auth', 'workspace_policy', 'allowed_workspace_ids', 'roles',
            'defaults', 'cli_path'} or not _text(raw.get('label')):
        raise WorkspaceError('Invalid Multica connection settings.')
    server = _server(raw.get('server_url'))
    auth = raw.get('auth')
    if (isinstance(auth, dict) and auth.get('type') == 'cli_profile'
            and auth.keys() <= {'type', 'cli_profile'}):
        profile = auth.get('cli_profile', '')
        if profile != '' and not _name(profile):
            raise WorkspaceError('Invalid Multica CLI profile name.')
        auth = {'type': 'cli_profile', **({'cli_profile': profile} if profile else {})}
    elif not (isinstance(auth, dict) and auth.keys() == {'type', 'env_var'}
              and auth['type'] == 'env' and _matches(_ENV, auth['env_var'])):
        raise WorkspaceError('Configure a Multica CLI profile or an environment-variable reference, not a token.')
    policy, ids = raw.get('workspace_policy', 'all'), raw.get('allowed_workspace_ids', [])
    if (policy not in ('all', 'allowlist') or not isinstance(ids, list) or not all(map(_uuid, ids))
            or len(set(ids)) != len(ids)):
        raise WorkspaceError('Invalid Multica workspace policy.')
    roles = raw.get('roles', {})
    if not isinstance(roles, dict):
        raise WorkspaceError('Invalid Multica workspace roles.')
    for workspace_id, bindings in roles.items():
        if not _uuid(workspace_id) or not isinstance(bindings, dict) or any(
                not valid_role_name(role) or not isinstance(row, dict) or row.keys() != {'agent_id', 'platform', 'label'}
                or not _uuid(row['agent_id']) or not _text(row['platform'], 40) or not _text(row['label'])
                for role, row in bindings.items()):
            raise WorkspaceError('Invalid Multica workspace roles.')
    result = {'label': raw['label'], 'server_url': server, 'auth': dict(auth), 'workspace_policy': policy,
              'allowed_workspace_ids': list(ids),
              'roles': {w: {name: dict(row) for name, row in bindings.items()} for w, bindings in roles.items()}}
    if 'cli_path' in raw:
        result['cli_path'] = _cli_path(raw['cli_path'])
    if 'defaults' in raw:
        defaults = raw['defaults']
        if not isinstance(defaults, dict) or any(
                not _uuid(w) or not isinstance(v, dict) or v.keys() - {'project_id', 'repository'}
                or (v.get('project_id') is not None and not _uuid(v['project_id']))
                or ('repository' in v and not _repo(v['repository'])) for w, v in defaults.items()):
            raise WorkspaceError('Invalid Multica workspace defaults.')
        result['defaults'] = {w: dict(v) for w, v in defaults.items()}
    return result


def _validated(raw):
    if (not isinstance(raw, dict) or raw.keys() != {'enabled', 'default_connection', 'connections'}
            or type(raw['enabled']) is not bool or not isinstance(raw['connections'], dict)
            or not all(map(_name, raw['connections']))):
        raise WorkspaceError('Invalid Multica integration configuration.')
    default = raw['default_connection']
    if default is not None and (not _name(default) or default not in raw['connections']):
        raise WorkspaceError('Invalid Multica default connection.')
    return {'enabled': raw['enabled'], 'default_connection': default,
            'connections': {name: _connection(cfg) for name, cfg in raw['connections'].items()}}


def _unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('Duplicate JSON keys')
    return result


def _load(profile_root):
    try:
        text = (Path(profile_root) / CONFIG).read_text(encoding='utf-8-sig')
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise WorkspaceError('Could not read the Multica integration configuration.') from None
    try:
        raw = json.loads(text, object_pairs_hook=_unique_keys)
        ids = raw.pop('_connection_ids', {}) if isinstance(raw, dict) else {}
        cfg = _validated(raw)
        if (not isinstance(ids, dict) or ids.keys() - cfg['connections'].keys()
                or any(value is not None and not _uuid(value) for value in ids.values())):
            raise WorkspaceError('Invalid Multica connection identity metadata.')
        return {**cfg, '_connection_ids': ids}
    except (ValueError, RecursionError) as exc:
        if isinstance(exc, WorkspaceError):
            raise
        raise WorkspaceError('Invalid Multica integration configuration.') from None


def load_config(profile_root):
    """Return public settings (including references, never credential values)."""
    config = _load(profile_root)
    if config is None:
        return {'enabled': False, 'default_connection': None, 'connections': {}}
    return {key: config[key] for key in ('enabled', 'default_connection', 'connections')}


def save_config(profile_root, config):
    """Validate before atomic replacement; only the operator should call this."""
    config = _validated(config)
    path = Path(profile_root) / CONFIG
    previous = _load(profile_root) if path.exists() else None
    old_connections = previous['connections'] if previous else {}
    old_ids = previous['_connection_ids'] if previous else {}
    ids = {name: old_ids.get(name) if name in old_connections
           and _fingerprint(connection) == _fingerprint(old_connections[name]) else str(uuid4())
           for name, connection in config['connections'].items()}
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump({**config, '_connection_ids': ids}, stream, ensure_ascii=True, indent=2)
            stream.write('\n')
        os.replace(temporary, path)
    except OSError:
        raise WorkspaceError('Could not save the Multica integration configuration.') from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _active(cfg) -> dict:
    if cfg is None or not cfg['enabled']:
        raise WorkspaceError('The Multica integration is not configured or is disabled.')
    return cfg


def _named(cfg, name):
    cfg = _active(cfg)
    if not _name(name) or name not in cfg['connections']:
        raise WorkspaceError('The Multica connection is not configured.')
    return cfg['connections'][name]


def _command(connection, cfg, *, cli=None):
    # Prevent ambient Multica settings from overriding or leaking across named
    # connections. The CLI accepts MULTICA_TOKEN and prioritizes it over login.
    private = {_CLI_PATH_ENV, 'MULTICA_TOKEN', 'MULTICA_WORKSPACE_ID', 'MULTICA_SERVER_URL', 'MULTICA_DEBUG'} | {
        c['auth']['env_var'] for c in cfg['connections'].values() if c['auth']['type'] == 'env'}
    env = {k: v for k, v in generic_child_env().items() if k.upper() not in private}
    command = [cli if cli is not None else _effective_cli(connection.get('cli_path'))]
    auth = connection['auth']
    if auth['type'] == 'cli_profile':
        if profile := auth.get('cli_profile'):
            command += ['--profile', profile]
    else:
        token = _credential(auth['env_var'])
        if token is None:
            raise WorkspaceError('The configured Multica credential environment variable is unavailable.')
        env['MULTICA_TOKEN'] = token
    return [*command, '--server-url', connection['server_url']], env


def _fingerprint(connection, *, cli=None):
    route = [connection['server_url'], connection['auth'], cli if cli is not None else connection.get('cli_path', 'multica')]
    return hashlib.sha256(json.dumps(route, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _bound_fingerprint(cfg, name, *, cli=None):
    connection = cfg['connections'][name]
    route = _fingerprint(connection, cli=cli if cli is not None else _effective_cli(connection.get('cli_path')))
    generation = cfg['_connection_ids'].get(name)
    return hashlib.sha256(f'{generation}:{route}'.encode()).hexdigest() if generation else route


def profile_command(root, connection, cfg, *, cli=None):
    command, env = _command(connection, cfg, cli=cli)
    name = next(k for k, item in cfg['connections'].items() if item is connection)
    generation = _bound_fingerprint(cfg, name, cli=command[0])
    return [multica.Endpoint(command[0], root, generation), *command[1:]], env


def _read_json(command: list[str], env: Mapping[str, str] | None = None) -> Any:
    try:
        return multica.read_json(command, generic_child_env(env), pairs=_unique_keys,
                                 transient=workspace.network.transient_remote, backoff=workspace.network.READ_BACKOFF)
    except multica.Failure as exc:
        raise MulticaReadFailure(exc.kind, **exc.facts) from None


def _rows(data, key):
    if isinstance(data, dict):
        data = data.get(key)
    if not isinstance(data, list) or not all(isinstance(row, dict) for row in data):
        raise MulticaReadFailure('invalid_response')
    return data


# Shared CLI response validators; keep the legacy names for existing consumers.
is_uuid = _uuid
valid_label = _text
read_json = _read_json
response_rows = _rows


def _workspaces(connection, command, env):
    rows = _rows(_read_json([*command, 'workspace', 'list', '--output', 'json'], env), 'workspaces')
    ids = set()
    result = []
    for row in rows:
        wid, slug = row.get('id'), row.get('slug')
        if not _uuid(wid) or wid in ids or not _matches(_SLUG, slug):
            raise MulticaReadFailure('invalid_response')
        ids.add(wid)
        if _policy_allows(connection, wid):
            result.append({'id': wid, 'slug': slug, 'name': row['name'] if _text(row.get('name')) else slug})
            if row.get('is_default') is True:
                result[-1]['is_default'] = True
    return result


def list_workspaces(profile_root, connection_name):
    cfg = _active(_load(profile_root))
    connection = _named(cfg, connection_name)
    return _workspaces(connection, *_command(connection, cfg))


def test_connection(profile_root, connection_name):
    """Check authentication with a real read; return only a count."""
    return {'ok': True, 'workspace_count': len(list_workspaces(profile_root, connection_name))}


def _require_workspace(connection, workspace_id, command, env):
    _workspace_row(connection, workspace_id, command, env)


def _workspace_row(connection, workspace_id, command, env):
    if _uuid(workspace_id) and _policy_allows(connection, workspace_id):
        for row in _workspaces(connection, command, env):
            if row['id'] == workspace_id:
                return row
    raise WorkspaceError('The Multica workspace is outside the configured or accessible scope.')


def workspace_reader(root, name, workspace_id):
    """Resolve once, verify membership and pin the same connection for subsequent reads."""
    cfg = _active(_load(root))
    connection = _named(cfg, name)
    # Standalone discovery reads use the same transport as list_workspaces, without creating a Profile ledger.
    command, env = _command(connection, cfg)
    _require_workspace(connection, workspace_id, command, env)
    return command, env, _bound_fingerprint(cfg, name, cli=command[0])


def _platform(row):
    metadata = row.get('metadata')
    device = row.get('device_info')
    for source in (row, metadata, device):
        if isinstance(source, dict):
            for key in ('platform', 'os'):
                value = source.get(key)
                if isinstance(value, str):
                    known = {'windows': 'windows', 'win32': 'windows', 'darwin': 'macos', 'macos': 'macos',
                             'mac os x': 'macos', 'linux': 'linux'}.get(value.casefold())
                    if known:
                        return known
    return None


def list_agents(profile_root, connection_name, workspace_id):
    cfg = _active(_load(profile_root))
    connection = _named(cfg, connection_name)
    command, env = _command(connection, cfg)
    _require_workspace(connection, workspace_id, command, env)
    prefix = [*command, '--workspace-id', workspace_id]
    rows = _rows(_read_json([*prefix, 'agent', 'list', '--output', 'json'], env), 'agents')
    if any(row.get('workspace_id') != workspace_id or not _uuid(row.get('id')) for row in rows):
        raise MulticaReadFailure('invalid_response')
    active = [row for row in rows if not row.get('archived_at')]
    runtime_ids = {row['runtime_id'] for row in active if _uuid(row.get('runtime_id'))}
    runtimes = {}
    if runtime_ids:
        runtime_rows = _rows(_read_json([*prefix, 'runtime', 'list', '--output', 'json'], env), 'runtimes')
        runtimes = {r['id']: r for r in runtime_rows if _uuid(r.get('id')) and r['id'] in runtime_ids
                    and r.get('workspace_id') == workspace_id}
    out = []
    for row in active:
        runtime = runtimes.get(row.get('runtime_id')) if _uuid(row.get('runtime_id')) else None
        runtime = runtime or {}
        configured_platforms = {entry['platform'] for entry in connection['roles'].get(workspace_id, {}).values()
                                if entry['agent_id'] == row['id']}
        runtime_status = runtime.get('status')
        status = row.get('status')
        out.append({'id': row['id'], 'workspace_id': workspace_id,
                    'name': row['name'] if _text(row.get('name')) else row['id'],
                    'status': status if status in ('idle', 'working', 'online', 'offline', 'busy') else None,
                    'online': runtime_status == 'online' if runtime_status in ('online', 'offline') else None,
                    'platform': _platform(runtime) or _platform(row) or (
                        next(iter(configured_platforms)) if len(configured_platforms) == 1 else None)})
    return out


def _legacy_command(profile_root, workspace_id, command, *, cfg=None):
    cfg = _load(profile_root) if cfg is None else cfg
    # The legacy settings return the literal 'multica' only when no path was configured.
    cli = _effective_cli(None if command[0] == 'multica' else command[0])
    if cfg is None:
        return [multica.Endpoint(cli, profile_root), *command[1:]], None
    cfg = _active(cfg)
    if '--server-url' in command and '--profile' in command:
        legacy_route = {'server_url': _server(command[command.index('--server-url') + 1]),
                        'cli_path': command[0], 'auth': {'type': 'cli_profile',
                                                        'cli_profile': command[command.index('--profile') + 1]}}
        matches = [c for c in cfg['connections'].values() if _fingerprint(c) == _fingerprint(legacy_route)]
        if len(matches) == 1:
            command, env = profile_command(profile_root, matches[0], cfg, cli=cli)
            _require_workspace(matches[0], workspace_id, command, env)
            return command, env
    raise WorkspaceError('The legacy Multica route is not authorized by the migrated integration.')


def attach_run(snapshot, issue) -> None:
    """Decorate only the binding copy; the committed decision and wire fields stay unchanged."""
    owner = snapshot.get('run_id')
    if not isinstance(owner, str) or not re.fullmatch('[0-9a-f]{32}', owner):
        return
    if not isinstance(issue, dict) or not _uuid(issue.get('workspace_id')):
        return
    slot = None
    if (snapshot.get('definition') or {}).get('id') == 'math-paper':
        # Mirror _enter_review's reservation, never advance on a read, timeout or status change.
        revisions = sum(1 for r in snapshot['decisions'] if r.get('kind') == 'checkout'
                        and r.get('task_name') == 'review' and r.get('action') == 'revise' and r.get('to') == 'C')
        slot = f'math-review:{revisions + 1}'
    issue['workspace_id'] = multica.BoundWorkspace(issue['workspace_id'], owner, issue.get('issue_id'), slot)


def command_for_bound(profile_root, bound_issue) -> tuple[list[str], dict[str, str] | None]:
    """Resolve a committed route, recheck its authority, and return CLI prefix and environment."""
    cfg = _load(profile_root)
    if not any(key in bound_issue for key in ('connection', 'connection_fingerprint')):
        # Lazy import: the legacy scope/CLI readers also back the old adapters.
        from .multica_intake import _settings
        scopes, command = _settings(Path(profile_root))
        workspace_id = bound_issue.get('workspace_id')
        if (not _uuid(workspace_id) or 'project_id' not in bound_issue
                or not any(s['workspace_id'] == workspace_id and s['project_id'] == bound_issue['project_id']
                           and ('repository' not in bound_issue or _repo(bound_issue['repository'])
                                and s.get('repository', '').casefold() == bound_issue['repository'].casefold())
                           for s in scopes)):
            raise WorkspaceError('The legacy Multica workspace or project is outside the configured scope.')
        return _legacy_command(profile_root, workspace_id, command, cfg=cfg)
    _, command, env = _bound_workspace(profile_root, cfg, bound_issue)
    return command, env


def _bound_workspace(root, cfg, bound_issue):
    cfg = _active(cfg)
    name = bound_issue.get('connection')
    connection = _named(cfg, name)
    cli = _effective_cli(connection.get('cli_path'))
    if bound_issue.get('connection_fingerprint') != _bound_fingerprint(cfg, name, cli=cli):
        raise WorkspaceError('The bound Multica connection, server, CLI, or authentication reference changed.')
    command, env = profile_command(root, connection, cfg, cli=cli)
    workspace = _workspace_row(connection, bound_issue.get('workspace_id'), command, env)
    return f"{connection['server_url']}/{workspace['slug']}", command, env


def bound_issue_url(root, issue, target):
    """Project a verified review target onto its original authenticated route."""
    if not issue or not issue.get('connection') or not _uuid(target.get('issue_id')):
        return None
    if any(issue.get(key) != target.get(key) for key in ('workspace_id', 'issue_id')):
        return None
    try:
        base, _, _ = _bound_workspace(root, _load(root), issue)
    except WorkspaceError:
        return None
    return f"{base}/issues/{target['issue_id']}"
