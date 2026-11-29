"""Profile-owned project routes and immutable, non-secret Run context."""
from copy import deepcopy
import json
from pathlib import Path
import re
from uuid import UUID

from .workspace import WorkspaceError, _unique_keys, github_repository

PROJECTS = Path('evolis/projects.json')
_KEY = re.compile(r'[a-z0-9][a-z0-9_-]{0,63}', re.ASCII)
_RESOURCES = ('repositories', 'collaboration', 'trackers', 'hosts')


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
        if not isinstance(row, dict) or row.keys() - {'repositories', 'defaults', 'multica', 'workflow_configs'}:
            raise ValueError('Invalid project entry.')
        repos = row.get('repositories')
        if not isinstance(repos, dict) or not repos:
            raise ValueError('A project needs at least one repository.')
        for alias, slug in repos.items():
            _key(alias)
            if not github_repository(slug):
                raise ValueError('Invalid registered repository slug.')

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
    if selection in repos:
        return repos[selection]
    for slug in repos.values():
        if slug.casefold() == selection.casefold():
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
    return {'project': project, 'workflow_config': workflow_config,
            'resources': deepcopy(defaults)}
