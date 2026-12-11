"""Safe Run labels and links from committed intake and delivery receipts."""

import re

from evolis.connectors.git.workspace import WorkspaceError
from evolis.connectors.multica.multica_intake import binding
from evolis.connectors.multica.multica_integration import load_config
from evolis.contracts.dashboard import RunIssue
from evolis.core.trajectory.trajectory import redact

from .read_common import safe_identifier

__all__ = ['run_identity']

_REPOSITORY = r'[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}'
_ISSUE_KEY = r'[A-Z0-9]{1,64}-[0-9]{1,20}'
_ISSUE_ID = r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}'
_SERVER = r'https://[A-Za-z0-9.-]+(?::[0-9]+)?(?:/[A-Za-z0-9_.-]+)*'
_PR_TOOLS = frozenset(('evolis_development_collaborate', 'evolis_development_review', 'evolis_development_publish',
                       'evolis_development_update_pr', 'evolis_github_draft', 'evolis_review_promote'))


def _issue_link(root, issue):
    url, name, issue_id = (issue.get(key) for key in ('issue_url', 'connection', 'issue_id'))
    if not (isinstance(url, str) and isinstance(name, str) and isinstance(issue_id, str)
            and re.fullmatch(_ISSUE_ID, issue_id)):
        return None
    try:
        config = load_config(root)
    except (WorkspaceError, OSError, ValueError):
        return None  # A moved or unavailable connection does not make the Run unavailable.
    connection = config['connections'].get(name) if config['enabled'] else None
    if not connection or (connection['workspace_policy'] == 'allowlist'
                          and issue.get('workspace_id') not in connection['allowed_workspace_ids']):
        return None
    server = connection['server_url']
    expected = re.escape(server) + r'/[a-z0-9][a-z0-9-]{0,79}/issues/' + issue_id
    return url if re.fullmatch(_SERVER, server) and re.fullmatch(expected, url) else None


def _pull_request(snapshot, repository):
    if not repository:
        return {}
    for row in reversed(snapshot['decisions']):
        if (row.get('kind') != 'task_tool_finished' or row.get('status') != 'ok'
                or row.get('tool_name') not in _PR_TOOLS
                or row.get('late_after_stop') or row.get('late_after_takeover')):
            continue
        record = row.get('result')
        if not isinstance(record, dict):
            continue
        number = record.get('pr_number')
        url = f'https://github.com/{repository}/pull/{number}'
        if type(number) is int and number > 0 and record.get('pr_url') == url:
            return {'pr_number': number, 'pr_url': url}
    return {}


def _summary(value):
    if not isinstance(value, str) or not value or not value.isprintable() or redact(value) != value:
        return None
    return value[:300].strip() or None


def run_identity(root, snapshot):
    scope = snapshot.get('execution_scope') or {}
    frozen = scope.get('issue') or (snapshot.get('control') or {}).get('development_issue') or {}
    issue = binding(snapshot) or frozen
    repository = safe_identifier(scope.get('repository') or issue.get('repository')
                                 or (scope.get('workflow_config') or {}).get('repository'), pattern=_REPOSITORY)
    identifier = safe_identifier(issue.get('identifier'), pattern=_ISSUE_KEY)
    run_issue = None
    if identifier:
        route = issue if 'issue_url' in issue or issue.get('issue_id') != frozen.get('issue_id') else frozen
        run_issue = RunIssue(identifier=identifier, url=_issue_link(root, route))
    project = safe_identifier(issue.get('project_id'), pattern=_ISSUE_ID)
    project_label = safe_identifier((scope.get('project_context') or {}).get('project'))
    return dict(summary=_summary(snapshot.get('summary')), repository=repository, issue=run_issue, project_id=project,
                project_label=project_label,
                **_pull_request(snapshot, repository))
