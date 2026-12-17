"""Repository-scoped VCS operations and the v0.4 execution scope policy."""

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

__all__ = ['PRIMARY_REPO_KEY', 'PullRequest', 'VcsPort', 'Worktree', 'validate_repo_key']

PRIMARY_REPO_KEY = 'primary'


def validate_repo_key(repo_key: object = PRIMARY_REPO_KEY) -> str:
    """Apply the v0.4 single-repo policy at execution entry, not in the port."""
    if not isinstance(repo_key, str) or repo_key != PRIMARY_REPO_KEY:
        raise ValueError('v0.4 execution requires repo_key="primary"')
    return PRIMARY_REPO_KEY


@dataclass(frozen=True)
class Worktree:
    path: Path
    base_sha: str


@dataclass(frozen=True)
class PullRequest:
    id: str
    url: str
    head_sha: str
    base_branch: str
    state: str


class VcsPort(Protocol):
    """All calls carry an explicit, already selected repository key.

    The interface does not restrict keys to 'primary'; that is caller policy
    in v0.4. The key scopes identifiers and is not an authorization grant.
    """

    def resolve_ref(self, ref: str, *, repo_key: str) -> str: ...

    def create_worktree(self, run_id: str, base_sha: str, *, repo_key: str) -> Worktree: ...

    def remove_worktree(self, worktree: Worktree, *, repo_key: str) -> None: ...

    def push_branch(self, branch: str, head_sha: str, *, repo_key: str) -> None: ...

    def open_pull_request(
        self, head_branch: str, base_branch: str, title: str, body: str, *, repo_key: str,
    ) -> PullRequest: ...

    def get_pull_request(self, pull_request_id: str, *, repo_key: str) -> PullRequest | None: ...

    def merge_pull_request(
        self, pull_request_id: str, expected_head_sha: str, *, repo_key: str,
    ) -> str:
        """Return the merge commit SHA; refuse a changed head."""
        ...
