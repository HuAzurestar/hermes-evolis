"""Apply typed operator requests through the established Run action handlers."""

from evolis.adapters.hermes.clarify_wake import wake_diagnostics
from evolis.contracts.dashboard_mutations import (
    CancelRunRequest,
    RecoverInteractionRequest,
    RunActionOptions,
    RunMutationReceipt,
)
from evolis.core.continuation import pending_clarify_wake
from evolis.core.interaction import expired_approval_recoverable
from evolis.core.run_events import read_observations
from evolis.core.run_store import RunConflictError
from evolis.core.session_binding import terminal_state
from evolis.surfaces.dashboard.dashboard_cancel import submit_cancel
from evolis.surfaces.dashboard.dashboard_clarify import StaleClarify, pending_clarify
from evolis.surfaces.dashboard.dashboard_interaction import submit_recovery
from evolis.surfaces.dashboard.dashboard_ready import submit_retry
from evolis.surfaces.dashboard.dashboard_wake import request_retry, schedule_detached_retry
from evolis.workflows.development.landing import ready_wait

__all__ = ['cancel', 'options', 'recover', 'retry_ready', 'wake', 'pause', 'resume']


def options(views, run_id, _params) -> RunActionOptions:
    snapshot = views.queries.run_snapshot(run_id)
    revision = snapshot['revision']
    if not views.integrations_enabled or terminal_state(snapshot):
        return RunActionOptions(expected_revision=revision, cancel=False, wake=False, retry_ready=False, recovery=None)
    observed = read_observations(views.queries.store, snapshot)
    offer = pending_clarify_wake(snapshot, observed)
    wake_eligible = bool(offer and wake_diagnostics(snapshot, observed, offer=offer)['retry_eligible'])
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
