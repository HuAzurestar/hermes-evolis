"""Explicitly move one independent car ahead of an expired tail. Never reserve a slot."""

import json
from dataclasses import asdict, replace

from evolis.connectors.git.workspace import EVOLIS_REPO
from evolis.core.run_store import RunStore
from evolis.storage.train_queue import QueueChanged
from evolis.workflows.merge_train.planning import risk
from evolis.workflows.merge_train.queue import plan_queue

from . import admission, intake
from .graph import HEAT, PROMOTE, assembly, project

__all__ = ['select_first']


def _history(view, queue, edit, record):
    front = view['dispatch']
    prior = edit.previous_tail_operation_id
    if (view.get('previous_tail_operation_id') != prior or not front or front['phase'] != 'completed'
            or queue.state.paused or queue.deferred or edit.expected_target_epoch != view['epoch']
            or edit.expected_queue_revision != queue.revision
            or front['queue_revision'] != edit.expected_queue_revision or front['smoke']['status'] != 'passed'
            or not front['smoke'].get('merge_sha') or not front.get('promotion_run_id')):
        raise QueueChanged('stale_first_choice')
    saved = (record or {}).get('selection', {})
    tail = saved.get('tail', {})
    if (saved.get('operation_id') != prior or saved.get('target') != 'develop'
            or any(tail.get(k) != front[k] for k in ('pack_id', 'promotion_run_id', 'base_sha'))
            or saved.get('base_sha') != front['base_sha'] or saved['queue_revision'] + 1 != front['queue_revision']):
        raise QueueChanged('unverified_retired_tail')
    fence = [saved['queue_revision'], view['epoch'] - 1, view['board'].get('last_edit', 0)]
    if tail.get('fence') != fence:
        raise QueueChanged('changed_tail_fence')
    return saved


def _candidate(queue, nodes, edit, saved):
    sources = {n.run_id: n for n in queue.state.nodes if not n.placeholder}
    rows = project(nodes, sources, None, paused=False)
    key = edit.source_run_id
    row = next((n for n in rows if n['node_id'] == edit.node_id), None)
    if (not row or row['workflow_id'] != PROMOTE or row['generation'] != edit.generation
            or row['source_run_id'] != key or not row['eligibility']['eligible'] or row['lifecycle'] != 'ready'):
        raise QueueChanged('ineligible_first_choice')
    groups = assembly(rows, sources, {'paused': False}, None, queue.state.max_pack_size)
    cars = [car for group in groups for car in group['cars']]
    frozen = saved['ordered_source_run_ids']
    prefix = [*frozen, key]
    if (not frozen or key in frozen or cars[:len(frozen)] != saved['cars']
            or [car['source_run_id'] for car in cars[:len(prefix)]] != prefix
            or queue.plan.ready[:len(prefix)] != tuple(prefix)):
        raise QueueChanged('changed_tail_order')
    candidate = sources[key]
    for other in frozen:
        overlap = risk(candidate.pinned_car(), sources[other].pinned_car())
        if overlap.overlapping_ranges or overlap.explicit_dependency:
            raise QueueChanged('dependent_first_choice')
    return candidate


def _move(queue, nodes, edit, candidate):
    # Keep priorities and every hard edge. Only a tie that really resolves to a singleton is safe.
    node = next(n for n in nodes if n['node_id'] == edit.node_id)
    nodes.remove(node)
    nodes.insert(0, {**node, 'generation': node['generation'] + 1, 'no_pack': True})
    remaining = tuple(n for n in queue.state.nodes if n.run_id != candidate.run_id)
    state = replace(queue.state, nodes=(replace(candidate, no_pack=True), *remaining))
    plan = plan_queue(state.nodes, max_pack_size=state.max_pack_size)
    return replace(queue, state=state, plan=plan)


def select_first(root, snapshot, nodes, edit, previous) -> str:
    """Validate both actual planners before the atomic board + queue compare-and-swap."""
    view, queue = snapshot
    try:
        saved = _history(view, queue, edit, previous)
        candidate = _candidate(queue, nodes, edit, saved)
        updated = _move(queue, nodes, edit, candidate)
        admission.require_single(root, nodes, updated, candidate.run_id)
        heat = next(n for n in nodes if n['workflow_id'] == HEAT and n['run_id'] == candidate.run_id)
        source = RunStore(root).read(candidate.run_id)
        proof = intake.delivery(source, heat)
        event = next(d for d in source['decisions'] if d.get('call_id') == proof['delivery_call_id']
                     and d.get('kind') == 'task_tool_finished')
        car = candidate.pinned_car()
        policy = event['result']['policy']
        if (event['result']['merge_sha'] != car.head or policy['base_branch'] != car.branch
                or policy['repository'] != EVOLIS_REPO):
            raise QueueChanged('changed_source_pin')
        return json.dumps(asdict(updated.state), allow_nan=False)
    except (AttributeError, KeyError, OSError, StopIteration, TypeError, ValueError) as exc:
        raise QueueChanged('unverified_first_choice') from exc
