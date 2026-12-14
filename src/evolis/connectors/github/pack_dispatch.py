"""Optional GitHub capability, supplied only by an authorized host, never by tool arguments."""

import re

from ..git.workspace import EVOLIS_REPO, WorkspaceError  # noqa: TID252 - relocatable Hermes payload

__all__ = ['PackDispatch', 'staging_branch', 'staging_matches']


def staging_branch(plan):
    key = plan['trigger_id']
    if plan['phase'] == 'pack':
        return 'pack-' + key
    count = len(plan.get('ordered_source_run_ids', []))
    if ((plan['phase'], count) not in {('baseline', 0), ('subset', 1), ('subset', 2)}
            or plan['task_name'] != 'pack-triage' or not re.fullmatch('[a-f0-9]{40}', plan['base_sha'])
            or (plan['head_sha'] == plan['base_sha']) != (count == 0)
            or not re.fullmatch('[a-f0-9]{64}', plan['probe_id']) or plan['original_trigger_id'] == key):
        raise WorkspaceError('invalid_pack_probe')
    return f"pack-probe-{count}-{plan['base_sha']}-{key}"


def staging_matches(plan, get):
    """A protected flag is necessary but is not authorization or proof of immutability."""
    trigger = plan['trigger_id']
    if not re.fullmatch('[0-9a-f]{64}', trigger):
        return False
    branch = staging_branch(plan)
    stage = get('branches/' + branch)
    if (not isinstance(stage, dict) or stage.get('name') != branch or stage.get('protected') is not True
            or not isinstance(stage.get('commit'), dict) or stage['commit'].get('sha') != plan['head_sha']):
        return False
    for name, sha in (('develop', plan['base_sha']), (branch, plan['head_sha'])):
        ref = get('git/ref/heads/' + name)
        if (not isinstance(ref, dict) or ref.get('ref') != 'refs/heads/' + name
                or not isinstance(ref.get('object'), dict) or ref['object'].get('type') != 'commit'
                or ref['object'].get('sha') != sha):
            return False
    return True


class PackDispatch:
    def __init__(self, request, grant, reconcile):
        self.request = request
        self.grant = grant
        self.reconcile = reconcile

    def get(self, path):
        return self.request(f'repos/{EVOLIS_REPO}/{path}')

    def lookup(self, plan, scope):
        return self.reconcile(plan, scope)

    def _check(self, plan, branch):
        if (plan['repository'] != EVOLIS_REPO or not re.fullmatch('[0-9a-f]{64}', plan['trigger_id'])
                or branch != staging_branch(plan) or self.grant(plan, branch) is not True
                or not re.fullmatch(r'[a-zA-Z0-9_-]{1,80}\.ya?ml', plan['provider_workflow'])):
            raise WorkspaceError('pack_dispatch_not_authorized')
        base = f'repos/{EVOLIS_REPO}/'
        workflow = self.request(base + 'actions/workflows/' + plan['provider_workflow'])
        if (workflow['path'] != '.github/workflows/' + plan['provider_workflow'] or workflow['state'] != 'active'
                or type(workflow['id']) is not int or workflow['id'] <= 0):
            raise WorkspaceError('invalid_pack_workflow')
        if not staging_matches(plan, self.get):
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
        branch = staging_branch(plan)
        authorize()
        workflow = self._check(plan, branch)
        if (path != f'repos/{EVOLIS_REPO}/actions/workflows/{workflow}/dispatches'
                or body != dict(ref=branch, inputs={'trigger_id': plan['trigger_id']}, return_run_details=True)
                or self.grant(plan, branch) is not True):
            raise WorkspaceError('pack_dispatch_not_authorized')
        authorize(resume_write=True)
        return self.request(path, body=body)
