"""Read-only first-batch comparison. Never grant admission or replace a frozen tail."""

from evolis.storage.train_queue import QueueChanged

from .graph import PROMOTE
from .tail import next_batch

__all__ = ['compare_first']


def _difference(rows, sources, preview, queue):
    promotions = {row['source_run_id']: row for row in rows if row['workflow_id'] == PROMOTE}
    if any(key not in promotions for key in queue):
        return 'unlinked_source', 'review_bindings'
    if any(promotions[key]['eligibility']['blocked_by'] for key in queue):
        return 'waiting_for_landing', 'wait_for_landing'
    if any(not promotions[key]['eligibility']['eligible'] for key in queue):
        return 'ineligible_source', 'review_dependencies'
    if not queue or not preview:
        return 'missing_batch', 'review_dependencies'
    return _policy(promotions, sources, preview, queue)


def _policy(promotions, sources, preview, queue):
    if preview[0] != queue[0] or set(preview) == set(queue):
        return 'different_order', 'review_priorities'
    if any(promotions[key]['no_pack'] != sources[key].no_pack for key in set(queue) | set(preview)):
        return 'different_no_pack', 'review_no_pack'
    return 'different_members', 'review_batch_rules'


def compare_first(state, fleet, groups, rows, sources):
    """Use intake's front pin and deferred overlay, not the occupied Fleet prefix."""
    preview = [c['source_run_id'] for c in groups[0]['cars']] if groups else []
    heads = {'preview_source_run_ids': preview, 'queue_source_run_ids': None}
    if state['tail_holder']:
        return dict(heads, status='unavailable', reason='tail_reserved', suggested_action='inspect_tail')
    if fleet.state.paused:
        return dict(heads, status='unavailable', reason='paused', suggested_action='inspect_pause')
    try:
        plan, _, _, _ = next_batch(state, fleet, {})
    except QueueChanged:
        return dict(heads, status='unavailable', reason='unverified_front', suggested_action='refresh_front')
    queue = list(plan.batches[0]) if plan.batches else []
    heads['queue_source_run_ids'] = queue
    if preview == queue:
        return dict(heads, status='aligned' if queue else 'empty', reason=None, suggested_action=None)
    reason, action = _difference(rows, sources, preview, queue)
    return dict(heads, status='conflict', reason=reason, suggested_action=action)
