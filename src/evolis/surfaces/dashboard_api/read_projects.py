"""Read the selected Profile's project registry without resolving providers."""

from evolis.connectors.multica.multica_integration import MulticaReadFailure
from evolis.contracts.dashboard_projects import (
    ProjectEdit,
    ProjectEditor,
    ProjectEditReceipt,
    ProjectList,
    ProjectResourceRequest,
    ProjectResources,
)
from evolis.core.config.project_context import WorkspaceError, load_projects
from evolis.surfaces.dashboard.dashboard_projects import (
    load_project_editor,
    project_resources,
    project_workspace_routes,
    save_project_editor,
)

from .access import APIError

__all__ = ['edit_project', 'get_project_editor', 'list_projects', 'resolve_project_resources']


def resolve_project_resources(views, _dashboard, _params, body: ProjectResourceRequest) -> ProjectResources:
    if not views.integrations_enabled:
        raise APIError(403)
    try:
        result = project_resources(views.queries.root, body.project, body.revision, save=body.action == 'import')
    except KeyError as exc:
        raise APIError(404) from exc
    except MulticaReadFailure as exc:
        raise APIError(503) from exc
    except (ValueError, TypeError, RecursionError) as exc:
        raise APIError(400) from exc
    if result is None:
        raise APIError(409)
    return ProjectResources.model_validate(result)


def get_project_editor(views, _dashboard, params) -> ProjectEditor:
    if not views.integrations_enabled:
        raise APIError(403)
    try:
        revision, entry = load_project_editor(views.queries.root, params.get('project'))
    except KeyError as exc:
        raise APIError(404) from exc
    except (ValueError, TypeError, RecursionError) as exc:
        raise APIError(503) from exc
    return ProjectEditor(revision=revision, entry=entry)


def edit_project(views, _dashboard, _params, body: ProjectEdit) -> ProjectEditReceipt:
    if not views.integrations_enabled:
        raise APIError(403)
    if body.action == 'delete':
        if body.confirm != 'delete' or body.entry is not None:
            raise APIError(400)
    elif body.entry is None or body.confirm is not None:
        raise APIError(400)
    try:
        saved = save_project_editor(views.queries.root, body.action, body.project, body.revision, body.entry)
    except (ValueError, KeyError, TypeError, RecursionError) as exc:
        raise APIError(400) from exc
    if not saved:
        raise APIError(409)
    return ProjectEditReceipt(project=body.project, action=body.action)


def list_projects(views, _dashboard, _params) -> ProjectList:
    if not views.integrations_enabled:
        raise APIError(403)
    try:
        defaults, projects, _routes = load_projects(views.queries.root)
    except WorkspaceError as exc:
        raise APIError(503) from exc
    return ProjectList.model_validate(dict(default_project=defaults.get('default_project'), items=[
        dict(project_id=key, repositories=entry['repositories'],
             workflow_configs=sorted(entry.get('workflow_configs', {})), tracker_routes=len(entry.get('multica', [])),
             tracker_workspaces=len(project_workspace_routes(entry)))
        for key, entry in sorted(projects.items())
    ]))
