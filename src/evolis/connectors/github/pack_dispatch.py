"""Optional GitHub capability, supplied only by an authorized host, never by tool arguments."""

import re

from ..git.workspace import EVOLIS_REPO, WorkspaceError  # noqa: TID252 - relocatable Hermes payload

__all__ = ['PackDispatch']


class PackDispatch:
    def __init__(self, request, grant, reconcile):
        self.request = request
        self.grant = grant
        self.lookup = reconcile

    def _check(self, plan, branch):
        if (plan['repository'] != EVOLIS_REPO or not re.fullmatch('[0-9a-f]{64}', plan['trigger_id'])
                or branch != 'pack-' + plan['trigger_id'] or self.grant(plan, branch) is not True
                or not re.fullmatch(r'[a-zA-Z0-9_-]{1,80}\.ya?ml', plan['provider_workflow'])):
            raise WorkspaceError('pack_dispatch_not_authorized')
        base = f'repos/{EVOLIS_REPO}/'
        workflow = self.request(base + 'actions/workflows/' + plan['provider_workflow'])
        if (workflow['path'] != '.github/workflows/' + plan['provider_workflow'] or workflow['state'] != 'active'
                or type(workflow['id']) is not int or workflow['id'] <= 0):
            raise WorkspaceError('invalid_pack_workflow')
        for name, sha in (('develop', plan['base_sha']), (branch, plan['head_sha'])):
            ref = self.request(base + 'git/ref/heads/' + name)
            if (ref['ref'] != 'refs/heads/' + name or ref['object']['type'] != 'commit'
                    or ref['object']['sha'] != sha):
                raise WorkspaceError('stale_pack_ref')
        return workflow['id']

    def prepare(self, plan, branch):
        workflow = self._check(plan, branch)
        runs = self.request(f'repos/{EVOLIS_REPO}/actions/workflows/{workflow}/runs?per_page=1')
        rows = runs['workflow_runs']
        count = runs['total_count']
        if (type(count) is not int or count < 0 or not isinstance(rows, list) or len(rows) != min(1, count)
                or rows and (type(rows[0]['id']) is not int or rows[0]['id'] <= 0)):
            raise WorkspaceError('unknown_pack_watermark')
        return dict(trigger_id=plan['trigger_id'], branch=branch, head_sha=plan['head_sha'],
                    workflow_id=workflow, after_run_id=rows[0]['id'] if rows else 0)

    def dispatch(self, plan, path, body, authorize):
        branch = 'pack-' + plan['trigger_id']
        workflow = self._check(plan, branch)
        authorize()
        if (path != f'repos/{EVOLIS_REPO}/actions/workflows/{workflow}/dispatches'
                or body != dict(ref=branch, inputs={'trigger_id': plan['trigger_id']}, return_run_details=True)
                or self.grant(plan, branch) is not True):
            raise WorkspaceError('pack_dispatch_not_authorized')
        return self.request(path, body=body)
