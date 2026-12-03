"""Profile-owned project routes and immutable, non-secret Run context."""
from copy import deepcopy
import json
from pathlib import Path
import re
from urllib.parse import urlsplit
from uuid import UUID

from .workspace import WorkspaceError, _unique_keys, github_repository, local_repository

PROJECTS = Path('evolis/projects.json')
_KEY = re.compile(r'[a-z0-9][a-z0-9_-]{0,63}', re.ASCII)
_RESOURCES = ('repositories', 'collaboration', 'trackers', 'hosts')
GITHUB_TOKEN_PREFIX = 'EVOLIS_GITHUB_TOKEN_'
_GITHUB_TOKEN_REF = re.compile(GITHUB_TOKEN_PREFIX + r'[A-Z][A-Z0-9_]{0,63}', re.ASCII)


def github_token_reference(value):
    return isinstance(value, str) and bool(_GITHUB_TOKEN_REF.fullmatch(value))


def _key(value):
    if not isinstance(value, str) or not _KEY.fullmatch(value):
        raise ValueError('Invalid project identifier or reference.')
    return value


def _context(value):
    if not isinstance(value, dict) or value.keys() - set(_RESOURCES):
        raise ValueError('Invalid project context.')
    return {kind: _key(ref) for kind, ref in value.items()}


