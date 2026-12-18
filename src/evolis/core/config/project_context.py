"""Profile-owned project routes and immutable, non-secret Run context."""
from __future__ import annotations

import json
import re
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit
from uuid import UUID

from ruamel.yaml import YAML
from ruamel.yaml.constructor import SafeConstructor
from ruamel.yaml.error import YAMLError

from ...connectors.git import workspace
from ...connectors.git.workspace import _unique_keys
from ...contracts import config as config_contract
from .environment import GITHUB_CREDENTIAL_ENV_PREFIX, github_token_reference
from .profile_document import load_document, split_projects

__all__ = [
    'GITHUB_TOKEN_PREFIX', 'PROJECTS', 'PROJECTS_YAML', 'RESOURCE_KINDS', 'ProjectRegistry', 'WorkspaceError',
    'freeze_project_context', 'github_token_reference', 'global_resources', 'load_projects',
    'matched_projects', 'pin_project_registry', 'project_repository', 'project_route',
    'require_registered_projects', 'validate_context_key', 'validate_project_registry',
]

WorkspaceError = workspace.WorkspaceError
PROJECTS = Path('evolis/projects.json')
PROJECTS_YAML = PROJECTS.with_suffix('.yaml')
_KEY = re.compile(r'[a-z0-9][a-z0-9_-]{0,63}', re.ASCII)
RESOURCE_KINDS = ('repositories', 'collaboration', 'trackers', 'hosts')
_MATCH_FIELDS = {'multica_project_id', 'issue_prefix', 'title_prefix', 'label'}
_ISSUE_PREFIX = re.compile(r'[A-Za-z0-9]{1,64}')
_ROUTING_IDENTIFIER = re.compile(rf'({_ISSUE_PREFIX.pattern})-[0-9]{{1,20}}')
GITHUB_TOKEN_PREFIX = GITHUB_CREDENTIAL_ENV_PREFIX
ProjectRegistry = tuple[dict[str, str], dict[str, Any], dict[tuple[str, str, str], str]]
_pinned_registry: ContextVar[tuple[Path, ProjectRegistry] | None] = ContextVar('pinned_project_registry', default=None)


@contextmanager
def pin_project_registry(root: Path, registry: ProjectRegistry) -> Generator[None, None, None]:
    """Use the admitted registry for legacy reads within one policy resolution."""
    token = _pinned_registry.set((root.absolute(), registry))
    try:
        yield
    finally:
        _pinned_registry.reset(token)


def _key(value):
    if not isinstance(value, str) or not _KEY.fullmatch(value):
        raise ValueError('Invalid project identifier or reference.')
    return value


def validate_context_key(value: object) -> str:
    """Validate a project registry identifier or resource reference."""
    return _key(value)


def _context(value):
    if not isinstance(value, dict) or value.keys() - set(RESOURCE_KINDS):
        raise ValueError('Invalid project context.')
    return {kind: _key(ref) for kind, ref in value.items()}


