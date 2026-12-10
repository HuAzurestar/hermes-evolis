"""Bridge an exact queue batch to isolated, local-only preparation."""

from dataclasses import dataclass, replace

from .engine import PreparedBatch, Train
from .fleet import Fleet, QueueChanged, QueueSnapshot
from .planning import Car
from .queue import external_prerequisites

__all__ = ['QueuePreparation', 'prepare_queue_batch', 'validate_selection']


@dataclass(frozen=True)
class QueuePreparation:
    revision: int
    requested: tuple[str, ...]
    accepted: tuple[str, ...]
    ejected: tuple[str, ...]
    result: PreparedBatch


def validate_selection(snapshot: QueueSnapshot, selected: tuple[str, ...]) -> None:
    if snapshot.state.paused:
        raise ValueError('Train is paused')
    # The queue head can release independently of a proposed batch or tail job.
    if not selected or (selected not in snapshot.plan.batches and selected != snapshot.plan.ready[:1]):
        raise ValueError('Selection does not match a planned batch')
    by_id = {node.run_id: node for node in snapshot.state.nodes}
    if external_prerequisites(by_id, selected):
        raise ValueError('A prerequisite outside this batch has not landed')


def _ordered_cars(snapshot: QueueSnapshot, selected: tuple[str, ...]) -> tuple[Car, ...]:
    validate_selection(snapshot, selected)
    by_id = {node.run_id: node for node in snapshot.state.nodes}
    included = set(selected)
    result = []
    for run_id in selected:
        node = by_id[run_id]
        dependencies = tuple(by_id[parent].pinned_car().branch for parent in node.after if parent in included)
        result.append(replace(node.pinned_car(), dependencies=dependencies))
    return tuple(result)


def prepare_queue_batch(fleet: Fleet, train: Train, revision: int,
                        selected: tuple[str, ...], *, background: bool = False) -> QueuePreparation:
    """Hold no queue lock across Git or tests; stale results cannot edit the fleet."""
    snapshot = fleet.read()
    if snapshot.revision != revision:
        raise QueueChanged('Train queue changed; reload and confirm the new revision')
    cars = _ordered_cars(snapshot, selected)
    result = train.prepare_ordered(fleet.storage.target, cars)
    branch_to_run = {car.branch: run_id for car, run_id in zip(cars, selected, strict=True)}
    accepted = tuple(branch_to_run[car.branch] for car in result.accepted) if not result.blocked else ()
    ejected = tuple(branch_to_run[car.branch] for car in result.ejected) if not result.blocked else ()
    if ejected:
        revision = fleet.eject_batch(revision, ejected, background=background).revision
    elif fleet.read().revision != revision:
        raise QueueChanged('Train queue changed during preparation; discard this result')
    return QueuePreparation(revision, selected, accepted, ejected, result)
