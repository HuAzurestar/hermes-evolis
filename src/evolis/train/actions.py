"""Build an inert GitHub Actions plan. No network, credential, trigger, or approval capability."""

import json
import re
from datetime import datetime
from hashlib import sha256

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from ..connectors.git.train_policy import pinned_blob  # noqa: TID252 - relocatable Hermes payload
from ..connectors.git.workspace import EVOLIS_REPO, WorkspaceError  # noqa: TID252 - relocatable Hermes payload
from ..connectors.github.pack_dispatch import staging_branch  # noqa: TID252 - relocatable Hermes payload
from .graph import digest

__all__ = ['match_attempt', 'matches_run', 'plan']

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


def plan(repo, snapshot, record, call, claim=None):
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
    claim = claim or control['claims']['pack-gate']['claim_id']
    target = {key: record[key] for key in ('pack_run_id', 'operation_id', 'base_sha', 'head_sha', 'tree_sha',
                                           'selection_digest')}
    intent = dict(**target, **policy, repository=EVOLIS_REPO, phase='pack', event='workflow_dispatch',
                  assembly_digest=digest(record), assembly_call_id=call, policy_sha256=sha256(raw).hexdigest(),
                  workflow_sha256=sha256(workflow).hexdigest(), task_name='pack-gate', claim_id=claim,
                  binding_id=binding['binding_id'], binding_epoch=binding['binding_epoch'],
                  stop_revision=control.get('stop_revision'), trigger_epoch=1)
    return {**intent, 'trigger_id': digest(intent)}


def _positive(value):
    return type(value) is int and value > 0


def _time(value):
    if not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z', value):
        raise ValueError
    return datetime.fromisoformat(value[:-1] + '+00:00')


def _owned(pin, run):
    if 'staging' not in pin:
        return 'grant_digest' not in pin
    owner = pin['staging']
    actor, repo = run['actor']['id'], run['repository']['id']
    return (_positive(actor) and _positive(repo) and actor == owner['actor_id'] and repo == owner['repository_id']
            and owner['workflow_id'] == pin['workflow_id'] and bool(pin.get('grant_digest')))


def matches_run(plan, pin, run, commit):
    ids = {'id': 'actions_run_id', 'run_attempt': 'actions_attempt', 'workflow_id': 'workflow_id'}
    if not all(_positive(run[k]) and _positive(pin[v]) and run[k] == pin[v] for k, v in ids.items()):
        return False
    if run['run_attempt'] != 1 or pin['branch'] != staging_branch(plan) or not _owned(pin, run):
        return False
    trigger = plan['trigger_id']
    return (plan['provider'] == 'github_actions' and plan['phase'] in ('pack', 'baseline', 'subset')
            and trigger == pin['trigger_id'] == digest({k: v for k, v in plan.items() if k != 'trigger_id'})
            and run['repository']['full_name'] == plan['repository'] == EVOLIS_REPO
            and run['event'] == plan['event'] == 'workflow_dispatch'
            and run['display_title'] == 'Evolis Pack: ' + trigger and run['head_branch'] == pin['branch']
            and run['path'] == '.github/workflows/' + plan['provider_workflow']
            and run['head_sha'] == plan['head_sha'] == commit['sha'] and commit['tree']['sha'] == plan['tree_sha']
            and type(pin['after_run_id']) is int and 0 <= pin['after_run_id'] < run['id']
            and _time(run['created_at']) >= _time(pin['not_before']))


def _jobs(run, payload, required):
    rows = payload['jobs']
    if (not isinstance(rows, list) or type(payload['total_count']) is not int or not rows
            or payload['total_count'] != len(rows) or len(rows) != len(required)):
        return None
    ids = {}
    failed = False
    for row in rows:
        if (not _positive(row['id']) or row['id'] in ids.values() or row['name'] in ids or row['name'] not in required
                or not _positive(row['run_id']) or row['run_id'] != run['id'] or row['head_sha'] != run['head_sha']
                or not _positive(row['run_attempt']) or row['run_attempt'] != run['run_attempt']
                or row['status'] != 'completed' or row['conclusion'] not in ('success', 'failure')):
            return None
        ids[row['name']] = row['id']
        failed = failed or row['conclusion'] == 'failure'
    return ids if run['conclusion'] == ('failure' if failed else 'success') else None


def match_attempt(plan, pin, run, jobs, commit):
    """Correlate trusted host pins and provider reads. Never grant Checkout or infer failure from missing data."""
    try:
        if run['status'] != 'completed' or not matches_run(plan, pin, run, commit):
            return None
        if matched := _jobs(run, jobs, plan['required_checks']):
            return dict(trigger_id=plan['trigger_id'], actions_run_id=run['id'], actions_attempt=run['run_attempt'],
                        job_ids=matched, conclusion=run['conclusion'])
    except (KeyError, TypeError, ValueError, RecursionError, WorkspaceError):
        return None
    return None
