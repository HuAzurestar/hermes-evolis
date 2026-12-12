"""Apply typed operator requests through the established Run action handlers."""

from contextlib import contextmanager
from typing import Any

from evolis.adapters.hermes.clarify_wake import wake_diagnostics
from evolis.adapters.hermes.gateway_bridge import GatewayBridge, GatewayBridgeError
from evolis.contracts.dashboard_mutations import (
    CancelRunRequest,
    RecoverInteractionRequest,
    RunActionOptions,
    RunMutationReceipt,
)
from evolis.core import work_budget
from evolis.core.continuation import pending_clarify_wake
from evolis.core.interaction import expired_approval_recoverable
from evolis.core.run_events import read_observations
from evolis.core.run_store import RunConflictError
from evolis.core.session_binding import SessionBinding, terminal_state
from evolis.surfaces.dashboard.dashboard_cancel import submit_cancel
from evolis.surfaces.dashboard.dashboard_clarify import StaleClarify, pending_clarify
from evolis.surfaces.dashboard.dashboard_interaction import submit_recovery
from evolis.surfaces.dashboard.dashboard_ready import submit_retry
from evolis.surfaces.dashboard.dashboard_wake import request_retry, schedule_detached_retry
from evolis.workflows.development.landing import ready_wait

__all__ = ['cancel', 'options', 'recover', 'retry_ready', 'wake', 'pause', 'resume', 'handoff', 'budget_reset',
           'approval_pending', 'approval_respond', 'host_approval_action', 'gateway_handoff']


def options(views, run_id, _params) -> RunActionOptions:
    snapshot = views.queries.run_snapshot(run_id)
    revision = snapshot['revision']
    if not views.integrations_enabled or terminal_state(snapshot):
        return RunActionOptions(expected_revision=revision, cancel=False, wake=False, retry_ready=False, recovery=None)
    observed = read_observations(views.queries.store, snapshot)
    offer = pending_clarify_wake(snapshot, observed)
    wake_eligible = bool(offer and wake_diagnostics(snapshot, observed, offer=offer)['pending'])
    waiting, request = ready_wait(snapshot)
    pending = pending_clarify(snapshot)
    recovery = None
    if pending and pending[0]['kind'] == 'interaction_wait' and expired_approval_recoverable(snapshot, pending[0]):
        recovery = RecoverInteractionRequest(expected_revision=revision, claim_id=pending[0]['claim_id'],
                                             interaction_id=pending[0]['interaction_id'])
    return RunActionOptions(expected_revision=revision, cancel=True, wake=wake_eligible,
                            retry_ready=bool(waiting and not request), recovery=recovery,
                            pause=_can_set_execution(snapshot, False), resume=_can_set_execution(snapshot, True))


def _can_set_execution(snapshot, allowed):
    control = snapshot.get('control') or {}
    if not control.get('binding') or terminal_state(snapshot):
        return False
    if not allowed:
        return control.get('execution_allowed') is True
    fence = control.get('stop_revision')
    rows = snapshot['decisions']
    return (control.get('execution_allowed') is False and type(fence) is int and 0 < fence <= len(rows)
            and rows[fence - 1]['kind'] == 'run_stop' and not any(row['kind'] == 'run_resume' for row in rows[fence:]))


def _set_execution(views, run_id, revision, allowed):
    if not _can_set_execution(views.queries.run_snapshot(run_id), allowed):
        raise RunConflictError('Execution control is not available for this Run.')
    return _receipt(run_id, views.queries.store.set_execution(run_id, allowed=allowed, expected_revision=revision))


def pause(views, _dashboard, params, payload):
    return _set_execution(views, params['run_id'], payload.expected_revision, False)


def resume(views, _dashboard, params, payload):
    return _set_execution(views, params['run_id'], payload.expected_revision, True)


def _require_integrations(views):
    if not views.integrations_enabled:
        raise RunConflictError('Execution control is not available on this Dashboard.')


def handoff(views, _dashboard, params, payload):
    """Operator action; the HTTP route must enforce its normal authorization and CSRF checks."""
    _require_integrations(views)
    return gateway_handoff(views.queries.root, params['run_id'], payload.session_id,
                           expected_revision=payload.expected_revision, source='dashboard')


