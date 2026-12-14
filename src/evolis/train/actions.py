"""Build an inert GitHub Actions plan. No network, credential, trigger, or approval capability."""

import json
import re
from hashlib import sha256

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from ..connectors.git.train_policy import pinned_blob  # noqa: TID252 - relocatable Hermes payload
from ..connectors.git.workspace import EVOLIS_REPO, WorkspaceError  # noqa: TID252 - relocatable Hermes payload
from .graph import digest

__all__ = ['plan']

_MAX_CHECKS = 32
_MAX_TIMEOUT = 3600
_TITLE = 'Evolis Pack: ${{ inputs.trigger_id }}'


def _unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError('duplicate policy field')
    return dict(pairs)


def _policy(raw):
    try:
        data = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        raise WorkspaceError('invalid_pack_ci_policy') from None
    if not isinstance(data, dict) or data.get('provider') != 'github_actions':
        raise WorkspaceError('unsupported_provider')
    workflow = data.get('provider_workflow')
    jobs = data.get('required_checks')
    timeout = data.get('timeout_seconds', 1800)
    if (data.keys() - {'provider', 'provider_workflow', 'required_checks', 'timeout_seconds'}
            or not isinstance(workflow, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,80}\.ya?ml', workflow)
            or not isinstance(jobs, list) or not 0 < len(jobs) <= _MAX_CHECKS
            or not all(isinstance(job, str) and re.fullmatch('[a-zA-Z_][a-zA-Z0-9_-]{0,99}', job) for job in jobs)
            or len(set(jobs)) != len(jobs) or type(timeout) is not int or not 0 < timeout <= _MAX_TIMEOUT):
        raise WorkspaceError('invalid_pack_ci_policy')
    return {**data, 'timeout_seconds': timeout}


def _workflow(raw, checks):
    try:
        doc = YAML(typ='safe', pure=True).load(raw.decode('utf-8'))
        trigger = doc['on']
        jobs = doc['jobs']
        inputs = trigger['workflow_dispatch']['inputs']
        if (doc['run-name'] != _TITLE or set(trigger) != {'workflow_dispatch'}
                or inputs != {'trigger_id': {'type': 'string', 'required': True}}
                or inputs['trigger_id']['required'] is not True
                or doc['permissions'] != {'contents': 'read'} or set(jobs) != set(checks)):
            raise ValueError
        for key in checks:
            job = jobs[key]
            if (not isinstance(job, dict) or job.get('name', key) != key
                    or {'strategy', 'permissions', 'uses', 'secrets', 'if', 'continue-on-error'}.intersection(job)
                    or not isinstance(job.get('steps'), list) or not job['steps']):
                raise ValueError
    except (KeyError, TypeError, ValueError, RecursionError, YAMLError):
        raise WorkspaceError('invalid_pack_workflow') from None


def plan(repo, snapshot, record, call):
    """Only the frozen target can define the workflow and its complete set of static job IDs."""
    if record['status'] != 'assembled':
        raise WorkspaceError('assembly_not_candidate')
    base, head = record['base_sha'], record['head_sha']
    raw = pinned_blob(repo, base, head, '.evolis/train-ci.json')
    policy = _policy(raw)
    workflow = pinned_blob(repo, base, head, '.github/workflows/' + policy['provider_workflow'])
    _workflow(workflow, policy['required_checks'])
    control = snapshot['control']
    binding = control['binding']
    claim = control['claims']['pack-gate']['claim_id']
    target = {key: record[key] for key in ('pack_run_id', 'operation_id', 'base_sha', 'head_sha', 'tree_sha',
                                           'selection_digest')}
    intent = dict(**target, **policy, repository=EVOLIS_REPO, phase='pack', event='workflow_dispatch',
                  assembly_digest=digest(record), assembly_call_id=call, policy_sha256=sha256(raw).hexdigest(),
                  workflow_sha256=sha256(workflow).hexdigest(), task_name='pack-gate', claim_id=claim,
                  binding_id=binding['binding_id'], binding_epoch=binding['binding_epoch'],
                  stop_revision=control.get('stop_revision'), trigger_epoch=1)
    return {**intent, 'trigger_id': digest(intent)}
