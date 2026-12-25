"""Internal operator services. Not part of the Dashboard v1 wire schema."""

from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from .dashboard_mutations import RunId, WireModel
from .train_board import Digest, Identifier, Workflow
from .train_fleet import Change, Profile, Target, Text

__all__ = [
    'BindDraft', 'Catalog', 'DraftChange', 'DraftIssue', 'Page', 'Pick', 'Project', 'Query', 'SetPacking', 'Workspace',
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


class Query(WireModel):
    kind: Kind
    workspace: Workspace | None = None
    project_id: Identifier | None = None
    repository: Text | None = None
    keyword: Annotated[str, StringConstraints(max_length=160)] = ''
    limit: Annotated[int, Field(ge=1, le=100)] = 25
    cursor: Annotated[str, StringConstraints(max_length=160)] = ''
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
    can_bind: bool = False
    can_declare: bool = False


class Page(WireModel):
    items: Annotated[list[Pick], Field(max_length=100)]
    next_cursor: str | None
    search_scope: Literal['profile', 'current_page']
    association_only: bool
    revalidate: bool = True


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


DraftChange = Annotated[DraftIssue | BindDraft | SetPacking, Field(discriminator='action')]
