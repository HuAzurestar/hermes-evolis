"""Project integration status and adapt explicit operator-only Multica diagnostics."""

import shutil
import stat

from evolis.connectors.git.workspace import REPOSITORIES, WorkspaceError, repository_registry
from evolis.connectors.multica import multica_integration
from evolis.contracts.dashboard_integrations import (
    IntegrationConfiguration,
    IntegrationProviders,
    IntegrationStatus,
    MulticaAgents,
    MulticaConnectionRequest,
    MulticaConnectionTest,
    MulticaWorkspaceRequest,
    MulticaWorkspaces,
)
from evolis.surfaces.dashboard.dashboard_multica import integration_config_document, save_integration_document

from .access import APIError
from .read_common import safe_identifier, safe_text

__all__ = [
    'get_integrations', 'get_configuration', 'save_configuration', 'get_integration_providers',
    'check_multica_connection', 'discover_multica_workspaces', 'discover_multica_agents',
]


_SETTINGS_LIMIT = 16000


def _root(views):
    if not views.integrations_enabled:
        raise APIError(403)
    return views.queries.root


def _check_local_file(root, relative):
    path = root / relative
    try:
        if path.resolve() != path or path.is_symlink():
            raise APIError(503)
        info = path.lstat()
    except FileNotFoundError:
        return
    except (OSError, RuntimeError) as exc:
        raise APIError(503) from exc
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise APIError(503)


def _multica_root(views):
    root = _root(views)
    _check_local_file(root, multica_integration.CONFIG)
    return root


def _config(root):
    try:
        return multica_integration.load_config(root)
    except WorkspaceError as exc:
        raise APIError(503) from exc


def get_integrations(views, _dashboard, _params) -> IntegrationStatus:
    config = _config(_multica_root(views))
    return IntegrationStatus(enabled=config['enabled'], default_connection=config['default_connection'],
                             connection_count=len(config['connections']))


def get_configuration(views, _dashboard, _params):
    root = _multica_root(views)
    try:
        revision, encoded = integration_config_document(multica_integration, root)
        return IntegrationConfiguration(revision=revision, settings_json=encoded)
    except ValueError as exc:
        raise APIError(503) from exc


def save_configuration(views, _dashboard, _params, body):
    root = _multica_root(views)
    if len(body.settings_json.encode()) > _SETTINGS_LIMIT:
        raise APIError(400)
    _check_local_file(root, multica_integration.CONFIG.with_suffix('.lock'))
    result = save_integration_document(multica_integration, root, body.revision, body.settings_json)
    if result is None:
        raise APIError(409)
    return IntegrationConfiguration(revision=result[0], settings_json=result[1])


def _host_status(command):
    if command is None:
        return {'adapter': 'reserved', 'local_cli': 'not_checked'}
    return {'adapter': 'implemented', 'local_cli': 'detected' if shutil.which(command) else 'not_detected'}


def get_integration_providers(views, _dashboard, _params) -> IntegrationProviders:
    root = _root(views)
    count = None
    try:
        _check_local_file(root, REPOSITORIES)
        rows = repository_registry(root)
        state = 'not_present' if rows is None else 'configured' if rows else 'empty'
        count = len(rows) if rows is not None else None
    except (APIError, WorkspaceError):
        state = 'unavailable'
    return IntegrationProviders.model_validate({
        'github_registry': state, 'github_repository_count': count, 'github_cli_detected': bool(shutil.which('gh')),
        's3': 'reserved', 'hermes': _host_status('hermes'), 'claude_code': _host_status('claude'),
        'pi': _host_status('pi'), 'codex': _host_status(None), 'antigravity': _host_status(None),
    })


def _diagnostic(views, backend, connection, workspace=None):
    # The transport must have verified operator proxy, Origin and CSRF before dispatch.
    root = _multica_root(views)
    config = _config(root)
    if not config['enabled']:
        raise APIError(409)
    saved = config['connections'].get(connection)
    if saved is None:
        raise APIError(404)
    if (workspace is not None and saved['workspace_policy'] == 'allowlist'
            and workspace not in saved['allowed_workspace_ids']):
        raise APIError(403)
    args = (root, connection) if workspace is None else (root, connection, workspace)
    try:
        # The connector rechecks connection, policy and provider visibility independently.
        return backend(*args)
    except (WorkspaceError, OSError) as exc:
        raise APIError(503) from exc


def check_multica_connection(views, _dashboard, _params, body: MulticaConnectionRequest) -> MulticaConnectionTest:
    result = _diagnostic(views, multica_integration.test_connection, body.connection)
    return MulticaConnectionTest(ok=result['ok'], workspace_count=result['workspace_count'])


def discover_multica_workspaces(views, _dashboard, _params, body: MulticaConnectionRequest) -> MulticaWorkspaces:
    result = _diagnostic(views, multica_integration.list_workspaces, body.connection)
    return MulticaWorkspaces.model_validate({'workspaces': [
        {'id': row['id'], 'slug': safe_identifier(row['slug']), 'name': safe_text(row['name']),
         'is_default': row.get('is_default') is True} for row in result
    ]})


def discover_multica_agents(views, _dashboard, _params, body: MulticaWorkspaceRequest) -> MulticaAgents:
    result = _diagnostic(views, multica_integration.list_agents, body.connection, body.workspace_id)
    return MulticaAgents.model_validate({'workspace_id': body.workspace_id, 'agents': [
        {'id': row['id'], 'name': safe_text(row['name']), 'status': row['status'],
         'online': row['online'], 'platform': row['platform']} for row in result
    ]})
