"""Read and match Release CI receipts without performing any provider writes."""

from urllib.parse import urlencode

from ...connectors.git.workspace import WorkspaceError  # noqa: TID252 - relocatable Hermes payload

__all__ = ['ReleaseCINotTriggered', 'ReleaseCINotPassing', 'read_release_ci', 'require_passing_release_ci']


class ReleaseCINotPassing(WorkspaceError):
    """Observed Release CI does not satisfy the exact-candidate gate."""

    kind = 'release_ci_not_passing'


class ReleaseCINotTriggered(ReleaseCINotPassing):
    """A successful exact-head provider query returned no workflow runs."""

    kind = 'ci_not_triggered'


def _confirmed_empty(payload, rows):
    count = payload.get('total_count', 0)
    return not rows and type(count) is int and count == 0


def read_release_ci(read, facts, *, verify_unlinked=None, require_triggered=False, ready=None):
    policy, number = facts['policy'], facts['pr_number']
    repo, head, base = policy['repository'], facts['head_sha'], facts['base_sha']
    query = urlencode({'event': 'pull_request', 'head_sha': head, 'per_page': 100 if ready else 50})
    payload = read(f'repos/{repo}/actions/workflows/release-ci.yml/runs?{query}')
    if not isinstance(payload, dict) or not isinstance(rows := payload.get('workflow_runs'), list):
        raise WorkspaceError('GitHub did not return the Release CI Runs.')
    if ready:
        if payload.get('total_count') != len(rows):
            raise WorkspaceError('Incomplete Ready CI history; cannot verify the selected attempt.')
        return ready(rows) or {}
    if require_triggered and _confirmed_empty(payload, rows):
        raise ReleaseCINotTriggered('Release CI did not start for this candidate. Inspect its GitHub workflow '
                                    'and trigger configuration, then recheck CI. No write was attempted.')
    candidates = sorted((run for run in rows if isinstance(run, dict)
                         and type(run.get('id')) is int and run['id'] > 0
                         and run.get('event') == 'pull_request' and run.get('head_sha') == head),
                        key=lambda run: run['id'], reverse=True)
    for run in candidates:
        if any(pr.get('number') == number
                and pr.get('head', {}).get('sha') == head
                and pr.get('base', {}).get('sha') == base
                and pr.get('base', {}).get('ref') == policy['base_branch']
                for pr in run.get('pull_requests', [])):
            return run
    if verify_unlinked is not None:
        for run in candidates:
            if (run.get('pull_requests') == [] and run.get('status') == 'completed'
                    and run.get('conclusion') == 'success' and verify_unlinked(run)):
                return run
    return {}


def require_passing_release_ci(run):
    if run.get('status') != 'completed' or run.get('conclusion') != 'success':
        raise ReleaseCINotPassing('Dashboard approval requires passing Release CI for this exact PR, head, '
                                  'base and target.')