def _uuid(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError('Invalid Multica identity.')
    return value


def _rule_values(value):
    return [value] if isinstance(value, str) else value


def _validate_match(rules):
    if not isinstance(rules, dict) or not rules or rules.keys() - _MATCH_FIELDS:
        raise ValueError('Invalid project match rules.')
    for field, value in rules.items():
        values = _rule_values(value)
        if not isinstance(values, list) or not values:
            raise ValueError('Invalid project match values.')
        for item in values:
            if not isinstance(item, str) or not item.strip():
                raise ValueError('Invalid project match value.')
            if field == 'multica_project_id':
                _uuid(item)
            if field == 'issue_prefix' and not _ISSUE_PREFIX.fullmatch(item):
                raise ValueError('Invalid issue namespace.')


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


def validate_project_registry(payload):
    """Validate parsed registry data and return defaults, projects and route index."""
    if (not isinstance(payload, dict) or payload.keys() - {'global', 'projects', 'default_project'}
            or 'projects' not in payload):
        raise ValueError('Invalid project registry.')
    global_defaults = _context(payload.get('global', {}))
    projects = payload['projects']
    if not isinstance(projects, dict):
        raise ValueError('Invalid projects.')
    if 'default_project' in payload:
        default = _key(payload['default_project'])
        if default not in projects:
            raise ValueError('Unknown default project.')
        global_defaults['default_project'] = default
    routes = {}
    for project, row in projects.items():
        _key(project)
        if not isinstance(row, dict) or row.keys() - {
                'repositories', 'defaults', 'multica', 'workflow_configs', 'hosts', 'multica_inventory',
                'repository_auth', 'match'}:
            raise ValueError('Invalid project entry.')
        if 'match' in row:
            _validate_match(row['match'])
        _hosts(row.get('hosts', {}))
        repos = row.get('repositories')
        if not isinstance(repos, dict) or not repos:
            raise ValueError('A project needs at least one repository.')
        for alias, slug in repos.items():
            _key(alias)
            if not (workspace.github_repository(slug) or workspace.local_repository(slug)):
                raise ValueError('Invalid registered repository slug.')
        auth = row.get('repository_auth', {})
        registered = {slug.casefold(): slug for slug in repos.values()}
        if not isinstance(auth, dict) or any(key not in registered or not workspace.github_repository(registered[key])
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


class _ProjectYamlConstructor(SafeConstructor):
    def flatten_mapping(self, node):
        if any(key.tag == 'tag:yaml.org,2002:merge' for key, _ in node.value):
            raise ValueError('YAML merge keys are not supported in the project registry.')
        super().flatten_mapping(node)


def _configured(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def require_registered_projects(root: Path, projects: config_contract.ProjectsConfig) -> None:
    """Check project references against the Profile repository registrations."""
    if projects.projects:
        projects.require_registered(workspace.repository_registry(root, include_local=True) or {})


def load_projects(root: str | Path) -> ProjectRegistry:
    """Load one Profile registry. Inline replaces the registry; legacy files remain mutually exclusive."""
    root = Path(root)
    pinned = _pinned_registry.get()
    if pinned is not None and pinned[0] == root.absolute():
        return deepcopy(pinned[1])
    try:
        inline = split_projects(load_document(root))
        if inline:
            projects = config_contract.ProjectsConfig.model_validate(inline)
            require_registered_projects(root, projects)
            data = projects.model_dump(by_alias=True, exclude_unset=True)
            return cast(ProjectRegistry, validate_project_registry(data))
    except (ValueError, TypeError, RecursionError, OverflowError):
        raise WorkspaceError('Invalid evolis.yaml project registry.') from None
    return _legacy_projects(root)


def _legacy_projects(root: Path) -> ProjectRegistry:
    configured = []
    for config in (PROJECTS, PROJECTS_YAML):
        try:
            if _configured(root / config):
                configured.append(config)
        except OSError:
            raise WorkspaceError(f'Invalid {config.as_posix()}.') from None
    if not configured:
        return {}, {}, {}
    if len(configured) != 1:
        raise WorkspaceError('Configure only one of evolis/projects.json or evolis/projects.yaml.')
    config, = configured
    path = root / config
    try:
        if not path.is_file():
            raise ValueError('Expected a registry file.')
        raw = path.read_text(encoding='utf-8')
        if config == PROJECTS_YAML:
            yaml = YAML(typ='safe', pure=True)
            yaml.Constructor = _ProjectYamlConstructor
            return validate_project_registry(yaml.load(raw))
        return validate_project_registry(json.loads(raw, object_pairs_hook=_unique_keys))
    except (OSError, ValueError, TypeError, RecursionError, OverflowError, YAMLError):
        # Parser diagnostics can contain raw configuration, including credentials.
        raise WorkspaceError(f'Invalid {config.as_posix()}.') from None


def project_route(registry, issue):
    if not issue:
        return None
    return registry[2].get(tuple(issue.get(key) for key in ('connection', 'workspace_id', 'project_id')))


def matched_projects(registry, issue):
    """Return sorted, distinct rule matches, independently of routes and defaults."""
    if not issue:
        return ()
    project_id = issue.get('routing_project_id') or issue.get('project_id')
    identifier = issue.get('identifier')
    namespace = _ROUTING_IDENTIFIER.fullmatch(identifier) if isinstance(identifier, str) else None
    title = issue.get('routing_title')
    title = title.casefold() if isinstance(title, str) else ''
    labels = issue.get('routing_labels')
    labels = ({label.casefold() for label in labels if isinstance(label, str)}
              if isinstance(labels, (list, tuple)) else set())

    def matches(field, value):
        if field == 'multica_project_id':
            return project_id == value
        folded = value.casefold()
        if field == 'issue_prefix':
            return namespace is not None and namespace[1].casefold() == folded
        if field == 'title_prefix':
            return title.startswith(folded)
        return folded in labels

    return tuple(sorted(project for project, row in registry[1].items()
                        if any(matches(field, value) for field, values in row.get('match', {}).items()
                               for value in _rule_values(values))))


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


def global_resources(registry):
    defaults = registry[0]
    return {kind: defaults[kind] for kind in RESOURCE_KINDS if kind in defaults}


def freeze_project_context(registry, project, workflow_config, repository):
    """Return copied reference IDs, not provider settings or credential material."""
    _, projects, _ = registry
    row = projects[project]
    overrides = row.get('workflow_configs', {}).get(workflow_config, {})
    defaults = {**global_resources(registry), **row.get('defaults', {}), **overrides}
    # The authorized launch selection is the final authority for the repository.
    defaults['repositories'] = repository
    snapshot = {'project': project, 'workflow_config': workflow_config, 'resources': deepcopy(defaults)}
    if ref := row.get('repository_auth', {}).get(repository.casefold()):
        snapshot['github_token_ref'] = ref
    if host := row.get('hosts', {}).get(defaults.get('hosts')):
        # Keep the rule itself frozen; status is a live observation, not part of policy.
        snapshot['host_policy'] = deepcopy(host)
    return snapshot
