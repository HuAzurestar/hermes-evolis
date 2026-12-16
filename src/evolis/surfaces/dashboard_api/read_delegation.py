"""Read the exact committed Q reservation without exposing its payload."""
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit

from evolis.connectors.git.workspace import WorkspaceError
from evolis.connectors.multica.multica_intake import binding as multica_binding
from evolis.connectors.multica.multica_integration import load_config
from evolis.contracts.dashboard import QueuedDelegation
from evolis.core.config.workflow_config import load_effective
from evolis.core.trajectory.index_activity import business_observed_at
from evolis.core.trajectory.trajectory import TrajectoryStore

from .read_common import aware_time

__all__ = ['queued_delegation']

_MAX_EPOCH = 253402300800
_UUID = re.compile(r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}')
_SLUG = r'[a-z0-9][a-z0-9-]{0,79}'
_ISSUE_KEY = r'[A-Z0-9]{1,64}-[0-9]{1,20}'
_MATH_LABELS = {'lean': 'Lean', 'writer': 'Writer', 'pdf-builder': 'PDF builder'}
_PROVIDER_LABELS = {
    'development-ready-ci': 'Development Ready CI',
    'multica-review': 'Multica review',
    'math-role': 'Multica role',
    'multica-role': 'Multica role',
}
_WAIT_STARTS = {('await_operation', 'launching'), ('external_operation_started', 'waiting')}


def _reservation(snapshot, task):
    control = snapshot.get('control') or {}
    operation_id = (control.get('await') or {}).get('operation_id')
    owner = (control.get('binding') or {}).get('binding_id')
    claim = (control.get('claims') or {}).get(task) or {}
    if not (operation_id and owner and claim.get('claim_id')) or claim.get('binding_id') != owner:
        return None
    rows = snapshot['decisions']
    for revision in range(len(rows), 0, -1):
        row = rows[revision - 1]
        if (row.get('task_name'), row.get('operation_id'), row.get('binding_id'), row.get('claim_id')) != (
                task, operation_id, owner, claim['claim_id']):
            continue
        if row['kind'] in ('external_operation_finished', 'run_abort_wait') or (
                row['kind'] == 'await_operation' and row.get('status') == 'finished'):
            break
        if (row['kind'], row.get('status')) in _WAIT_STARTS:
            return revision, row
    return None


def _started(views, run_id, revision, start):
    value = start.get('started_at')
    if type(value) in (int, float) and 0 <= value < _MAX_EPOCH:
        return datetime.fromtimestamp(value, timezone.utc)
    for key in ('started_at', 'observed_at', 'created_at'):
        if at := aware_time(start.get(key)):
            return at
    store = TrajectoryStore(views.queries.root)
    return aware_time(business_observed_at(store, run_id, f"run.{start['kind']}", revision))


def _label(start, target):
    if start['kind'] == 'await_operation':
        return 'Hermes subagent'
    provider = start.get('provider')
    if provider == 'promotion-release':
        return {'release_ready_ci': 'Release CI (Ready)', 'release_fixed_cd': 'Release CD (fixed tag)'}.get(
            str(target.get('kind')), 'Release CI/CD')
    if provider == 'math-role' and target.get('role') == start['task_name'] and (
            label := _MATH_LABELS.get(start['task_name'])):
        return f'Multica role: {label}'
    return _PROVIDER_LABELS.get(provider, 'Delegated task') if isinstance(provider, str) else 'Delegated task'


def _review_backup(rows, start, target):
    if not (call := target.get('request_call_id')):
        return False
    owner = tuple(start.get(key) for key in ('task_name', 'claim_id', 'binding_id'))
    for row in reversed(rows):
        if (row['kind'] == 'task_tool_finished' and row.get('call_id') == call and row.get('status') == 'ok'
                and tuple(row.get(key) for key in ('task_name', 'claim_id', 'binding_id')) == owner
                and not (row.get('late_after_stop') or row.get('late_after_takeover'))):
            result = row.get('result')
            return (isinstance(result, dict) and result.get('backup') is True
                    and result.get('trigger_comment_id') == target.get('trigger_comment_id')
                    and bool(target.get('trigger_comment_id')))
    return False


