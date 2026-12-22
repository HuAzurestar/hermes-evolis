"""Bounded projections of committed dispatch state, never provider or approval lookups."""

from evolis.contracts.train_board import NativeDispatchReceipt
from evolis.storage.train_queue import QueueChanged
from evolis.train.graph import digest

__all__ = ['dispatch_receipt']


def _status(row, owner):
    phase = row['phase']
    if phase == 'pending_promotion':
        if owner:
            return 'promotion_bound', 'awaiting_promotion_outcome'
        return 'reserved', 'awaiting_promotion_binding'
    if phase == 'post_smoke_failed':
        return phase, phase
    if phase == 'released' and row.get('rollback'):
        return 'rollback_reconciled', None
    return phase, None


def dispatch_receipt(row, selection=None):
    if not row or 'pack_checkout' not in row:
        return None
    ids = [s['run_id'] for s in row['sources']]
    if (row['pack_checkout']['run_id'] != row['pack_run_id'] or row['pack_id'] != row['manifest_digest'][:32]
            or (selection is not None and (digest(selection) != row['selection_digest']
                                           or selection['ordered_source_run_ids'] != ids
                                           or selection['pack_run_id'] != row['pack_run_id']))):
        raise QueueChanged('dispatch_selection_changed')
    owner = row.get('promotion_run_id')
    status, reason = _status(row, owner)
    smoke = row.get('smoke') or {}
    rollback = row.get('rollback') or {}
    if status in {'completed', 'post_smoke_failed', 'rollback_reconciled'} and (
            not owner or not smoke.get('merge_sha') or smoke.get('fixed_tag') != row['version']
            or smoke.get('tree_sha') != row['tree_sha']
            or smoke.get('status') != ('passed' if status == 'completed' else 'failed')
            or (status == 'rollback_reconciled' and not rollback.get('merge_sha'))):
        raise QueueChanged('unverified_dispatch_outcome')
    public = ('operation_id', 'target', 'pack_id', 'pack_run_id', 'queue_revision', 'manifest_digest',
              'selection_digest', 'base_sha', 'head_sha', 'tree_sha', 'version')
    return NativeDispatchReceipt.model_validate(dict(
        **{k: row[k] for k in public}, promotion_run_id=owner, source_run_ids=ids, status=status, reason=reason,
        smoke_status=smoke.get('status'), merge_sha=smoke.get('merge_sha'),
        rollback_merge_sha=rollback.get('merge_sha'),
    )).model_dump()
