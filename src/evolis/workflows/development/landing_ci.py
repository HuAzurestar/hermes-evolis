"""Bind a confirmed local Ready transition to the original development acceptance."""

import json
from datetime import datetime, timezone
from hashlib import sha256

from ...connectors.git.workspace import EVOLIS, WorkspaceError  # noqa: TID252 - relocatable Hermes payload
from ...connectors.github.release_observer import select_ready_run  # noqa: TID252 - relocatable Hermes payload
from ...core.await_engine.model import START_PROBE_SECONDS  # noqa: TID252 - relocatable Hermes payload
from .landing import ready_blocker

__all__ = ['LAND', 'PROVIDER', 'READY_TIMEOUT', 'matches_ready', 'target', 'selector', 'readback']

LAND = 'evolis_development_confirm_landing'
PROVIDER = 'development-ready-ci'
READY_TIMEOUT = 1800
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


def matches_ready(snapshot, op):
    intent = _intent(snapshot, op['target']['head_sha'])
    approval = _approval(snapshot)
    return bool(intent and approval and op.get('task_name') == 'landing' and op.get('provider') == PROVIDER
                and all(op.get(k) == intent.get(k) for k in _SCOPE)
                and op['target'] == _target(intent, approval))


def _completion(snapshot, op):
    control = snapshot['control']
    binding = control['binding']
    if (op['claim_id'] != control['claims']['landing']['claim_id'] or op['binding_id'] != binding['binding_id']
            or op['session_id'] != binding['session_id'] or op.get('stop_revision') != control.get('stop_revision')
            or not matches_ready(snapshot, op)):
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
    finish = _completion(snapshot, op)
    if not finish:
        raise WorkspaceError('Ready CI has no current completion; no write.')
    return finish


def _legacy_miss(result):
    # Only the old, unpinned timer verdict. Never reopen an observed failure,
    # a new negative deadline probe, a stopped operation or a hard timeout.
    return (result.get('outcome') == 'failed' and result.get('cause') == 'ci_not_triggered'
            and not result.get('identity')
            and result.get('evidence_summary') == 'No start observed before probe deadline.')


def _recovered_pin(snapshot, finish):
    # Only the first successful read-only reconciliation can supply a missing
    # pin. A later rerun must not replace it, even after another restart.
    for row in snapshot['decisions']:
        result = row.get('result') or {}
        if (row['kind'] == 'task_tool_finished' and row.get('tool_name') == LAND and row.get('status') == 'ok'
                and not row.get('late_after_stop') and not row.get('late_after_takeover')
                and all(row.get(k) == finish.get(k) for k in _SCOPE)
                and result.get('state') == 'ready_ci_verified'
                and result.get('reconciled_operation_id') == finish['operation_id']):
            return result['reconciled_identity']
    return None


def _reader(snapshot, finish):
    result = finish['result']
    identity = None
    if result.get('outcome') == 'passed' and result.get('cause') == 'ci_passed':
        identity = result.get('identity')
    elif _legacy_miss(result):
        identity = _recovered_pin(snapshot, finish)
    if not identity or not identity.get('actions_run_id') or not identity.get('actions_attempt'):
        raise WorkspaceError('Ready CI did not pass: ' + str(result.get('cause')) + '; no write.')
    pinned = dict(finish['target'], actions_run_id=identity['actions_run_id'],
                  actions_attempt=identity['actions_attempt'])
    return lambda rows: select_ready_run(rows, pinned)


def selector(snapshot, facts, pr):
    finish = _pin(snapshot, facts, pr)
    return _reader(snapshot, finish) if finish else None


def _legacy_check(finish, checks):
    identity = {}

    def timestamp(value):
        return datetime.strptime(value, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc).timestamp()

    def select(rows):
        row = select_ready_run(rows, finish['target'])
        if not row:
            return None
        try:
            created, updated = timestamp(row['created_at']), timestamp(row['updated_at'])
        except (KeyError, TypeError, ValueError):
            return None
        # Prove the workflow existed during the original probe and was green
        # within the original budget. No new wait or rewrite of the old result.
        start = finish['started_at']
        if created > start + START_PROBE_SECONDS or not created <= updated < start + READY_TIMEOUT:
            return None
        identity.update(actions_run_id=str(row['id']), actions_attempt=str(row['run_attempt']))
        return row

    if checks(ready_after=int(finish['target']['ready_after']), ready=select) and identity:
        return dict(state='ready_ci_verified', reconciled_operation_id=finish['operation_id'],
                    reconciled_identity=identity)
    return {}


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
    reply = {**facts, 'ready': False, 'draft': False, 'state': 'ready_ci_failed', 'external_readback': result}
    if _legacy_miss(result):
        pin = _recovered_pin(snapshot, finish)
        if not pin:
            return {**reply, **_legacy_check(finish, checks)}
        reply.update(reconciled_operation_id=finish['operation_id'], reconciled_identity=pin)
    if result['outcome'] == 'passed' or 'reconciled_identity' in reply:
        passed = checks(ready_after=int(finish['target']['ready_after']), ready=_reader(snapshot, finish))
        reply['state'] = 'ready_ci_verified' if passed else 'ready_ci_not_verified'
    return reply