def _retries(rows, start, target):
    count = start.get('retry_count')
    if type(count) is int and count >= 0:
        return count
    if start.get('provider') == 'math-role':
        attempt = target.get('attempt_number')
        if type(attempt) is int and attempt > 0:
            return attempt - 1
    if start.get('provider') == 'multica-review':
        return int(_review_backup(rows, start, target))
    return 0


def _card(snapshot, start, target):
    scope = snapshot.get('execution_scope') or {}
    issue = multica_binding(snapshot) or scope.get('issue') or {}
    workspace = issue.get('workspace_id')
    if (scope.get('tracker') == 'none' or not issue.get('connection') or not issue.get('connection_fingerprint')
            or not isinstance(workspace, str) or not _UUID.fullmatch(workspace)
            or target.get('workspace_id') != workspace):
        return None
    if start.get('provider') == 'multica-review' and target.get('issue_id') == issue.get('issue_id'):
        return issue, target.get('issue_id')
    child = target.get('child_issue_id')
    if (start.get('provider') == 'math-role' and target.get('parent_issue_id') == issue.get('issue_id')
            and child and child != issue.get('issue_id')):
        return issue, child
    return None


def _math_card(root, snapshot, issue, target, issue_id):
    # Dispatch readback verified this workspace/child but retained only a path.
    # Revalidate its original named connection before resolving that path.
    route = load_effective(root, snapshot['definition']['id'], issue.get('repository'), issue=issue)
    base = route.get('multica_server_url')
    path, identifier = target.get('child_issue_path'), target.get('child_identifier')
    if not (base and isinstance(path, str) and isinstance(identifier, str) and re.fullmatch(_ISSUE_KEY, identifier)):
        return None
    prefix = re.escape(urlsplit(base).path)
    match = re.fullmatch(rf'{prefix}/({_SLUG})/issues/{identifier}', path)
    return f'{base}/{match[1]}/issues/{issue_id}' if match else None


def _review_card(root, issue, url, issue_id):
    # Require a canonical URL recorded by the verified provider, not an input
    # URL or a link from a log. Keep unrelated workflow config out of this read.
    if not isinstance(url, str):
        return None
    config = load_config(root)
    connection = config['connections'].get(issue['connection']) if config['enabled'] else None
    if not connection or (connection['workspace_policy'] == 'allowlist'
                          and issue['workspace_id'] not in connection['allowed_workspace_ids']):
        return None
    base = re.escape(connection['server_url'])
    return url if re.fullmatch(rf'{base}/{_SLUG}/issues/{issue_id}', url) else None


def _issue_url(views, snapshot, start, target):
    if not (card := _card(snapshot, start, target)):
        return None
    issue, issue_id = card
    if not isinstance(issue_id, str) or not _UUID.fullmatch(issue_id):
        return None
    root = views.queries.root
    try:
        if start.get('provider') == 'math-role':
            return _math_card(root, snapshot, issue, target, issue_id)
        return _review_card(root, issue, start.get('issue_url'), issue_id)
    except WorkspaceError:
        return None


def queued_delegation(views, snapshot, run):
    if run.state != 'Q' or not (reservation := _reservation(snapshot, run.current_task)):
        return None
    revision, start = reservation
    if (at := _started(views, run.run_id, revision, start)) is None:
        return None  # Do not use Run age or the timestamp of a later poll.
    target = start.get('target')
    target = target if isinstance(target, dict) else {}
    elapsed = max(0, int((datetime.now(timezone.utc) - at).total_seconds() * 1000))
    retries = _retries(snapshot['decisions'][:revision - 1], start, target)
    return QueuedDelegation(target=_label(start, target), issue_url=_issue_url(views, snapshot, start, target),
                            wait_duration_ms=elapsed, retry_count=retries)
