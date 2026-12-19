"""Observe external wake receipts without authorizing a send or changing a Run."""

import logging
from datetime import datetime, timezone
from functools import lru_cache

from ...core import run_events  # noqa: TID252 - relocatable Hermes payload
from ...core.continuation_external import pending_release  # noqa: TID252 - relocatable Hermes payload

__all__ = ['current_release', 'local_wake_outcome', 'observe_receipts']

_LOG = logging.getLogger(__name__)


def current_release(snapshot: dict, task: str) -> dict | None:
    """Use the same start, finish and post-finish tool readback as list/detail."""
    result = pending_release(snapshot, task)
    return snapshot['decisions'][result.revision - 1] if result else None


def local_wake_outcome(store, snapshot, delivery_id, receipt):
    if receipt.get('status') == 'scheduled' and receipt.get('reason') == 'gateway_admitted':
        return True, 'gateway_admitted'
    # A lost transport response can race a real consumer. Require its original
    # completion, owner and revision, not just a matching delivery identifier.
    current = store.read(snapshot['run_id'])
    completion = next(((pos, row) for pos, row in enumerate(snapshot['decisions'], 1)
                       if row.get('delivery_id') == delivery_id and row['kind'] in (
                           'external_operation_finished', 'await_operation')), None)
    if completion:
        revision, finish = completion
        for event in run_events.read_observations(store, current):
            if (event['kind'] == 'delivery_consumed' and event['revision'] >= revision
                    and all(event.get(k) == finish.get(k) for k in ('delivery_id', 'binding_id', 'task_name'))):
                return True, None
    return False, receipt.get('reason', 'cli_resume_refused')


@lru_cache(maxsize=512)
def _warn(run_id: str, revision: int, reason: str) -> None:
    _LOG.warning('%s: run=%s completion_revision=%s; check Gateway consumption and Run readback',
                 reason, run_id, revision)


def _overdue(timestamp: str, grace: float) -> bool:
    try:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(timestamp)
        return age.total_seconds() >= grace
    except (TypeError, ValueError, OverflowError):
        return False


def observe_receipts(snapshot: dict, finish: dict, events: list, grace: float) -> None:
    """A stale receipt must not silence the warning or trigger a second sender."""
    result = pending_release(snapshot, finish['task_name'])
    if not result or result.delivery_id != finish['delivery_id']:
        return
    accepted = None
    for event in events:
        if event.get('delivery_id') != result.delivery_id or event['kind'] not in (
                'delivery_accepted', 'delivery_consumed'):
            continue
        if (event['revision'] < result.revision or event['binding_id'] != result.binding_id
                or event['task_name'] != result.task):
            _warn(result.run_id, result.revision, 'external_wake_receipt_mismatch')
        elif event['kind'] == 'delivery_consumed':
            return
        else:
            accepted = event['observed_at']
    if accepted and _overdue(accepted, grace):
        _warn(result.run_id, result.revision, 'external_result_unconsumed')
