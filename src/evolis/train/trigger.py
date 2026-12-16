"""Pack dispatch boundary. Only a host-owned, scoped transport can make a write."""

import json
from datetime import datetime, timezone

from ..connectors.git.workspace import WorkspaceError  # noqa: TID252 - relocatable Hermes payload
from ..connectors.github.pack_dispatch import (  # noqa: TID252 - relocatable Hermes payload
    staging_branch,
    staging_matches,
)
from . import actions, staging
from .graph import digest

__all__ = ['SUBSET', 'SUB_START', 'SUB_READ', 'BASE', 'BASE_READ', 'BASE_START', 'ROUTES', 'TRIAGE', 'KIND',
           'PROVIDER', 'START', 'TASK',
           'TOOL', 'begin', 'delivery_id', 'start_time', 'target']

START = 'train_pack_gate_start'
TASK = 'pack-gate'
TOOL = 'train_pack_gate_read'
PROVIDER = 'train-pack-actions'
KIND = 'pack_actions_ci'
BASE = 'train-pack-baseline'
TRIAGE = 'pack-triage'
BASE_START = 'train_pack_baseline_start'
BASE_READ = 'train_pack_baseline_read'
SUBSET = 'train-pack-subset'
SUB_START = 'train_pack_subset_start'
SUB_READ = 'train_pack_subset_read'
ROUTES = {START: (TASK, PROVIDER, TOOL), BASE_START: (TRIAGE, BASE, BASE_READ),
          SUB_START: (TRIAGE, SUBSET, SUB_READ)}
_STARTS = {'pack': START, 'baseline': BASE_START, 'subset': SUB_START}
_PORTS = {'pack': 'pack_dispatch', 'baseline': 'pack_baseline', 'subset': 'pack_subset'}


def start_time(provider, target, clock):
    return float(target['started_at']) if provider in (PROVIDER, BASE, SUBSET) else clock()


def delivery_id(op):
    return digest(['pack-wake', op['operation_id'], op['claim_id'], op['target']['source_id']])[:32]


def _intent(snapshot, plan):
    tool = _STARTS[plan['phase']]
    rows = [r for r in snapshot['decisions'] if r['kind'] == 'delivery_write_intent'
            and r.get('tool_name') not in (ROUTES.keys() - {tool})]
    if tool == SUB_START:
        key = 'pack:' + plan['trigger_id']
        rows = [r for r in rows if r.get('tool_name') != SUB_START or r.get('write_key') == key]
    if any(r['kind'] == 'await_operation' for r in snapshot['decisions']):
        raise WorkspaceError('unverified_gate_history')
    if not rows:
        return None
    row = rows[0]
    if (len(rows) != 1 or row.get('tool_name') != tool or row.get('write_key') != 'pack:' + plan['trigger_id']
            or any(row.get(k) != plan[k] for k in ('claim_id', 'binding_id', 'stop_revision', 'task_name'))
            or row.get('pack_scope', {}).get('trigger_id') != plan['trigger_id']):
        raise WorkspaceError('stale_pack_intent')
    return row['pack_scope']


def _scope(plan, port, now):
    branch = staging_branch(plan)
    # The host must check the protected staging ref and grant before the CAS and again at send.
    try:
        grant = port.prepare(plan, branch)
    except (AttributeError, KeyError, TypeError, OSError, RuntimeError) as exc:
        raise WorkspaceError('pack_dispatch_not_authorized') from exc
    if plan['phase'] != 'pack' and (not isinstance(grant, dict)
            or grant.get('workflow_id') != plan['original_workflow_id']
            or type(grant.get('after_run_id')) is not int
            or grant['after_run_id'] < plan.get('previous_run_id', plan['original_run_id'])):
        raise WorkspaceError('stale_baseline_watermark')
    if (not isinstance(grant, dict) or grant.get('trigger_id') != plan['trigger_id']
            or grant.get('head_sha') != plan['head_sha'] or grant.get('branch') != branch
            or type(grant.get('workflow_id')) is not int or grant['workflow_id'] <= 0
            or type(grant.get('after_run_id')) is not int or grant['after_run_id'] < 0):
        raise WorkspaceError('pack_dispatch_not_authorized')
    identity = {k: grant[k] for k in ('staging', 'grant_digest')} if 'staging' in grant else {}
    return dict(**identity, trigger_id=plan['trigger_id'], branch=branch, workflow_id=grant['workflow_id'],
                after_run_id=grant['after_run_id'], started_at=now,
                not_before=datetime.fromtimestamp(now, timezone.utc).strftime(
                    '%Y-%m-%dT%H:%M:%SZ'))


