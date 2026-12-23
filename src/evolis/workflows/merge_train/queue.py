"""Topological admission and conservative packing for the manual train."""

from collections.abc import Iterable
from dataclasses import dataclass
from heapq import heappop, heappush
from typing import Literal

from .planning import Car, risk
from .topology import Topology

__all__ = [
    'ACTIONS_PACK_LIMIT', 'BatchBoundary', 'ExternalLanding', 'QueuePlan', 'RunNode',
    'external_prerequisites', 'plan_queue',
]

Status = Literal['pending', 'completed', 'landed', 'ejected', 'replaced']
WORKFLOW = 'evolis-release-promote'
DEFAULT_PACK_SIZE = 4
MAX_PACK_SIZE = 16
# Keep the stored policy range independent of pack-ci.yml's formal merge-count check.
ACTIONS_PACK_LIMIT = 3


@dataclass(frozen=True)
class ExternalLanding:
    base_sha: str
    landing_sha: str
    method: str
    plan_id: str
    reviewed_revision: int
    promotion_run_id: str = ''


@dataclass(frozen=True)
class RunNode:
    run_id: str
    car: Car | None
    after: tuple[str, ...] = ()
    status: Status = 'pending'
    priority: int = 0
    no_pack: bool = False
    workflow_id: str = WORKFLOW
    placeholder: bool = False
    external_landing: ExternalLanding | None = None
    promotion_run_id: str | None = None
    landing_sha: str | None = None

    def pinned_car(self) -> Car:
        if self.car is None:
            raise ValueError('Run has no verified delivery yet')
        return self.car


@dataclass(frozen=True)
class BatchBoundary:
    """Why the first car of a batch could not join the preceding batch."""

    reason: Literal['stable_single', 'no_pack', 'size_limit', 'line_overlap']
    related_run_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class QueuePlan:
    ready: tuple[str, ...]
    batches: tuple[tuple[str, ...], ...]
    blocked: dict[str, tuple[str, ...]]
    boundaries: tuple[BatchBoundary | None, ...]


def _index(nodes: tuple[RunNode, ...], target: str) -> dict[str, RunNode]:
    index = {node.run_id: node for node in nodes}
    if len(index) != len(nodes) or '' in index:
        raise ValueError('Each train node needs a unique Run ID')
    consumed = {(n.car.head, n.car.fixed_tag) for n in nodes if n.car and n.status == 'landed'}
    if any(n.car and (n.car.head, n.car.fixed_tag) in consumed and n.status in {'pending', 'completed'} for n in nodes):
        raise ValueError('Fixed train source was already consumed')
    active_branches = [n.car.branch for n in nodes if n.car is not None and n.status in {'pending', 'completed'}]
    if len(set(active_branches)) != len(active_branches):
        raise ValueError('Each active train node needs a unique source branch')
    for node in nodes:
        if node.workflow_id != WORKFLOW:
            raise ValueError('Train runs must bind evolis-release-promote')
        if any(parent not in index for parent in node.after) or len(set(node.after)) != len(node.after):
            raise ValueError('Invalid Run dependency')
        _validate_car(target, node)
    return index


def _validate_car(target: str, node: RunNode) -> None:
    if node.placeholder and (
        target != 'develop' or node.status not in {'pending', 'ejected', 'replaced'} or node.car is not None
    ):
        raise ValueError('Only an unbound develop node can be a planned Run')
    if node.car is None and node.status in {'pending', 'ejected', 'replaced'} and target == 'develop':
        return
    car = node.pinned_car()
    Topology.validate(target, (car,))
    if car.fixed_tag is None:
        raise ValueError('Each train delivery needs a fixed source tag')
    if car.dependencies:
        raise ValueError('Queue dependencies must reference Run IDs, not branches')


def _topological(index: dict[str, RunNode]) -> list[RunNode]:
    degrees: dict[str, int] = {}
    children: dict[str, list[str]] = {key: [] for key in index}
    ranks = {key: (-node.priority, i, key) for i, (key, node) in enumerate(index.items())}
    ready: list[tuple[int, int, str]] = []
    for key, node in index.items():
        degrees[key] = len(node.after)
        for parent in node.after:
            children[parent].append(key)
        if not node.after:
            heappush(ready, ranks[key])
    ordered = []
    while ready:
        _, _, key = heappop(ready)
        ordered.append(index[key])
        for child in children[key]:
            degrees[child] -= 1
            if not degrees[child]:
                heappush(ready, ranks[child])
    if len(ordered) != len(index):
        raise ValueError('Run dependencies contain a cycle')
    return ordered


def _admit(ordered: list[RunNode]) -> tuple[list[RunNode], dict[str, tuple[str, ...]]]:
    admitted: set[str] = set()
    landed: set[str] = set()
    ready = []
    blocked = {}
    for node in ordered:
        missing = tuple(parent for parent in node.after if parent not in admitted)
        if node.status == 'landed':
            if not landed.issuperset(node.after):
                raise ValueError('A landed Run cannot have an unlanded dependency')
            landed.add(node.run_id)
            admitted.add(node.run_id)
        elif node.status == 'completed' and not missing:
            admitted.add(node.run_id)
            ready.append(node)
        else:
            blocked[node.run_id] = missing
    return ready, blocked


def _boundary(batch: list[RunNode], node: RunNode, limit: int, target: str) -> BatchBoundary | None:
    if target == 'main':
        return BatchBoundary('stable_single')
    singles = tuple(member.run_id for member in (*batch, node) if member.no_pack)
    if singles:
        return BatchBoundary('no_pack', singles)
    if len(batch) >= limit:
        return BatchBoundary('size_limit')
    car = node.pinned_car()
    overlaps = tuple(member.run_id for member in batch if risk(member.pinned_car(), car).overlapping_ranges)
    return BatchBoundary('line_overlap', overlaps) if overlaps else None


def _batches(ready: list[RunNode], limit: int, target: str) -> tuple[
    tuple[tuple[str, ...], ...], tuple[BatchBoundary | None, ...],
]:
    batches: list[list[RunNode]] = []
    boundaries: list[BatchBoundary | None] = []
    for node in ready:
        boundary = _boundary(batches[-1], node, limit, target) if batches else None
        if not batches or boundary is not None:
            batches.append([])
            boundaries.append(boundary)
        batches[-1].append(node)
    return tuple(tuple(node.run_id for node in batch) for batch in batches), tuple(boundaries)


def external_prerequisites(index: dict[str, RunNode], selected: tuple[str, ...]) -> tuple[str, ...]:
    """Unlanded parents that cannot be satisfied by the selected batch itself."""
    included = set(selected)
    return tuple(dict.fromkeys(parent for run_id in selected for parent in index[run_id].after
                               if parent not in included and index[parent].status != 'landed'))


def plan_queue(nodes: Iterable[RunNode], *, target: str = 'develop',
               max_pack_size: int = DEFAULT_PACK_SIZE) -> QueuePlan:
    """Project a queue without I/O. Input order is durable FIFO among equal priorities."""
    if target not in {'develop', 'main'}:
        raise ValueError('Invalid train target')
    if type(max_pack_size) is not int or not 1 <= max_pack_size <= MAX_PACK_SIZE:
        raise ValueError(f'Train pack size must be an integer from 1 to {MAX_PACK_SIZE}')
    ready, blocked = _admit(_topological(_index(tuple(nodes), target)))
    batches, boundaries = _batches(ready, min(max_pack_size, ACTIONS_PACK_LIMIT), target)
    return QueuePlan(tuple(node.run_id for node in ready), batches, blocked, boundaries)
