"""Read-only Train source discovery. Preview pins convey no admission authority."""

from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from .dashboard_mutations import Count, RunId, WireModel

__all__ = ['HostObservation', 'SourceCapabilities', 'SourceItem', 'SourcePage']

_Digest = Annotated[str, StringConstraints(pattern=r'^[a-f0-9]{64}$')]
_Identity = Annotated[str, StringConstraints(pattern=r'^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$')]


class HostObservation(WireModel):
    """Committed observations, never a liveness probe or permission to resume."""

    binding: Literal['unbound', 'bound', 'ended']
    delivery: Literal['unknown', 'accepted', 'consumed', 'rejected']


class SourceCapabilities(WireModel):
    search_scope: Literal['profile']
    sort: Literal['run_id']
    observe: bool
    wake: bool
    resume: bool
    revalidate: bool


class SourceItem(WireModel):
    kind: Literal['run']
    run_id: RunId
    revision: Count
    workflow_id: Literal['evolis-development']
    workspace_id: _Identity
    project_id: _Identity
    issue_id: _Identity
    identifier: Annotated[str, StringConstraints(pattern=r'^([A-Z0-9]{1,64}-[0-9]{1,20})?$')]
    title: Annotated[str, StringConstraints(max_length=160)]
    repository: Literal['HuAzurestar/hermes-evolis']
    branch: Annotated[str, StringConstraints(pattern=r'^release-[0-9]{14}-[0-9a-f]{3}$')]
    fixed_tag: Annotated[str, StringConstraints(pattern=r'^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]{14}\.[0-9a-f]{3}$')]
    head: Annotated[str, StringConstraints(pattern=r'^[a-f0-9]{40}$')]
    version: _Digest
    host: HostObservation


class SourcePage(WireModel):
    items: Annotated[list[SourceItem], Field(max_length=100)]
    next_cursor: _Digest | None
    capabilities: SourceCapabilities
    source_version: _Digest
