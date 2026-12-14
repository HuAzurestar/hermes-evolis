"""Exact Pack checks on the existing native Await journal; no independent scheduler."""

import json
import re
from dataclasses import asdict
from time import monotonic

from ..connectors.git.workspace import EVOLIS_REPO, WorkspaceError  # noqa: TID252 - relocatable Hermes payload
from ..connectors.github.ci_observer import (  # noqa: TID252 - relocatable Hermes payload
    GitHubReadError,
    decode_gh_json,
    read_gh_bytes,
)
from ..connectors.github.pack_dispatch import staging_matches  # noqa: TID252 - relocatable Hermes payload
from ..core.await_engine import AwaitStore, Observation  # noqa: TID252 - relocatable Hermes payload
from . import actions, trigger
from .graph import digest

__all__ = ['PackObserver', 'proof', 'trigger']


def _observe(plan, pin, get):
    rid = pin['actions_run_id']
    head = plan['head_sha']
    if (type(rid) is not int or rid <= 0 or plan['repository'] != EVOLIS_REPO
            or not re.fullmatch('[0-9a-f]{40}', head)):
        raise ValueError
    path = f'actions/runs/{rid}'
    run = get(path)
    commit = get('git/commits/' + head)
    if not actions.matches_run(plan, pin, run, commit):
        return Observation('mid_failed', 'stale_target', 'Pinned Actions identity changed.')
    if run['status'] in ('queued', 'waiting', 'pending', 'requested', 'in_progress'):
        return Observation('running', 'running', 'Exact Pack attempt observed.')
    if run['status'] != 'completed' or run['conclusion'] not in ('success', 'failure'):
        return Observation('mid_failed', 'inconclusive', 'Pack did not return a CI verdict.')
    jobs = get(path + '/attempts/1/jobs?per_page=100')
    match = actions.match_attempt(plan, pin, run, jobs, commit)
    if not match:
        return Observation('retryable', 'incomplete_jobs', 'Incomplete or inconsistent Actions jobs.')
    # A rerun can begin between reads. Do not reuse the older attempt after that transition.
    if not staging_matches(plan, get) or actions.match_attempt(plan, pin, get(path), jobs, commit) != match:
        return Observation('mid_failed', 'stale_target', 'Staging protection, target or Actions attempt changed.')
    failed = sorted(row['name'] for row in jobs['jobs'] if row['conclusion'] == 'failure')
    identity = dict(actions_run_id=str(rid), actions_attempt='1', trigger_id=plan['trigger_id'],
                    job_ids=json.dumps(match['job_ids'], sort_keys=True), failed_jobs=json.dumps(failed))
    return Observation('mid_failed' if failed else 'passed', 'ci_failed' if failed else 'ci_passed',
                       'Exact Pack Actions attempt and required jobs verified.',
                       logs_ref=f'https://github.com/{EVOLIS_REPO}/actions/runs/{rid}/attempts/1', identity=identity)


class PackObserver:
    def observe(self, target, *, budget):
        deadline = monotonic() + budget

        def get(path):
            left = deadline - monotonic()
            if left <= 0:
                raise GitHubReadError('timeout')
            args = ['api', '--hostname', 'github.com', f'repos/{EVOLIS_REPO}/{path}']
            return decode_gh_json(read_gh_bytes(args, left))

        try:
            plan, pin = json.loads(target['plan']), json.loads(target['pin'])
            if target['source_id'] != plan['trigger_id']:
                raise ValueError
            result = _observe(plan, pin, get)
            if monotonic() >= deadline:
                raise GitHubReadError('timeout')
            return result
        except GitHubReadError as exc:
            status = 'rate_limited' if exc.kind == 'rate_limited' else 'retryable'
            return Observation(status, 'network_unavailable', 'Pack provider read unavailable.')
        except (ValueError, TypeError, KeyError, RecursionError, WorkspaceError):
            return Observation('retryable', 'invalid_response', 'Invalid Pack response or identity.')


