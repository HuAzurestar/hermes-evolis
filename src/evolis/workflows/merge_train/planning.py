"""Internal planning and single-fault isolation for the fixed merge train."""

from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from itertools import combinations

__all__ = ['Car', 'LineRange', 'Risk', 'batches', 'dependent_branches', 'isolate', 'risk']


@dataclass(frozen=True)
class LineRange:
    path: str
    first: int
    last: int
    base_blob: str | None = None

    def __post_init__(self) -> None:
        if not self.path or not 0 <= self.first <= self.last:
            raise ValueError('Invalid changed line range')

    def overlaps(self, other: 'LineRange') -> bool:
        return self.path == other.path and (
            self.base_blob != other.base_blob or max(self.first, other.first) <= min(self.last, other.last)
        )


@dataclass(frozen=True)
class Car:
    branch: str
    head: str
    changes: tuple[LineRange, ...] = ()
    dependencies: tuple[str, ...] = ()
    fixed_tag: str | None = None


@dataclass(frozen=True)
class Risk:
    overlapping_ranges: int
    explicit_dependency: bool


def risk(left: Car, right: Car) -> Risk:
    return Risk(
        sum(a.overlaps(b) for a in left.changes for b in right.changes),
        left.branch in right.dependencies or right.branch in left.dependencies,
    )


def _ordered(cars: dict[str, Car]) -> tuple[Car, ...]:
    order: list[Car] = []
    remaining = set(cars)
    while remaining:
        ready = sorted(name for name in remaining if not remaining.intersection(cars[name].dependencies))
        if not ready:
            raise ValueError('Merge train dependencies contain a cycle')
        order.extend(cars[name] for name in ready)
        remaining.difference_update(ready)
    return tuple(order)


def _component(start: str, edges: dict[str, set[str]], remaining: set[str]) -> set[str]:
    pending = deque([start])
    result = {start}
    remaining.remove(start)
    while pending:
        for neighbor in edges[pending.popleft()] & remaining:
            remaining.remove(neighbor)
            result.add(neighbor)
            pending.append(neighbor)
    return result


def batches(cars: Sequence[Car]) -> tuple[tuple[Car, ...], ...]:
    """Group each connected component; order dependencies before their consumers."""
    by_branch = {car.branch: car for car in cars}
    if len(cars) != len(by_branch):
        raise ValueError('Duplicate merge train branch')
    if any(set(car.dependencies) - by_branch.keys() for car in cars):
        raise ValueError('A merge train dependency is absent')
    ordered = _ordered(by_branch)
    edges: dict[str, set[str]] = {name: set() for name in by_branch}
    for left, right in combinations(cars, 2):
        score = risk(left, right)
        if score.overlapping_ranges or score.explicit_dependency:
            edges[left.branch].add(right.branch)
            edges[right.branch].add(left.branch)
    remaining = set(edges)
    result = []
    for car in ordered:
        if car.branch in remaining:
            members = _component(car.branch, edges, remaining)
            result.append(tuple(item for item in ordered if item.branch in members))
    return tuple(result)


def dependent_branches(ordered: tuple[Car, ...], rejected: set[str]) -> set[str]:
    for car in ordered:
        if rejected.intersection(car.dependencies):
            rejected.add(car.branch)
    return rejected


def _prerequisite_probe(ordered: tuple[Car, ...], bad: Car) -> tuple[Car, ...]:
    required = {bad.branch}
    for car in reversed(ordered):
        if car.branch in required:
            required.update(car.dependencies)
    return tuple(car for car in ordered if car.branch in required)


def _validate_order(ordered: tuple[Car, ...]) -> None:
    seen: set[str] = set()
    for car in ordered:
        if car.branch in seen or set(car.dependencies) - seen:
            raise ValueError('Isolation requires a dependency-ordered batch')
        seen.add(car.branch)


def isolate(failed: tuple[Car, ...], verify: Callable[[tuple[Car, ...]], bool]) -> Car | None:
    """Identify a single failing car; never eject for an interaction-only failure.

    The caller has already verified that the complete batch fails. Only an
    isolated failure with a passing dependency-closed remainder qualifies for ejection.
    Batch-dependent failures and multiple faults require operator review.
    """
    if not failed:
        raise ValueError('No failing merge train batch')
    _validate_order(failed)
    # Every topological prefix is closed. Find the first failing prefix,
    # then distinguish the suspect from an interaction-only failure.
    passing, failing = 0, len(failed)
    while failing - passing > 1:
        midpoint = (passing + failing) // 2
        if verify(failed[:midpoint]):
            passing = midpoint
        else:
            failing = midpoint
    bad = failed[passing]
    rejected = dependent_branches(failed, {bad.branch})
    remainder = tuple(car for car in failed if car.branch not in rejected)
    if verify(_prerequisite_probe(failed, bad)) or (remainder and not verify(remainder)):
        return None
    return bad
