"""A single assembly is a handoff to verification, never a test verdict."""

from dataclasses import asdict

from ..core.workflow import read_workflow_definition  # noqa: TID252 - relocatable Hermes payload
from ..storage.train_queue import QueueChanged  # noqa: TID252 - relocatable Hermes payload
from .graph import PROMOTE, digest

__all__ = ['PENDING', 'policy', 'seal', 'require']

PENDING = 'assembled_pending_verification'
_CHAIN = (
    ('prepare-promote', (), ('evolis_prepare_promote',), ('evolis.release_prepare_promote',)),
    ('verify-promote', ('prepare-promote',), ('evolis_verify_promote',), ('evolis.release_verify_promote',)),
    ('review', ('verify-promote',), ('evolis_review_promote', 'evolis_multica_review_await'),
     ('evolis.release_review',)),
    ('land-promote', ('review',), ('evolis_land_promote',), ('evolis.release_land_promote',)),
)
_PINS = ('pack_id', 'target', 'queue_revision', 'sources', 'base_sha', 'head_sha', 'tree_sha', 'version')


def _requires_receipt(node):
    success = dict(node.task.checkout).get('success')
    return success and ('call_id', 'string') in success.metadata and not success.methods


def policy(root):
    try:
        flow = read_workflow_definition(root, PROMOTE)
    except (ValueError, OSError) as exc:
        raise QueueChanged('promotion_verification_unavailable') from exc
    chain = tuple((n.id, n.rely, n.task.tools, n.task.acceptance) for n in flow.tasks)
    if flow.workspace != 'git' or chain != _CHAIN or not all(_requires_receipt(n) for n in flow.tasks):
        raise QueueChanged('promotion_verification_unavailable')
    return digest(asdict(flow))


def seal(row, workflow):
    pins = {k: row[k] for k in _PINS}
    return dict(stage=PENDING, workflow_digest=workflow, assembly_digest=digest(['single.v1', workflow, pins]))


def require(row, workflow):
    foreign = ('pack_checkout', 'pack_run_id', 'manifest_digest', 'selection_digest', 'gate', 'operation_id')
    if (row.get('target') != 'develop' or len(row['sources']) != 1 or row.get('ejected') != []
            or row.get('ejection_reasons') or any(k in row for k in foreign)
            or not all(row.get(k) for k in _PINS) or row.get('single') != seal(row, workflow)):
        raise QueueChanged('fresh_single_assembly_required')
    return row['single']