def _pin(plan, scope, response):
    rid = response.get('workflow_run_id') if isinstance(response, dict) else None
    repo = plan['repository']
    if (type(rid) is not int or rid <= scope['after_run_id']
            or response.get('run_url') != f'https://api.github.com/repos/{repo}/actions/runs/{rid}'
            or response.get('html_url') != f'https://github.com/{repo}/actions/runs/{rid}'):
        raise WorkspaceError('pack_dispatch_reconcile_required')
    return dict(scope, actions_run_id=rid, actions_attempt=1)


def _recover(plan, scope, port):
    # No listing by latest SHA. Require the original ID from the host plus an independent read.
    try:
        response = port.lookup(dict(plan), dict(scope))
        pin = _pin(plan, scope, response)
        run = port.get(f"actions/runs/{pin['actions_run_id']}")
        commit = port.get('git/commits/' + plan['head_sha'])
        if actions.matches_run(plan, pin, run, commit) and staging_matches(plan, port.get):
            staging.recheck(port, plan)
            return pin
    except (AttributeError, KeyError, TypeError, ValueError, OSError, RuntimeError) as exc:
        raise WorkspaceError('pack_dispatch_reconcile_required') from exc
    raise WorkspaceError('pack_dispatch_reconcile_required')


def _previous(snapshot, plan):
    tool = _STARTS[plan['phase']]
    for row in snapshot['decisions']:
        if (row['kind'] == 'external_operation_started' and row.get('task_name') == plan['task_name']
                and (tool != SUB_START or row['target']['source_id'] == plan['trigger_id'])):
            raise WorkspaceError('read_original_pack_await')
    return next((row['result']['pin'] for row in snapshot['decisions']
                 if row['kind'] == 'task_tool_finished' and row.get('tool_name') == tool
                 and row.get('status') == 'ok' and not row.get('late_after_stop') and not row.get('late_after_takeover')
                 and row['result'].get('plan') == plan), None)


def begin(snapshot, plan, authorize, host):
    scope = _intent(snapshot, plan)
    pin = _previous(snapshot, plan)
    if (not host or not host.available() or host.stopped.is_set()
            or not snapshot['control']['binding'].get('session_key')):
        raise WorkspaceError('pack_await_host_required')
    if pin is None:
        port = getattr(host, _PORTS[plan['phase']], None)
        if port is None:
            raise WorkspaceError('pack_dispatch_not_authorized')
        port = staging.bind(port, plan, scope)
        if scope is None:
            scope = _scope(plan, port, host.clock())
            authorize(reserve=True, write_key='pack:' + plan['trigger_id'], push_scope=scope)
            path = f"repos/{plan['repository']}/actions/workflows/{scope['workflow_id']}/dispatches"
            body = dict(ref=scope['branch'], inputs={'trigger_id': plan['trigger_id']}, return_run_details=True)
            try:
                response = port.dispatch(plan, path, body, authorize)
            except (AttributeError, KeyError, TypeError, OSError, ValueError, RuntimeError) as exc:
                raise WorkspaceError('pack_dispatch_reconcile_required') from exc
            pin = _pin(plan, scope, response)
        else:
            pin = _recover(plan, scope, port)
    return dict(state='awaiting_pack_actions', plan=plan, pin=pin, ready=False, dispatchable=False)


def target(snapshot, receipt):
    tool = receipt.get('tool_name')
    if (receipt.get('status') != 'ok' or tool not in ROUTES or receipt.get('late_after_stop')
            or receipt.get('late_after_takeover') or receipt.get('task_name') != ROUTES[tool][0]):
        return None
    result = receipt['result']
    plan, pin = result['plan'], result['pin']
    scope = _intent(snapshot, plan)
    if (plan['task_name'] != receipt['task_name'] or _STARTS.get(plan['phase']) != tool
            or not scope or pin != dict(scope, actions_run_id=pin['actions_run_id'], actions_attempt=1)
            or plan['pack_run_id'] != snapshot['run_id'] or plan['claim_id'] != receipt['claim_id']
            or plan['binding_id'] != receipt['binding_id']
            or plan['stop_revision'] != snapshot['control'].get('stop_revision')
            or plan['trigger_id'] != digest({k: v for k, v in plan.items() if k != 'trigger_id'})):
        raise WorkspaceError('stale_pack_intent')
    extra = {'gate_call_id': plan['gate_call_id']} if tool != START else {}
    if tool == SUB_START:
        extra['probe_id'] = plan['probe_id']
    return dict(**extra, kind=KIND, source_id=plan['trigger_id'], assembly_call_id=plan['assembly_call_id'],
                started_at=str(scope['started_at']),
                plan=json.dumps(plan, sort_keys=True), pin=json.dumps(pin, sort_keys=True),
                timeout_seconds=str(plan['timeout_seconds']))
