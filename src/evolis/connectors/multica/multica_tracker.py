"""Read-only TrackerPort adapter for an already authorized Multica workspace."""

import re
from collections.abc import Mapping, Sequence
from typing import Any

from ...ports import tracker  # noqa: TID252 - relocatable Hermes payload
from .multica_integration import (
    MulticaReadFailure,
    WorkspaceError,
    github_repository,
    is_uuid,
    read_json,
    response_rows,
    valid_label,
)

__all__ = ['ISSUE_IDENTIFIER', 'MulticaTracker', 'read_issue_row']

ISSUE_IDENTIFIER = re.compile(r'[A-Z0-9]{1,64}-[0-9]{1,20}')
_MAX_PARENTS = 16
_NOT_FOUND = {'kind': 'cli_exit', 'exit_code': 4}
_GITHUB_PREFIX = 'https://github.com/'


def read_issue_row(command: Sequence[str], env: Mapping[str, str] | None, workspace_id: str,
                   issue_ref: str, *, search: bool = False) -> dict[str, Any] | None:
    """Return the exact issue in this workspace; only exit 4 denotes absence."""
    try:
        row = read_json([*command, '--workspace-id', workspace_id, 'issue', 'get', issue_ref, '--output', 'json'], env)
    except MulticaReadFailure as exc:
        if search and exc.facts == _NOT_FOUND:
            return None
        raise
    if isinstance(row, dict) and 'issue' in row:
        row = row['issue']
    if (not isinstance(row, dict) or not is_uuid(row.get('id'))
            or row.get('workspace_id') != workspace_id or 'project_id' not in row
            or (row['project_id'] is not None and not is_uuid(row['project_id']))
            or not all(isinstance(row.get(k), str) and row[k].strip() for k in ('identifier', 'status'))
            or row['id' if is_uuid(issue_ref) else 'identifier'] != issue_ref):
        raise WorkspaceError('Multica did not return the requested issue identity and status.')
    return row


def _labels(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    names = (entry.get('name') if isinstance(entry, dict) else entry for entry in value)
    return tuple(dict.fromkeys(name for name in names if isinstance(name, str) and valid_label(name)))


def _dependencies(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    ids = (entry.get('id') for entry in value if isinstance(entry, dict))
    return tuple(dict.fromkeys(item_id for item_id in ids if isinstance(item_id, str) and is_uuid(item_id)))


def _repository(row: dict[str, Any]) -> tracker.ProjectRepository | None:
    if row.get('resource_type') != 'github_repo':
        return None
    ref = row.get('resource_ref')
    url = ref.get('url') if isinstance(ref, dict) else None
    # Resource URLs are never fetched. Ignore non-repository URL forms.
    if isinstance(url, str) and url.startswith(_GITHUB_PREFIX):
        slug = url.removeprefix(_GITHUB_PREFIX).removesuffix('.git')
        if github_repository(slug):
            return tracker.ProjectRepository(repository=slug, url=url)
    return None


class MulticaTracker(tracker.TrackerPort):
    """Project facts for one CLI route, without authorizing execution repositories."""

    def __init__(self, command: Sequence[str], env: Mapping[str, str] | None, workspace_id: str):
        if not is_uuid(workspace_id):
            raise WorkspaceError('Expected a Multica workspace UUID.')
        self._command = tuple(command)
        self._env = env
        self._workspace_id = workspace_id

    def get_work_item(self, item_id: str) -> tracker.WorkItem | None:
        if not isinstance(item_id, str) or not (is_uuid(item_id) or ISSUE_IDENTIFIER.fullmatch(item_id)):
            raise WorkspaceError('Expected a Multica issue UUID or identifier.')
        row = self._issue(item_id)
        return self.project_verified_issue(row) if row is not None else None

    def list_project_repositories(self, project_id: str) -> tuple[tracker.ProjectRepository, ...]:
        if not is_uuid(project_id):
            raise WorkspaceError('Expected a Multica project UUID.')
        data = read_json([*self._command, '--workspace-id', self._workspace_id, 'project', 'resource',
                          'list', project_id, '--output', 'json'], self._env)
        repos = {}
        for row in response_rows(data, 'resources'):
            if (row.get('workspace_id'), row.get('project_id')) != (self._workspace_id, project_id):
                raise MulticaReadFailure('invalid_response')
            if (repo := _repository(row)) is not None:
                repos.setdefault(repo.repository.casefold(), repo)
        return tuple(repos.values())

    def project_verified_issue(
        self, row: dict[str, Any], *, include_project_resources: bool = True,
    ) -> tracker.WorkItem:
        """Reuse intake's verified child row rather than reading its alias a second time."""
        if row['workspace_id'] != self._workspace_id:
            raise MulticaReadFailure('invalid_response')
        project_id = self._effective_project(row)
        title, parent = row.get('title'), row.get('parent_issue_id')
        return tracker.WorkItem(
            id=row['id'], title=title if isinstance(title, str) else '', status=row['status'],
            project_id=project_id,
            project_repos=(self.list_project_repositories(project_id)
                           if project_id is not None and include_project_resources else ()),
            parent=parent if is_uuid(parent) else None,
            labels=_labels(row.get('labels')), depends_on=_dependencies(row.get('blocked_by')),
        )

    def _issue(self, item_id: str) -> dict[str, Any] | None:
        return read_issue_row(self._command, self._env, self._workspace_id, item_id, search=True)

    def _effective_project(self, row: dict[str, Any]) -> str | None:
        visited = {row['id']}
        while row['project_id'] is None:
            parent = row.get('parent_issue_id')
            if parent is None:
                return None
            if not is_uuid(parent) or parent in visited or len(visited) > _MAX_PARENTS:
                raise MulticaReadFailure('invalid_response')
            visited.add(parent)
            parent_row = self._issue(parent)
            if parent_row is None:
                return None
            row = parent_row
        return row['project_id']
