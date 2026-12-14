"""Pure projection of one frozen next batch behind a bound promotion."""

from dataclasses import replace

from pydantic import TypeAdapter

from ..storage.train_queue import QueueChanged  # noqa: TID252 - relocatable Hermes payload
from ..workflows.merge_train.queue import RunNode, plan_queue  # noqa: TID252 - relocatable Hermes payload

__all__ = ['next_batch']

_NODE = TypeAdapter(RunNode)


def _front(queue, active):
    front = tuple(s['run_id'] for s in active['sources'])
    if (active['phase'] != 'pending_promotion' or not active.get('promotion_run_id')
            or not active.get('base_sha') or active['target'] != 'develop'
            or active['queue_revision'] != queue.revision or not front
            or queue.plan.ready[:len(front)] != front):
        raise QueueChanged('unverified_front')
    nodes = {node.run_id: node for node in queue.state.nodes}
    for source in active['sources']:
        pin = nodes[source['run_id']].pinned_car()
        if (source.get('branch'), source.get('head_sha'), source.get('tag')) != (pin.branch, pin.head, pin.fixed_tag):
            raise QueueChanged('changed_front_pin')
    return {'source_run_ids': front, 'promotion_run_id': active['promotion_run_id']}


def _overlay(nodes, incoming, deferred):
    by_id = {node.run_id: node for node in nodes}
    for key in deferred:
        if key not in incoming or key not in by_id:
            raise QueueChanged('missing_admission')
        node = _NODE.validate_python(incoming[key])
        old = by_id[key]
        if (old.placeholder or old.status != 'pending' or old.car not in (None, node.car)
                or node != replace(old, status='completed', car=node.car)):
            raise QueueChanged('changed_admission')
        by_id[key] = node
    return by_id


def next_batch(state, queue, saved):
    """Keep the original inbox cut for retries. A reserved parent is not a landed parent."""
    active = state['dispatch']
    nodes = queue.state.nodes
    if not active or active['phase'] in {'completed', 'released'}:
        if queue.deferred or saved.get('tail'):
            raise QueueChanged('stale_front')
        return queue.plan, {n.run_id: n for n in nodes if not n.placeholder}, None, {}
    slot = _front(queue, active)
    deferred = saved.get('tail', {}).get('deferred', list(queue.deferred))
    index = _overlay(nodes, state['inbox']['cars'], deferred)
    pending = [replace(n, status='pending') if k in slot['source_run_ids'] else n for k, n in index.items()]
    plan = plan_queue(pending, max_pack_size=queue.state.max_pack_size)
    tail = dict(fence=state['tail_fence'], pack_id=active['pack_id'], promotion_run_id=slot['promotion_run_id'],
                base_sha=active['base_sha'], deferred=deferred)
    if saved and saved.get('tail') != tail:
        raise QueueChanged('changed_front')
    return plan, {k: n for k, n in index.items() if not n.placeholder}, slot, {'tail': tail}
