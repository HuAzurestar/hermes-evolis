"""Operator-only Python API. The caller supplies the trusted Profile root, never a request path."""

from pathlib import Path

from evolis.connectors.git.workspace import EVOLIS_REPO, WorkspaceError, repository_registry, select_repository
from evolis.connectors.multica.train_catalog import issues, projects
from evolis.contracts.train_picker import Catalog, Page, Project, Query, Workspace
from evolis.core.config.profile import dashboard_profiles
from evolis.core.config.project_context import load_projects
from evolis.gateway.train_picker import github_page, run_page

__all__ = ['catalog', 'pick']


def _repositories(root: Path) -> list[str]:
    registry = repository_registry(root)
    if registry is not None:
        return sorted(row[0] for row in registry.values())
    try:
        slug, _, _ = select_repository(root, None, None)
    except WorkspaceError:
        return []
    return [slug]


def catalog(root: Path, *, workspace: Workspace | None = None) -> Catalog:
    root = root.resolve()
    data = root.parent.parent if root.parent.name == 'profiles' else root
    names = dashboard_profiles(data)
    if root not in names.values():
        raise ValueError('unknown_profile')
    # Other registered repositories are browsable, not executable train targets.
    routes = load_projects(root)[2]
    local = {key: Project(project_id=key, number=None, name=name)
             for (connection, wid, key), name in routes.items()
             if not workspace or (connection, wid) == (workspace.connection, workspace.workspace_id)}
    if workspace:
        local.update((project.project_id, project) for project in projects(root, workspace))
    return Catalog(profiles=sorted(names), workspace=workspace, projects=list(local.values()),
                   repositories={slug: ['develop', 'main'] if slug.casefold() == EVOLIS_REPO.casefold() else []
                                 for slug in _repositories(root)})


def pick(root: Path, query: Query, *, fresh: bool = False) -> Page:
    if query.kind == 'run':
        if query.workspace:
            raise ValueError('invalid_run_scope')
        return run_page(root, query)
    if query.hot_only:
        raise ValueError('invalid_hot_filter')
    if query.kind == 'multica_issue':
        if query.repository:
            raise ValueError('invalid_issue_scope')
        return issues(root, query)
    if query.workspace or query.project_id or query.repository not in _repositories(root):
        raise ValueError('invalid_repository_scope')
    return github_page(root, query, fresh=fresh)
