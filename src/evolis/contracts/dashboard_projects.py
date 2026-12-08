"""Profile project registry summaries and operator editor contract."""

from typing import Annotated, Literal

from pydantic import StringConstraints

from .dashboard_mutations import Count, NonEmpty, WireModel

__all__ = ['ProjectEditor', 'ProjectEdit', 'ProjectEditReceipt', 'ProjectList', 'ProjectResourceRequest',
           'ProjectResources', 'project_operations']


class ProjectSummary(WireModel):
    project_id: NonEmpty
    repositories: dict[str, str]
    workflow_configs: list[str]
    tracker_routes: Count
    tracker_workspaces: Count


class ProjectList(WireModel):
    default_project: str | None
    items: list[ProjectSummary]


RegistryRevision = Annotated[str, StringConstraints(pattern=r'^[a-f0-9]{64}$')]
ProjectID = Annotated[str, StringConstraints(pattern=r'^[a-z0-9][a-z0-9_-]{0,63}$')]


class ProjectEditor(WireModel):
    revision: RegistryRevision
    entry: str | None


class ProjectEdit(WireModel):
    action: Literal['create', 'update', 'delete']
    project: ProjectID
    revision: RegistryRevision
    entry: Annotated[str, StringConstraints(min_length=1, max_length=32768)] | None = None
    confirm: Literal['delete'] | None = None


class ProjectEditReceipt(WireModel):
    project: ProjectID
    action: Literal['create', 'update', 'delete']


class ProjectResourceRequest(WireModel):
    project: ProjectID
    revision: RegistryRevision
    action: Literal['discover', 'import']


class ProjectResources(WireModel):
    workspace_id: NonEmpty
    agent_ids: list[NonEmpty]
    runtime_ids: list[NonEmpty]
    imported: bool


def project_operations(operation, parameter):
    operation('/projects', 'listProjects', 'List the selected Profile project registry summaries.', ProjectList)
    path = '/projects/editor'
    operation(path, 'getProjectEditor', 'Read one JSON project entry and registry revision. Operator proxy required.',
              ProjectEditor, [parameter('project', ProjectID, description='Omit to prepare creation.')])
    operation(path, 'editProject', 'Save against the exact registry revision. Operator proxy and CSRF required.',
              ProjectEditReceipt, body=ProjectEdit)
    operation('/projects/resources', 'projectResources', 'Discover or import resource IDs from the saved workspace.',
              ProjectResources, body=ProjectResourceRequest)