def _only(rows):
    if len(rows) != 1:
        raise WorkspaceError('unverified_pack_await')
    return rows[0]


def _readback(root, snapshot, plan):
    rows = snapshot['decisions']
    provider = {'pack': trigger.PROVIDER, 'baseline': trigger.BASE, 'subset': trigger.SUBSET}[plan['phase']]
    owned = [r for r in rows if r.get('provider') == provider
             and (provider != trigger.SUBSET or r.get('target', {}).get('source_id') == plan['trigger_id'])]
    op = _only([r for r in owned if r['kind'] == 'external_operation_started'])
    finish = _only([r for r in owned if r['kind'] == 'external_operation_finished'])
    receipt = rows[rows.index(op) - 1]
    binding = snapshot['control']['binding']
    if (receipt['kind'] != 'task_tool_finished' or receipt.get('result', {}).get('plan') != plan
            or rows.index(finish) <= rows.index(op) or op.get('status') != 'waiting'
            or op['target'] != trigger.target(snapshot, receipt)
            or op['session_id'] != binding['session_id'] or finish['status'] != 'finished'
            or finish.get('delivery_id') != trigger.delivery_id(op)
            or any(op[k] != plan[k] for k in ('claim_id', 'binding_id', 'stop_revision', 'task_name'))
            or any(finish[k] != op[k] for k in ('operation_id', 'target', 'started_at', 'provider', 'session_id',
                                                'task_name', 'claim_id', 'binding_id', 'stop_revision'))):
        raise WorkspaceError('stale_pack_await')
    journal = AwaitStore.for_profile(root)
    key = op['operation_id']
    state = journal.read(key)
    scope = {k: str(op[k]) for k in ('claim_id', 'binding_id', 'session_id', 'stop_revision')}
    if (journal.retirement(key) or state.spec.kind != trigger.KIND or state.spec.target != op['target']
            or state.spec.scope != dict(scope, run_id=snapshot['run_id']) or state.started_at != op['started_at']
            or state.spec.timeout != plan['timeout_seconds'] or state.spec.await_id != key or not state.readback
            or digest(asdict(state.readback)) != digest(finish['result'])):
        raise WorkspaceError('unverified_pack_await')
    return finish, receipt['result']['pin']


def proof(root, snapshot, plan):
    finish, pin = _readback(root, snapshot, plan)
    result = finish['result']
    pair = (result['outcome'], result['cause'])
    if pair not in (('passed', 'ci_passed'), ('failed', 'ci_failed')):
        cause = {'not_started': 'ci_not_triggered', 'await_timeout': 'timeout'}.get(pair[1], pair[1])
        raise WorkspaceError(f'pack_await_blocked:{cause}')
    identity = result['identity']
    jobs, failed = json.loads(identity['job_ids']), json.loads(identity['failed_jobs'])
    if (identity['actions_run_id'] != str(pin['actions_run_id']) or identity['actions_attempt'] != '1'
            or identity['trigger_id'] != plan['trigger_id'] or set(jobs) != set(plan['required_checks'])
            or len(set(jobs.values())) != len(jobs) or not set(failed) <= set(jobs)
            or bool(failed) != (pair[0] == 'failed')):
        raise WorkspaceError('inconsistent_pack_result')
    return dict(status='red_for_triage' if failed else 'passed', triggered=True, dispatchable=False,
                pack_run_id=plan['pack_run_id'], operation_id=plan['operation_id'],
                assembly_call_id=plan['assembly_call_id'],
                trigger_id=plan['trigger_id'], await_id=finish['operation_id'], delivery_id=finish['delivery_id'],
                base_sha=plan['base_sha'], head_sha=plan['head_sha'], tree_sha=plan['tree_sha'],
                gate_claim_id=plan['claim_id'], pin=pin, job_ids=jobs, failed_jobs=failed,
                readback_digest=digest(result),
                triage='comparison_required' if failed else 'no_ejection', ejection_authorized=False)
