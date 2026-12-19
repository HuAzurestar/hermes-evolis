"""Deterministic binding generations and sanitized context for operator handoffs."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from importlib import import_module
from typing import Any, cast
from uuid import uuid4

from .ci_blocker import current_ci_blocker
from .continuation_alerts import stalled_receipt
from .run_store import RunStore

__all__ = ['ControlDenied', 'HandoffRules', 'binding_epoch', 'handoff_context', 'handoff_view',
           'is_local_route', 'latest_handoff', 'local_route_profile', 'previous_binding',
           'takeover_scope', 'terminal_state', 'transfer_control']

_LOCAL_DM_ROUTE = re.compile(r'agent:([^:\s]+):local:dm:[^:\s]+')

@dataclass(frozen=True)
class HandoffRules:
    active_block: Callable[..., Any]
    blocked_form: Callable[..., Any]
    ordinary_block: Callable[..., Any]
    pending_approval: Callable[..., Any]
    workspace: Any

def local_route_profile(session_key: str) -> str | None:
    """Return the Profile of a well-formed local direct session route."""
    match = _LOCAL_DM_ROUTE.fullmatch(session_key)
    return match[1] if match else None


def is_local_route(session_key: str) -> bool:
    return local_route_profile(session_key) is not None


class ControlDenied(ValueError):
    """This call has no authority to perform the requested operation."""


def terminal_state(snapshot: Any) -> str | None:
    control: Any = snapshot.get('control')
    if (control and control.get('cancelled')) or snapshot.get('status') == 'cancelled':
        return 'cancelled'
    states = snapshot['task_states'].values()
    if 'F' in states:
        return 'failed'
    if all(state == 'S' for state in states):
        return 'completed'
    return None


def binding_epoch(snapshot: dict[str, Any]) -> int:
    """Return the current or last binding generation, including legacy Run journals."""
    control: dict[str, Any] = snapshot.get('control') or {}
    binding: dict[str, Any] = control.get('binding') or {}
    if type(epoch := binding.get('binding_epoch')) is int and epoch > 0:
        return epoch
    rows: list[dict[str, Any]] = snapshot['decisions']
    takeovers = sum(row['kind'] == 'run_takeover' for row in rows)
    return (1 if snapshot.get('initial_binding') or binding or takeovers else 0) + takeovers


def latest_handoff(snapshot: dict[str, Any]) -> dict[str, Any]:
    control: dict[str, Any] = snapshot.get('control') or {}
    binding: dict[str, Any] = control.get('binding') or {}
    binding_id = binding.get('binding_id')
    if not binding_id:
        return {}
    rows: list[dict[str, Any]] = snapshot['decisions']
    for revision in range(len(rows), 0, -1):
        row = rows[revision - 1]
        if row['kind'] == 'run_takeover':
            if row.get('binding_id') == binding_id and (context := row.get('handoff_context')) is not None:
                return {'revision': revision, **context}
            break
    return {}


def handoff_view(snapshot: dict[str, Any]) -> dict[str, Any]:
    context = latest_handoff(snapshot)
    view: dict[str, object] = {'binding_epoch': binding_epoch(snapshot), 'handoff_context': context} if context else {}
    # Historical takeover context is not the live state of the current turn.
    definition = snapshot['definition']
    control = snapshot['control']
    if (definition['id'] != 'evolis-development' or control.get('execution_allowed') is not True
            or control.get('session_ended') or terminal_state(snapshot)):
        return view
    states = snapshot['task_states']
    task = next((node['id'] for node in definition['tasks'] if states[node['id']] not in ('C', 'S')), None)
    if task is None:
        return view
    if states[task] == 'Q':
        view['continuation_hint'] = ('Q：等待外部结果。等待原操作唤醒，不主动续接、不重派、不发确认卡。'
                                     '核验时只按原 operation_id 回读；若缺失则先核账，不推定成功。')
    else:
        binding: dict[str, str] = control.get('binding') or {}
        claim: dict[str, str] = control['claims'].get(task) or {}
        scope = dict(binding_id=binding.get('binding_id'), claim_id=claim.get('claim_id'),
                     stop_revision=control.get('stop_revision'))
        if not (stalled := _handoff_stalled(snapshot, task, scope)):
            return view
        reason = stalled.get('reason', '连续无进展')
        view['continuation_hint'] = f'Stalled：{reason}。说明阻因、责任方和恢复条件；无新证据不空转，续接不授予权限。'
    return view


def _handoff_git(snapshot: dict[str, Any], git: Any) -> dict[str, Any] | None:
    if not (workspace := snapshot.get('workspace')):
        return None
    try:
        path = git.bound_worktree(workspace, None)
        keys = cast(str, git.run_git(path, 'config', '--null', '--name-only', '--list', local_only=True)).split('\0')
        # `status` can call an external clean/process filter while comparing dirty paths.
        drivers = {key.rsplit('.', 1)[0] for key in keys if key.startswith('filter.')
                   and key.rsplit('.', 1)[-1] in ('clean', 'process', 'required')}
        if any('=' in driver or '\ufffd' in driver or not driver.isprintable() for driver in drivers):
            return {'status': 'unavailable'}
        config = tuple(flag for driver in sorted(drivers) for override in ('clean=', 'process=', 'required=false')
                       for flag in ('-c', f'{driver}.{override}'))
        rows = cast(str, git.run_git(path, 'status', '--branch', '--porcelain=v2', '--untracked-files=normal',
                                     '--ignore-submodules=all', '-z', local_only=True, config=config)).split('\0')
    except (git.WorkspaceError, KeyError, OSError, TypeError, ValueError):
        return {'status': 'unavailable'}
    head = next((row.removeprefix('# branch.oid ') for row in rows if row.startswith('# branch.oid ')), '')
    branch = next((row.removeprefix('# branch.head ') for row in rows if row.startswith('# branch.head ')), '')
    if not re.fullmatch(r'(?:[a-f0-9]{40}|[a-f0-9]{64})', head):
        return {'status': 'unavailable'}
    dirty = any(row and not row.startswith('# ') for row in rows)
    result: dict[str, Any] = {'head_sha': head, 'status': 'dirty' if dirty else 'clean'}
    if branch == '(detached)' or re.fullmatch(r'[A-Za-z0-9_./-]{1,255}', branch):
        result['branch'] = None if branch == '(detached)' else branch
    return result


def _handoff_pr(snapshot: dict[str, Any]) -> dict[str, str] | None:
    # Only verified publisher output, never model-written Checkout metadata.
    publishers = {'evolis_github_draft', 'evolis_development_publish', 'evolis_development_update_pr',
                  'evolis_development_collaborate', 'evolis_review_promote'}
    url_pattern = r'https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/[1-9][0-9]*'
    rows: list[dict[str, Any]] = snapshot['decisions']
    for row in reversed(rows):
        if (row['kind'] != 'task_tool_finished' or row.get('tool_name') not in publishers
                or row.get('status') != 'ok' or row.get('late_after_stop') or row.get('late_after_takeover')):
            continue
        raw = row.get('result')
        if not isinstance(raw, dict):
            continue
        facts = cast('dict[str, Any]', raw)
        url, head = facts.get('pr_url'), facts.get('head_sha')
        if (isinstance(url, str) and re.fullmatch(url_pattern, url)
                and isinstance(head, str) and re.fullmatch(r'[a-f0-9]{40}', head)):
            return {'url': url, 'head_sha': head, 'source': 'committed_receipt'}
    return None


def _handoff_stalled(snapshot: dict[str, Any], task: str, scope: dict[str, Any]) -> dict[str, Any] | None:
    recovery = import_module('.continuation_recovery', __package__)

    if snapshot['task_states'][task] not in ('P', 'R'):
        return None
    decisions: list[dict[str, Any]] = snapshot['decisions']
    if receipt := stalled_receipt(decisions, task, scope):
        revision, event = receipt
        alert: dict[str, Any] = event.get('stalled_alert') or {}
        turns, reason = alert.get('consecutive_idle_turns'), alert.get('reason')
        result: dict[str, Any] = {}
        if type(turns) is int and turns > 0:
            result['consecutive_idle_turns'] = turns
        if reason in ('heat_approval_not_requested', 'host_approval_timeout', 'ci_not_triggered',
                      'automation_budget_exhausted', 'work_budget_exhausted', recovery.HOST_APPROVAL):
            result['reason'] = reason
        if result:
            return {'revision': revision, **result}
    if suspended := recovery.exhausted_model_retry(snapshot, {'task_name': task, **scope}):
        return {'reason': 'model_retry_exhausted', 'revision': decisions.index(suspended) + 1}
    if cause := current_ci_blocker(snapshot, task):
        return {'reason': cause}
    return None


def _handoff_approval(snapshot: dict[str, Any], task: str, state: str,
                      claim: dict[str, Any], rules: HandoffRules) -> str | None:
    binding: dict[str, Any] = snapshot['control'].get('binding') or {}
    if (claim_id := claim.get('claim_id')) and claim.get('binding_id') == binding.get('binding_id'):
        if state == 'B' and (wait := rules.active_block(snapshot, task, claim_id, binding['binding_id'])):
            if wait['kind'] in ('clarify_wait', 'interaction_wait'):
                return 'native_wait_not_transferred'
            if rules.blocked_form(snapshot, wait):
                return 'native_approval_not_transferred'
        if state == 'R' and rules.pending_approval(snapshot, task, claim_id):
            return 'fresh_native_approval_required'
    elif state == 'B':
        prior = latest_handoff(snapshot)
        if prior.get('task') == {'name': task, 'state': state}:
            return prior.get('pending_approval')
    return None


def handoff_context(snapshot: dict[str, Any], rules: HandoffRules) -> dict[str, Any]:
    """Allowlisted facts at the source revision, never authority or arbitrary journal data."""
    states: dict[str, str] = snapshot['task_states']
    nodes: list[dict[str, Any]] = snapshot['definition']['tasks']
    task = next((node['id'] for node in nodes if states[node['id']] not in ('C', 'S')), None)
    control: dict[str, Any] = snapshot['control']
    binding: dict[str, Any] = control.get('binding') or {}
    claims: dict[str, dict[str, Any]] = control['claims']
    result: dict[str, Any] = {'source_revision': snapshot['revision'], 'workflow_name': snapshot['definition']['id']}
    if task is not None:
        claim = claims.get(task) or {}
        state = states[task]
        result['task'] = {'name': task, 'state': state}
        if approval := _handoff_approval(snapshot, task, state, claim, rules):
            result['pending_approval'] = approval
        if stalled := _handoff_stalled(snapshot, task, {'binding_id': binding.get('binding_id'),
                                                       'claim_id': claim.get('claim_id'),
                                                       'stop_revision': control.get('stop_revision')}):
            result['stalled'] = stalled
        awaiting: dict[str, Any] = control.get('await') or {}
        operation_id = awaiting.get('operation_id')
        if state == 'Q' and isinstance(operation_id, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,64}', operation_id):
            readback = cast('dict[str, Any]', RunStore.operation_receipt(  # pyright: ignore[reportUnknownMemberType]
                snapshot, operation_id))
            result['await_readback'] = {'operation_id': operation_id, 'outcome': readback['outcome'],
                                        'redispatch_allowed': False}
    if git := _handoff_git(snapshot, rules.workspace):
        result['git'] = git
    if pr := _handoff_pr(snapshot):
        result['pr'] = pr
    return result


def takeover_scope(snapshot: dict[str, Any], session_id: str) -> tuple[dict[str, Any], dict[str, int] | None]:
    state = terminal_state(snapshot)
    if state == 'cancelled':
        raise ControlDenied('A cancelled Run cannot be taken over.')
    control: dict[str, Any] = snapshot.get('control') or {}
    old: dict[str, Any] = control.get('binding') or {}
    rows: list[dict[str, Any]] = snapshot['decisions']
    last = rows[-1] if rows else {}
    released = (last.get('recoverable_claims') if not old and last.get('kind') == 'logout'
                and control.get('execution_allowed') is False else None)
    if released is None and (control.get('execution_allowed') is not True or not old.get('binding_id')):
        raise ControlDenied('Run is stopped or unbound; takeover does not grant execution permission.')
    if state:
        raise ControlDenied('A terminal Run cannot be taken over.')
    if old.get('session_id') == session_id:
        raise ControlDenied('Use reconnect for the current main Session.')
    awaiting: dict[str, Any] = control.get('await') or {}
    waiting = awaiting.get('operation_id')
    if waiting and any(row['kind'] == 'external_operation_started' and row.get('operation_id') == waiting
                       and snapshot['task_states'].get(row.get('task_name')) == 'Q' for row in rows):
        raise ControlDenied('A waiting provider operation cannot transfer to another Session; '
                            'reconnect the original Session.')
    return old, released


def previous_binding(snapshot: dict[str, Any], old: dict[str, Any]) -> tuple[str | None, str | None]:
    if old:
        return old.get('binding_id'), old.get('session_id')
    rows: list[dict[str, Any]] = snapshot['decisions']
    if not rows:
        return None, None
    binding_id = rows[-1].get('binding_id')
    initial: dict[str, Any] = snapshot.get('initial_binding') or {}
    matching = next((row for row in reversed(rows) if row['kind'] == 'run_takeover'
                     and row.get('binding_id') == binding_id), initial)
    return binding_id, matching.get('session_id') if matching.get('binding_id') == binding_id else None


def transfer_control(snapshot: dict[str, Any], old: dict[str, Any], binding: dict[str, Any],
                      released: dict[str, int] | None, rules: HandoffRules) -> dict[str, Any]:
    control: dict[str, Any] = snapshot['control']
    states: dict[str, str] = snapshot['task_states']
    claims: dict[str, dict[str, Any]] = control['claims']
    new_claims = {task: {'claim_id': uuid4().hex, 'binding_id': binding['binding_id']}
                  for task, state in states.items() if state == 'R'}
    # Transfer ordinary blockers, not native forms tied to the old claim.
    ordinary = dict(released or {})
    for task, claim in claims.items():
        if states[task] == 'B' and claim.get('binding_id') == old['binding_id']:
            wait = rules.active_block(snapshot, task, claim['claim_id'], old['binding_id'])
            if wait and rules.ordinary_block(snapshot, wait):
                ordinary[task] = snapshot['decisions'].index(wait) + 1
    for task, revision in ordinary.items():
        new_claims[task] = {'claim_id': uuid4().hex, 'binding_id': binding['binding_id'],
                            'inherited_block_revision': revision}
    updated = {**control, 'claims': new_claims, 'delegations': {}, 'binding': binding}
    if released is not None:
        updated['execution_allowed'] = True
    updated.pop('session_ended', None)
    if waiting := updated.get('await'):
        updated['await'] = {'operation_id': waiting['operation_id']}
    return updated
