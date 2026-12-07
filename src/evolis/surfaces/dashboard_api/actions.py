"""Dashboard v1 mutation adapters for already-authorized, Profile-scoped requests.

Transport maps ValueError to 400, FileNotFoundError to 404, RunConflictError
(including StaleInteraction and RestartInProgress) to 409, and
RestartUnavailable to 503. Never expose the underlying exception text.
"""

from evolis.contracts.dashboard import ActionReceipt, ApprovalAnswer, InputAnswer, RestartReceipt, RestartRequest
from evolis.core.interaction import StaleInteraction, resolve_interaction
from evolis.core.run_store import RunConflictError
from evolis.surfaces.dashboard.dashboard_clarify import approval_expired, pending_clarify
from evolis.surfaces.dashboard.dashboard_runs import RunViews
from evolis.surfaces.dashboard.dashboard_wake import schedule_detached_retry
from evolis.workflows.development.builtin_pipeline import APPROVE, DECLINE
from evolis.workflows.release_promote.release_promotion import APPROVE_PUBLISH, DECLINE_PUBLISH

__all__ = ['RestartInProgress', 'RestartUnavailable', 'answer', 'approval_choice', 'restart']


class RestartInProgress(RunConflictError):
    """The local supervisor already has a restart in progress for this Profile."""


class RestartUnavailable(OSError):
    """No trusted local supervisor can accept the restart."""


def _input_values(questions, supplied):
    if supplied.keys() - {str(index) for index in range(len(questions))}:
        raise ValueError('Unknown question index.')
    answers = []
    for index, question in enumerate(questions):
        values = supplied.get(str(index))
        if question['kind'] == 'multi_select':
            answers.append(values or [])
        elif values is None:
            answers.append('')
        elif len(values) != 1 or not values[0]:
            raise ValueError('Expected one non-empty answer value.')
        else:
            answers.append(values[0])
    return answers


def approval_choice(questions, decision):
    choices = questions[0]['choices']
    allowed = (APPROVE, APPROVE_PUBLISH) if decision == 'approve' else (DECLINE, DECLINE_PUBLISH)
    matching = [choice for choice in choices if choice in allowed]
    if len(matching) != 1:
        raise StaleInteraction('No matching protected approval choice.')
    return matching[0]


def _answer_values(wait, payload):
    questions = wait['interaction_spec']['questions']
    if bool(wait.get('development_approval_call')) != isinstance(payload, ApprovalAnswer):
        raise StaleInteraction('Interaction kind changed.')
    if isinstance(payload, ApprovalAnswer):
        return [approval_choice(questions, payload.decision)]
    return _input_values(questions, payload.answers)


def answer(views: RunViews, run_id: str, interaction_id: str, payload: ApprovalAnswer | InputAnswer) -> ActionReceipt:
    """Translate wire answers, preserving the shared kernel's revision CAS and wake offer."""
    store = views.queries.store
    snapshot = store.read(run_id)
    if snapshot['revision'] != payload.expected_revision:
        raise StaleInteraction('Interaction revision changed.')
    pending = pending_clarify(snapshot)
    if not pending or pending[0]['kind'] != 'interaction_wait':
        raise StaleInteraction('Interaction is not open.')
    wait, candidate = pending
    if wait['interaction_spec']['mode'] != 'question':
        raise FileNotFoundError('Interaction is not available through this API.')
    if (wait['interaction_id'] != interaction_id or wait['claim_id'] != payload.claim_id
            or approval_expired(candidate)):
        raise StaleInteraction('Interaction changed or expired.')
    # Do not rebase on a newer revision. The kernel rechecks ownership, and
    # the writer lock checks this same revision before publishing the answer.
    committed = resolve_interaction(store, run_id, expected_revision=payload.expected_revision,
                                    claim_id=payload.claim_id, interaction_id=interaction_id,
                                    source='evolis_dashboard', answers=_answer_values(wait, payload))
    schedule_detached_retry(views.queries.root, committed)
    return ActionReceipt(run_id=run_id, revision=committed['revision'], interaction_id=interaction_id)


def restart(views: RunViews, payload: RestartRequest) -> RestartReceipt:
    """Hand off to a trusted local callback, never construct a process command.

    An integration may attach ``restart_supervisor(profile_root)`` to the
    scoped views. It must atomically accept or raise RestartInProgress or
    RestartUnavailable; normal return means accepted, not restarted.
    """
    if payload.component != 'daemon':
        raise ValueError('Only the daemon can be restarted.')
    supervisor = getattr(views, 'restart_supervisor', None)
    if not callable(supervisor):
        raise RestartUnavailable('No local restart supervisor is configured.')
    try:
        supervisor(views.queries.root)
    except OSError as exc:
        raise RestartUnavailable('The local restart supervisor could not be reached.') from exc
    return RestartReceipt(component='daemon', status='accepted')
