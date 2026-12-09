"""Topological admission and conservative packing for the manual train."""

from collections.abc import Iterable
from dataclasses import dataclass
from heapq import heappop, heappush
from typing import Literal

from .planning import Car, risk
from .topology import Topology

__all__ = ['QueuePlan', 'RunNode', 'plan_queue']

Status = Literal['pending', 'completed', 'landed', 'ejected', 'replaced']
WORKFLOW = 'evolis-release-promote'
DEFAULT_PACK_SIZE = 4
MAX_PACK_SIZE = 16


@dataclass(frozen=True)
class RunNode:
    run_id: str
    car: Car | None
    after: tuple[str, ...] = ()
    status: Status = 'pending'
    priority: int = 0
    no_pack: bool = False
    workflow_id: str = WORKFLOW

    def pinned_car(self) -> Car:
        if self.car is None:
            raise ValueError('Run has no verified delivery yet')
        return self.car


@dataclass(frozen=True)
class QueuePlan:
    ready: tuple[str, ...]
    batches: tuple[tuple[str, ...], ...]
    blocked: dict[str, tuple[str, ...]]


def _index(nodes: tuple[RunNode, ...], target: str) -> dict[str, RunNode]:
    index = {node.run_id: node for node in nodes}
    if len(index) != len(nodes) or '' in index:
        raise ValueError('Each train node needs a unique Run ID')
    active_branches = [n.car.branch for n in nodes if n.car is not None and n.status in {'pending', 'completed'}]
    if len(set(active_branches)) != len(active_branches):
        raise ValueError('Each active train node needs a unique source branch')
    for node in nodes:
        if node.workflow_id != WORKFLOW:
            raise ValueError('Train runs must bind evolis-release-promote')
        if set(node.after) - index.keys() or len(set(node.after)) != len(node.after):
            raise ValueError('Invalid Run dependency')
        _validate_car(target, node)
    return index


def _validate_car(target: str, node: RunNode) -> None:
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


def _permits(batch: list[RunNode], node: RunNode) -> bool:
    return not node.no_pack and all(
        not member.no_pack and risk(member.pinned_car(), node.pinned_car()).overlapping_ranges == 0 for member in batch
    )


def _batches(ready: list[RunNode], limit: int) -> tuple[tuple[str, ...], ...]:
    batches: list[list[RunNode]] = []
    for node in ready:
        if not batches or len(batches[-1]) >= limit or not _permits(batches[-1], node):
            batches.append([])
        batches[-1].append(node)
    return tuple(tuple(node.run_id for node in batch) for batch in batches)


def plan_queue(nodes: Iterable[RunNode], *, target: str = 'develop',
               max_pack_size: int = DEFAULT_PACK_SIZE) -> QueuePlan:
    """Project a queue without I/O. Input order is durable FIFO among equal priorities."""
    if target not in {'develop', 'main'}:
        raise ValueError('Invalid train target')
    if type(max_pack_size) is not int or not 1 <= max_pack_size <= MAX_PACK_SIZE:
        raise ValueError(f'Train pack size must be an integer from 1 to {MAX_PACK_SIZE}')
    ready, blocked = _admit(_topological(_index(tuple(nodes), target)))
    return QueuePlan(tuple(node.run_id for node in ready), _batches(ready, 1 if target == 'main' else max_pack_size),
                     blocked)
