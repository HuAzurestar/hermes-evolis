"""Read-only normalized tracker items and project repository resources."""

from dataclasses import dataclass
from typing import Protocol

__all__ = ['BranchRef', 'ProjectRepository', 'PullRequestRef', 'TrackerPort', 'WorkItem']


@dataclass(frozen=True)
class ProjectRepository:
    repository: str
    url: str | None = None


@dataclass(frozen=True)
class BranchRef:
    repository: str
    name: str


@dataclass(frozen=True)
class PullRequestRef:
    repository: str
    id: str
    url: str | None = None


@dataclass(frozen=True)
class WorkItem:
    """Tracker facts, not authority to route an execution or choose a checkout.

    IDs are opaque within the configured tracker route. Repository identities
    are tracker resource references, not trusted execution repo keys.
    """

    id: str
    title: str
    status: str
    labels: tuple[str, ...] = ()
    project_id: str | None = None
    project_repos: tuple[ProjectRepository, ...] = ()
    branches: tuple[BranchRef, ...] = ()
    prs: tuple[PullRequestRef, ...] = ()
    parent: str | None = None
    depends_on: tuple[str, ...] = ()


class TrackerPort(Protocol):
    def get_work_item(self, item_id: str) -> WorkItem | None:
        """Read an item; an adapter may resolve project membership via its parent."""
        ...

    def list_project_repositories(self, project_id: str) -> tuple[ProjectRepository, ...]:
        """Read linked project repository resources without routing execution."""
        ...
