"""Workspace-scoped Train discovery. Only display fields leave the connector."""

import re
from pathlib import Path

from evolis.contracts.train_picker import Page, Pick, Project, Query, Workspace
from evolis.gateway.train_picker import identity, offset, page

from .multica_integration import is_uuid, read_json, response_rows, workspace_reader
from .multica_tracker import ISSUE_IDENTIFIER, read_issue_row

__all__ = ['issues', 'projects', 'verify_issue']


def _reader(root: Path, scope: Workspace):
    return workspace_reader(root, scope.connection, scope.workspace_id)


def projects(root: Path, scope: Workspace) -> list[Project]:
    cmd, env, _ = _reader(root, scope)
    raw = read_json([*cmd, '--workspace-id', scope.workspace_id, 'project', 'list', '--output', 'json'], env)
    result = []
    seen = set()
    for row in response_rows(raw, 'projects'):
        if row.get('workspace_id') != scope.workspace_id or row['id'] in seen:
            raise ValueError('invalid_project_scope')
        seen.add(row['id'])
        number = row.get('identifier') or row.get('number') or row.get('project_number')
        result.append(Project(project_id=row['id'], number=str(number) if number is not None else None,
                              name=row.get('name') or row['title']))
    return result


def _item(row: dict, scope: Workspace, generation: str) -> Pick:
    if (row.get('workspace_id') != scope.workspace_id or not is_uuid(row.get('id'))
            or not ISSUE_IDENTIFIER.fullmatch(row.get('identifier', ''))):
        raise ValueError('invalid_issue_scope')
    key = identity('multica_issue', scope.connection, generation, scope.workspace_id, row['id'])
    project = row.get('project_id')
    version = identity(key, row['identifier'], row['title'], project)
    url = row.get('web_url') or row.get('url')
    if not isinstance(url, str) or not re.fullmatch(r'https://[a-zA-Z0-9.-]+(?::[0-9]+)?/[a-zA-Z0-9_./%~-]+', url):
        url = None
    return Pick(source_url=url, kind='multica_issue', scope=scope.workspace_id, native_id=row['id'], key=key,
                title=row['title'],
                project_id=project, number=row['identifier'], version=version, can_declare=bool(project))


def issues(root: Path, query: Query) -> Page:
    scope = query.workspace
    if not scope:
        raise ValueError('workspace_required')
    cmd, env, generation = _reader(root, scope)
    fence = identity(str(root.resolve()), generation)
    start = offset(query, fence)
    args = ['--limit', str(query.limit), '--offset', str(start)]
    if query.project_id:
        args.extend(['--project', query.project_id])
    raw = read_json([*cmd, '--workspace-id', scope.workspace_id, 'issue', 'list', *args, '--output', 'json'], env)
    rows = response_rows(raw, 'issues')
    if not isinstance(raw, dict) or type(raw.get('has_more')) is not bool or (not rows and raw['has_more']):
        raise ValueError('invalid_issue_pagination')
    items = [_item(row, scope, generation) for row in rows]
    if query.project_id and any(item.project_id != query.project_id for item in items):
        raise ValueError('invalid_project_scope')
    return page(query, fence, items, start + len(rows) if raw['has_more'] else None)


def verify_issue(root: Path, scope: Workspace, issue_id: str, fingerprint: str) -> Pick:
    cmd, env, generation = _reader(root, scope)
    if fingerprint != generation or not is_uuid(issue_id):
        raise ValueError('train_source_changed')
    row = read_issue_row(cmd, env, scope.workspace_id, issue_id)
    if not row:
        raise ValueError('train_source_changed')
    return _item(row, scope, generation)