def _uuid(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError('Invalid Multica identity.')
    return value


def _hosts(rows):
    if not isinstance(rows, dict):
        raise ValueError('Invalid project hosts.')
    for ref, row in rows.items():
        _key(ref)
        if not isinstance(row, dict) or row.keys() - {'platform', 'capabilities', 'preview'}:
            raise ValueError('Invalid project host.')
        if row.get('platform') not in ('macos', 'windows', 'linux'):
            raise ValueError('Invalid host platform.')
        capabilities = row.get('capabilities', [])
        if not isinstance(capabilities, list) or len({_key(cap) for cap in capabilities}) != len(capabilities):
            raise ValueError('Invalid host capabilities.')
        if 'preview' not in row:
            continue
        preview = row['preview']
        if not isinstance(preview, dict) or preview.keys() - {
                'exposure_mode', 'public_origin', 'allowed_tailscale_users', 'ports', 'path_prefix'}:
            raise ValueError('Invalid host preview configuration.')
        mode = preview.get('exposure_mode')
        if mode not in ('tailscale', 'lan', 'local'):
            raise ValueError('Invalid host preview mode.')
        origin = preview.get('public_origin')
        if origin is not None:
            if (not isinstance(origin, str) or re.search(r'[\s\x00-\x1f\\]', origin)
                    or not re.fullmatch(r'https?://[A-Za-z0-9.-]+(?::[0-9]{1,5})?', origin)):
                raise ValueError('Invalid preview origin.')
            parsed = urlsplit(origin)
            if parsed.port == 0 or (mode == 'tailscale' and parsed.scheme != 'https'):
                raise ValueError('Invalid preview origin.')
        users = preview.get('allowed_tailscale_users', [])
        if (not isinstance(users, list) or any(not isinstance(user, str) or not re.fullmatch(
                r'[A-Za-z0-9_.+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}', user) for user in users)
                or len(set(users)) != len(users) or (mode == 'tailscale') != bool(users)
                or mode == 'tailscale' and not origin):
            raise ValueError('Invalid preview access policy.')
        ports = preview.get('ports', [])
        if (not isinstance(ports, list) or any(type(port) is not int or not 1 <= port <= 65535 for port in ports)
                or len(set(ports)) != len(ports)):
            raise ValueError('Invalid preview port pool.')
        if 'path_prefix' in preview and (not isinstance(preview['path_prefix'], str) or not re.fullmatch(
                r'(?:/[a-zA-Z0-9_-]+)+', preview['path_prefix'])):
            raise ValueError('Invalid preview path prefix.')


def _parse(payload):
    if not isinstance(payload, dict) or payload.keys() - {'global', 'projects'} or 'projects' not in payload:
        raise ValueError('Invalid project registry.')
    global_defaults = _context(payload.get('global', {}))
    projects = payload['projects']
    if not isinstance(projects, dict):
        raise ValueError('Invalid projects.')
    routes = {}
    for project, row in projects.items():
        _key(project)
        if not isinstance(row, dict) or row.keys() - {
                'repositories', 'defaults', 'multica', 'workflow_configs', 'hosts', 'multica_inventory',
                'repository_auth'}:
            raise ValueError('Invalid project entry.')
        _hosts(row.get('hosts', {}))
        repos = row.get('repositories')
        if not isinstance(repos, dict) or not repos:
            raise ValueError('A project needs at least one repository.')
        for alias, slug in repos.items():
            _key(alias)
            if not (github_repository(slug) or local_repository(slug)):
                raise ValueError('Invalid registered repository slug.')
        auth = row.get('repository_auth', {})
        registered = {slug.casefold(): slug for slug in repos.values()}
        if not isinstance(auth, dict) or any(key not in registered or not github_repository(registered[key])
                                             or not github_token_reference(ref) for key, ref in auth.items()):
            raise ValueError('Invalid repository authentication reference.')

        defaults = _context(row.get('defaults', {}))
        overrides = row.get('workflow_configs', {})
        if not isinstance(overrides, dict):
            raise ValueError('Invalid workflow configuration references.')
        for workflow, values in overrides.items():
            _key(workflow)
            _context(values)
        for values in (defaults, *overrides.values()):
            if 'repositories' in values and values['repositories'] not in repos:
                raise ValueError('Unknown project repository alias.')
        links = row.get('multica', [])
        if not isinstance(links, list):
            raise ValueError('Invalid tracker routes.')
        for link in links:
            if not isinstance(link, dict) or link.keys() != {'connection', 'workspace_id', 'project_id'}:
                raise ValueError('Invalid tracker route.')
            route = (_key(link['connection']), _uuid(link['workspace_id']), _uuid(link['project_id']))
            if route in routes:
                raise ValueError('Duplicate tracker route.')
            routes[route] = project
        if 'multica_inventory' in row:
            inventory = row['multica_inventory']
            if not isinstance(inventory, dict) or inventory.keys() != {
                    'connection', 'workspace_id', 'agent_ids', 'runtime_ids'}:
                raise ValueError('Invalid Multica inventory.')
            workspace_id = _uuid(inventory['workspace_id'])
            connection = _key(inventory['connection'])
            if {(link['connection'], link['workspace_id']) for link in links} != {(connection, workspace_id)}:
                raise ValueError('Inventory does not match the current Multica route.')
            for key in ('agent_ids', 'runtime_ids'):
                ids = inventory[key]
                if not isinstance(ids, list) or len({_uuid(item) for item in ids}) != len(ids):
                    raise ValueError('Invalid Multica inventory IDs.')
    return global_defaults, projects, routes


def load_projects(root):
    path = Path(root) / PROJECTS
    try:
        raw = path.read_text(encoding='utf-8')
    except FileNotFoundError:
        if not path.is_symlink():
            return {}, {}, {}
        raise WorkspaceError('Invalid evolis/projects.json.') from None
    except (OSError, ValueError):
        raise WorkspaceError('Invalid evolis/projects.json.') from None
    try:
        return _parse(json.loads(raw, object_pairs_hook=_unique_keys))
    except (ValueError, TypeError, RecursionError):
        # Do not expose arbitrary input, including unexpected credential fields.
        raise WorkspaceError('Invalid evolis/projects.json.') from None


def project_route(registry, issue):
    if not issue:
        return None
    return registry[2].get(tuple(issue.get(key) for key in ('connection', 'workspace_id', 'project_id')))


def project_repository(registry, project, selection=None):
    """Resolve a project-qualified alias or slug; never fall back across projects."""
    if selection is not None and not isinstance(selection, str):
        raise WorkspaceError('Invalid project repository selection.')
    global_defaults, projects, _ = registry
    row = projects[project]
    repos = row['repositories']
    if selection is None:
        selection = row.get('defaults', {}).get('repositories', global_defaults.get('repositories'))
        if selection is None:
            return next(iter(repos.values())) if len(repos) == 1 else None
    selection = selection.casefold()
    if selection in repos:
        return repos[selection]
    for slug in repos.values():
        if slug.casefold() == selection:
            return slug
    raise WorkspaceError('The repository is not in the mapped project.')


def freeze_project_context(registry, project, workflow_config, repository):
    """Return copied reference IDs, not provider settings or credential material."""
    global_defaults, projects, _ = registry
    row = projects[project]
    overrides = row.get('workflow_configs', {}).get(workflow_config, {})
    defaults = {**global_defaults, **row.get('defaults', {}), **overrides}
    # The authorized launch selection is the final authority for the repository.
    defaults['repositories'] = repository
    snapshot = {'project': project, 'workflow_config': workflow_config, 'resources': deepcopy(defaults)}
    if ref := row.get('repository_auth', {}).get(repository.casefold()):
        snapshot['github_token_ref'] = ref
    if host := row.get('hosts', {}).get(defaults.get('hosts')):
        # Keep the rule itself frozen; status is a live observation, not part of policy.
        snapshot['host_policy'] = deepcopy(host)
    return snapshot