def gateway_handoff(profile_root, run_id, session_id, *, expected_revision, source='local_cli'):
    service = SessionBinding(profile_root)
    bridge = GatewayBridge(profile_root)
    if session_id is None:
        before = service.store.read(run_id)
        if before['revision'] != expected_revision or terminal_state(before):
            raise RunConflictError('No nonterminal Run at the requested revision.')
        created = bridge.create_handoff_session(run_id=run_id, revision=expected_revision)
        target_session = created.get('session_id')
        if created.get('status') != 'ready' or not isinstance(target_session, str):
            raise RunConflictError(f"Managed Gateway Session was not confirmed: {created.get('reason')}.")
        session_id = target_session
    info = bridge.session_info(session_id)
    if info.get('status') != 'ready':
        raise RunConflictError(f"Target Gateway Session is not verified: {info.get('reason')}.")
    receipt = service.handoff(run_id, session_id, expected_revision=expected_revision, source=source)
    current = service.store.read(run_id)
    binding = current['control'].get('binding') or {}
    if (current['revision'] != receipt['revision'] or binding.get('session_id') != session_id
            or binding.get('binding_epoch') != receipt['binding_epoch']):
        return {**receipt, 'delivery_status': 'superseded'}
    # Notification grants no authority; the recipient must revalidate the live binding to reconnect.
    delivery = bridge.submit_handoff(session_id, run_id=run_id, binding_epoch=receipt['binding_epoch'])
    return {**receipt, 'delivery_status': delivery['status'], 'delivery_reason': delivery['reason']}


def budget_reset(views, _dashboard, params, payload):
    _require_integrations(views)
    run_id = params['run_id']
    committed = work_budget.reset_budget(views.queries.store, run_id, expected_revision=payload.expected_revision)
    return _receipt(run_id, committed)


def host_approval_action(store, profile_root, run_id, *, expected_revision, response=None) -> dict[str, Any]:
    """Resolve one offered approval as a local operator, fenced to the current binding."""
    def current_session():
        snapshot = store.read(run_id)
        control = snapshot['control']
        session_id = (control.get('binding') or {}).get('session_id')
        if (type(expected_revision) is not int or snapshot['revision'] != expected_revision or not session_id
                or control.get('execution_allowed') is not True or control.get('session_ended')
                or terminal_state(snapshot)):
            raise RunConflictError('No current execution binding at that revision.')
        return session_id

    session_id = current_session()
    if response is None:
        return GatewayBridge(profile_root).pending_approvals(session_id)

    @contextmanager
    def mutation_fence():
        with store.binding_lock():
            try:
                if current_session() != session_id:
                    raise RunConflictError('Gateway approval binding changed before submission.')
            except RunConflictError as exc:
                raise GatewayBridgeError('refused', 'binding_superseded') from exc
            yield

    bridge = GatewayBridge(profile_root, approval_fence=mutation_fence)
    return bridge.respond_approval(session_id, **response)


def approval_pending(views, _dashboard, params, payload):
    _require_integrations(views)
    result = host_approval_action(views.queries.store, views.queries.root, params['run_id'],
                                  expected_revision=payload.expected_revision)
    if result['status'] != 'ready':
        return dict(status='unavailable', approvals=[])
    offers = []
    for row in result['approvals'][:16]:
        if choices := [choice for choice in row['choices'] if choice in ('once', 'deny')]:
            offers.append({**row, 'choices': choices})
    return dict(status='ready', approvals=offers)


def approval_respond(views, _dashboard, params, payload):
    _require_integrations(views)
    response = {'request_id': payload.request_id, 'authority_epoch': payload.authority_epoch,
                'instance_id': payload.instance_id, 'choice': payload.choice}
    result = host_approval_action(views.queries.store, views.queries.root, params['run_id'],
                                  expected_revision=payload.expected_revision, response=response)
    return dict(status={'resolved': 'resolved', 'uncertain': 'unconfirmed'}.get(result['status'], 'refused'))


def _fields(run_id, payload):
    return {'run_id': [run_id], 'revision': [str(payload.expected_revision)]}


def _receipt(run_id, committed):
    return RunMutationReceipt(run_id=run_id, revision=committed['revision'])


def cancel(views, _dashboard, params, payload: CancelRunRequest) -> RunMutationReceipt:
    run_id = params['run_id']
    fields = {**_fields(run_id, payload), 'confirm': [payload.confirm], 'reason': [payload.reason]}
    if payload.prune_worktree:
        fields['prune_worktree'] = ['yes']
    committed = submit_cancel(views.queries.root, run_id, fields)
    return _receipt(run_id, committed)


def wake(views, _dashboard, params, payload) -> RunMutationReceipt:
    run_id = params['run_id']
    committed = request_retry(views.queries.store, run_id, _fields(run_id, payload))
    schedule_detached_retry(views.queries.root, committed)
    return _receipt(run_id, committed)


def retry_ready(views, _dashboard, params, payload) -> RunMutationReceipt:
    run_id = params['run_id']
    return _receipt(run_id, submit_retry(views.queries.store, run_id, _fields(run_id, payload)))


def recover(views, _dashboard, params, payload: RecoverInteractionRequest) -> RunMutationReceipt:
    run_id = params['run_id']
    fields = {**_fields(run_id, payload), 'claim_id': [payload.claim_id], 'interaction_id': [payload.interaction_id]}
    try:
        committed = submit_recovery(views.queries.store, run_id, fields)
    except StaleClarify as exc:
        raise RunConflictError('Interaction is no longer recoverable.') from exc
    return _receipt(run_id, committed)
