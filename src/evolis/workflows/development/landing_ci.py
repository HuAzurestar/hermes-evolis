"""Bind a confirmed local Ready transition to the original development acceptance."""

import json
from hashlib import sha256

from ...connectors.git.workspace import EVOLIS, WorkspaceError  # noqa: TID252 - relocatable Hermes payload
from ...connectors.github.release_observer import select_ready_run  # noqa: TID252 - relocatable Hermes payload
from .landing import ready_blocker

__all__ = ['LAND', 'PROVIDER', 'target', 'selector', 'readback']

LAND = 'evolis_development_confirm_landing'
PROVIDER = 'development-ready-ci'
_SCOPE = ('task_name', 'binding_id', 'claim_id', 'stop_revision')


def _approval(snapshot):
    return next((row.get('metadata', {}).get('call_id') for row in reversed(snapshot['decisions'])
                 if row['kind'] == 'checkout' and row.get('task_name') == 'acceptance'
                 and row.get('action') == 'success' and row.get('to') == 'S'), None)


def _intent(snapshot, head):
    return next((r for r in reversed(snapshot['decisions']) if r['kind'] == 'delivery_write_intent'
                 and r.get('tool_name') == LAND and r.get('write_key') == 'ready:' + head), None)


def _target(intent, approval):
    scope = intent['ready_scope']
    candidate = scope['candidate']
    policy = candidate['policy']
    return dict(kind=PROVIDER, repository=policy['repository'], base_branch=policy['base_branch'],
                pr_number=str(candidate['pr_number']), head_sha=candidate['head_sha'], base_sha=candidate['base_sha'],
                source_id=intent['call_id'], approval_id=approval, ready_after=str(intent['ready_after']),
                scope_sha256=sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest())


def _confirmed(snapshot, receipt):
    result = receipt.get('result') or {}
    return (snapshot['definition']['id'] == EVOLIS and receipt.get('task_name') == 'landing'
            and receipt.get('tool_name') == LAND and receipt.get('status') == 'ok'
            and not receipt.get('late_after_stop') and not receipt.get('late_after_takeover')
            and result.get('state') == 'github_checks_pending_or_blocked' and result.get('ready') is False
            and result.get('draft') is False and (result.get('landing_policy') or {}).get('landing_mode') == 'direct')


def target(snapshot, receipt):
    if not _confirmed(snapshot, receipt):
        return None
    result = receipt['result']
    intent = _intent(snapshot, result['head_sha'])
    approval = _approval(snapshot)
    if not approval or not intent or type(intent.get('ready_after')) is not int:
        return None
    if any(intent.get(k) != receipt.get(k) for k in (*_SCOPE, 'call_id')):
        return None
    candidate = (intent.get('ready_scope') or {}).get('candidate')
    if not candidate or any(result.get(k) != v for k, v in candidate.items()):
        return None
    if _operation(snapshot, intent):
        return None
    return _target(intent, approval)


def _operation(snapshot, intent):
    return next((r for r in reversed(snapshot['decisions']) if r['kind'] == 'external_operation_started'
                 and r.get('provider') == PROVIDER and r['target']['source_id'] == intent['call_id']), None)


def _completion(snapshot, op, intent):
    control = snapshot['control']
    binding = control['binding']
    if (op['claim_id'] != control['claims']['landing']['claim_id'] or op['binding_id'] != binding['binding_id']
            or op['session_id'] != binding['session_id'] or op.get('stop_revision') != control.get('stop_revision')
            or op['target'] != _target(intent, _approval(snapshot))):
        raise WorkspaceError('Development Ready CI ownership or approval changed; no write.')
    return next((r for r in snapshot['decisions'] if r['kind'] == 'external_operation_finished'
                 and r.get('status') == 'finished' and all(r.get(k) == op.get(k) for k in
                 (*_SCOPE, 'session_id', 'provider', 'operation_id', 'started_at', 'target'))), None)


def _pin(snapshot, facts, pr):
    intent = _intent(snapshot, facts['head_sha'])
    if not intent or not (op := _operation(snapshot, intent)):
        return None
    if intent['ready_scope'] != {'candidate': facts, 'node': pr.get('node_id')} or pr.get('draft') is not False:
        raise WorkspaceError('Ready candidate or node changed; do not repeat Ready.')
    finish = _completion(snapshot, op, intent)
    if not finish:
        raise WorkspaceError('Ready CI has no current completion; no write.')
    return finish


def _reader(finish):
    result = finish['result']
    identity = result.get('identity') or {}
    if (result.get('outcome') != 'passed' or result.get('cause') != 'ci_passed'
            or not identity.get('actions_run_id') or not identity.get('actions_attempt')):
        raise WorkspaceError('Ready CI did not pass: ' + str(result.get('cause')) + '; no write.')
    pinned = dict(finish['target'], actions_run_id=identity['actions_run_id'],
                  actions_attempt=identity['actions_attempt'])
    return lambda rows: select_ready_run(rows, pinned)


def selector(snapshot, facts, pr):
    finish = _pin(snapshot, facts, pr)
    return _reader(finish) if finish else None


def readback(snapshot, facts, pr, read_open, checks):
    """A wake requests a read, never a Ready, merge, approval or new wait."""
    if pr.get('state') == 'open' and pr.get('draft') is False and ready_blocker(snapshot):
        read_open()
        manual = (facts.get('landing_policy') or {}).get('landing_mode') == 'manual'
        state = 'manual_landing_required' if manual else 'github_checks_pending_or_blocked'
        return {**facts, 'ready': False, 'state': state, 'draft': False}
    if pr.get('state') != 'open' or not (finish := _pin(snapshot, facts, pr)):
        return None
    live = read_open()
    if live.get('node_id') != pr.get('node_id') or live.get('draft') is not False:
        raise WorkspaceError('Ready PR changed during readback.')
    result = finish['result']
    state = 'ready_ci_failed'
    if result['outcome'] == 'passed':
        passed = checks(ready_after=int(finish['target']['ready_after']), ready=_reader(finish))
        state = 'ready_ci_verified' if passed else 'ready_ci_not_verified'
    return {**facts, 'ready': False, 'draft': False, 'state': state, 'external_readback': result}
