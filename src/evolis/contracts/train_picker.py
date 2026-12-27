"""Operator catalog, source picker and revisioned train draft contracts."""

from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from .dashboard_mutations import RunId, WireModel
from .train_board import Digest, Identifier, Workflow
from .train_fleet import Change, FleetEvent, FleetReceipt, Profile, Target, Text, TrainId

__all__ = [
    'Associate', 'BindDraft', 'Catalog', 'DraftChange', 'DraftIssue', 'Page', 'Pick', 'Project', 'Query', 'SetPacking',
    'Workspace',
    'Overview', 'picker_operations',
]

Kind = Literal['multica_issue', 'github_issue', 'github_pr', 'git_tag', 'run']
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


class Workspace(WireModel):
    connection: Text
    workspace_id: Identifier


class Project(WireModel):
    project_id: Identifier
    number: Text | None
    name: Text


class Catalog(WireModel):
    profiles: list[Profile]
    repositories: dict[str, list[Target]]
    workspace: Workspace | None
    projects: list[Project]


SearchText = Annotated[str, StringConstraints(max_length=160)]
PageSize = Annotated[int, Field(ge=1, le=100)]


class Query(WireModel):
    kind: Kind
    workspace: Workspace | None = None
    project_id: Identifier | None = None
    repository: Text | None = None
    keyword: SearchText = ''
    limit: PageSize = 25
    cursor: SearchText = ''
    hot_only: bool = False


class Pick(WireModel):
    kind: Kind
    scope: Text
    native_id: Label
    key: Digest
    number: Label
    title: Label
    version: Digest
    project_id: Identifier | None = None
    source_url: str | None = None
    can_bind: bool = False
    can_declare: bool = False


class Page(WireModel):
    items: Annotated[list[Pick], Field(max_length=100)]
    next_cursor: str | None
    search_scope: Literal['profile', 'current_page', 'repository']
    association_only: bool
    revalidate: bool = True


class Associate(Change):
    action: Literal['associate']
    query: Query
    key: Digest
    version: Digest


class DraftIssue(Change):
    action: Literal['declare']
    node_id: RunId
    workflow: Workflow
    query: Query
    key: Digest
    version: Digest
    after: Annotated[list[RunId], Field(max_length=500)] = Field(default_factory=list)
    no_pack: bool = False


class BindDraft(Change):
    action: Literal['bind']
    node_id: RunId
    run_id: RunId
    version: Digest


class SetPacking(Change):
    action: Literal['packing']
    node_id: RunId | None = None
    no_pack: bool


DraftChange = Annotated[Associate | DraftIssue | BindDraft | SetPacking, Field(discriminator='action')]


class OverviewNode(WireModel):
    node_id: str
    run_id: str | None
    status: str
    title: str | None
    number: str | None
    source: Pick | None
    placeholder: bool
    effective_no_pack: bool
    blocked_reason: str | None
    workflow: str
    after_node_ids: list[str]
    group: str


class OverviewEntry(WireModel):
    train_id: TrainId
    revision: int
    target: Target | None
    no_pack: bool
    blockers: dict[str, int]
    nodes: list[OverviewNode]
    associations: list[Pick]
    recent: list[FleetEvent]


class Overview(WireModel):
    repository: str
    trains: list[OverviewEntry]


def picker_operations(operation, parameter):
    operation('/train/overview', 'getTrainOverview', 'Read scheduling history and source metadata.', Overview, [
        parameter('train_id', TrainId, description='Stable train ID.'),
        parameter('group', Literal['active', 'history', 'all'], default='active', description='Node visibility.'),
        parameter('limit', PageSize, default=10, description='History limit.')])
    workspace = [
        parameter('connection', Text, description='Multica connection. Supply together with workspace_id.'),
        parameter('workspace_id', Identifier, description='Multica workspace UUID. Supply together with connection.'),
    ]
    operation('/train/catalog', 'getTrainCatalog',
              'Operator: list profiles, repositories, eligible targets and workspace projects.', Catalog, workspace)
    operation('/train/pick', 'pickTrainSources', 'Operator: browse one page of sources for a train draft.', Page, [
        {**parameter('kind', Kind, description='Source type.'), 'required': True},
        *workspace,
        parameter('project_id', Identifier, description='Project UUID.'),
        parameter('repository', Text, description='Registered repository for GitHub issues, PRs or Git tags.'),
        parameter('keyword', SearchText, description='Search text. Check search_scope for page-only filtering.'),
        parameter('limit', PageSize, default=25, description='Maximum number of candidates.'),
        parameter('cursor', SearchText, description='Continuation returned by the previous page.'),
        parameter('hot_only', bool, default=False, description='Restrict Run results to hot-test candidates.'),
    ])
    operation('/train/draft', 'editTrainDraft',
              'Operator: declare an issue, bind a Run or change packing on a paused train. Origin and CSRF required.',
              FleetReceipt, body=DraftChange)
