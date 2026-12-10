"""Separate DAG scheduling from the conflict-aware departure assembly plan."""

from collections.abc import Callable
from typing import Literal

from .fleet import QueueSnapshot
from .queue import RunNode, external_prerequisites

__all__ = ['Lifecycle', 'SourceState', 'assembly_view', 'dag_view']

SourceState = Literal['missing_run', 'running', 'awaiting_pin', 'failed', 'cancelled']
Lifecycle = SourceState | Literal['not_created', 'ready_to_board', 'waiting_for_predecessors',
                                  'landed', 'ejected', 'replaced']


def _lifecycle(node: RunNode, ready: set[str], source_state: Callable[[str], SourceState]) -> Lifecycle:
    if node.status == 'pending':
        return 'not_created' if node.placeholder else source_state(node.run_id)
    if node.status == 'completed':
        return 'ready_to_board' if node.run_id in ready else 'waiting_for_predecessors'
    return node.status


def dag_view(snapshot: QueueSnapshot, source_state: Callable[[str], SourceState]) -> dict:
    """Explain scheduling only; this projection never creates or starts a Run."""
    nodes = snapshot.state.nodes
    index = {node.run_id: node for node in nodes}
    ready = set(snapshot.plan.ready)
    lifecycle = {node.run_id: _lifecycle(node, ready, source_state) for node in nodes}
    downstream: dict[str, list[str]] = {run_id: [] for run_id in index}
    for node in nodes:
        if node.status != 'replaced':
            for parent in node.after:
                downstream[parent].append(node.run_id)
    # A downstream delivery that needs predecessor code can start on develop only
    # after its direct dependencies land. Batch admission is a different gate.
    waiting = {node.run_id: tuple(parent for parent in node.after if index[parent].status != 'landed')
               for node in nodes}
    return {'nodes': [
        {'run_id': node.run_id, 'lifecycle': lifecycle[node.run_id], 'priority': node.priority,
         'source_run_id': None if node.placeholder else node.run_id,
         'workflow_id': node.workflow_id, 'no_pack': node.no_pack, 'after': list(node.after),
         'downstream': downstream[node.run_id], 'unlanded_predecessors': list(waiting[node.run_id]),
         'admission_wait_for': list(snapshot.plan.blocked.get(node.run_id, ()))}
        for node in nodes
    ], 'startable': [node.run_id for node in sorted(nodes, key=lambda item: -item.priority)
                     if not snapshot.state.paused and lifecycle[node.run_id] == 'not_created'
                     and not waiting[node.run_id]]}


def assembly_view(snapshot: QueueSnapshot) -> dict:
    """Describe planned cars, exact split reasons and live-assembly prerequisites."""
    index = {node.run_id: node for node in snapshot.state.nodes}
    batches = []
    for batch, boundary in zip(snapshot.plan.batches, snapshot.plan.boundaries, strict=True):
        cars = []
        for run_id in batch:
            node = index[run_id]
            car = node.pinned_car()
            cars.append({'run_id': run_id, 'branch': car.branch, 'head_sha': car.head, 'fixed_tag': car.fixed_tag,
                         'no_pack': node.no_pack})
        wait_for = external_prerequisites(index, batch)
        batches.append({'cars': cars, 'waiting_for_landing': list(wait_for),
                        'can_prepack': not snapshot.state.paused and not wait_for,
                        'split': None if boundary is None else {
                            'reason': boundary.reason, 'related_run_ids': list(boundary.related_run_ids),
                        }})
    return {'batches': batches}
