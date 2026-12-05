"""Merge train preparation; the normal promotion gates own protected landing."""

import hashlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from evolis.connectors.git.merge_train import Assembly, assemble
from evolis.ports import PRIMARY_REPO_KEY, NodeExecutor, VcsPort

from .gates import Candidate, GateUnavailable, verify
from .journal import TrainJournal
from .planning import Car, batches, isolate
from .topology import Topology

__all__ = ['PreparedBatch', 'Train']


@dataclass(frozen=True)
class PreparedBatch:
    candidate: Candidate | None
    accepted: tuple[Car, ...]
    ejected: tuple[Car, ...]
    blocked: bool = False


def _dependents(cars: tuple[Car, ...], rejected: set[str]) -> set[str]:
    for car in cars:  # topologically ordered
        if rejected.intersection(car.dependencies):
            rejected.add(car.branch)
    return rejected


class Train:
    def __init__(self, vcs: VcsPort, gate: NodeExecutor, journal: TrainJournal,
                 finalize: Callable[[Path, str, str], str]) -> None:
        self.vcs = vcs
        self.gate = gate
        self.journal = journal
        self.finalize = finalize

    def plan(self, target: str, cars: Sequence[Car]) -> tuple[tuple[Car, ...], ...]:
        Topology.validate(target, cars)
        return batches(cars)

    def _build(self, target: str, base: str, cars: tuple[Car, ...]) -> tuple[Assembly, Candidate | None]:
        contents = '\0'.join((self.journal.run_id, target, base, *(car.head for car in cars)))
        workspace_id = hashlib.sha256(contents.encode()).hexdigest()[:32]
        tree = self.vcs.create_worktree(workspace_id, base, repo_key=PRIMARY_REPO_KEY)
        try:
            if tree.base_sha != base:
                raise ValueError('Worktree did not preserve the pinned train base')
            result = assemble(tree.path, base, tuple(car.head for car in cars), keep_packaging_version=True)
            if result.conflicts or result.head_sha == base:
                return result, None
            head = self.finalize(tree.path, target, base)
            return result, Candidate(target, base, head)
        finally:
            self.vcs.remove_worktree(tree, repo_key=PRIMARY_REPO_KEY)

    def _clean_batch(self, target: str, base: str,
                     cars: tuple[Car, ...]) -> tuple[tuple[Car, ...], Candidate | None]:
        accepted = cars
        while accepted:
            result, candidate = self._build(target, base, accepted)
            if not result.conflicts:
                return accepted, candidate
            removed = set(result.conflicts)
            rejected = _dependents(accepted, {car.branch for car in accepted if car.head in removed})
            accepted = tuple(car for car in accepted if car.branch not in rejected)
        return (), None

    def prepare(self, target: str, cars: tuple[Car, ...]) -> PreparedBatch:
        """Prepare one connected batch on a fresh base; never update a remote ref."""
        plan = self.plan(target, cars)
        if len(plan) != 1:
            raise ValueError('Prepare one connected train batch at a time')
        ordered = plan[0]
        base = self.vcs.resolve_ref(f'refs/heads/{target}', repo_key=PRIMARY_REPO_KEY)
        self._check_sources(ordered)
        self.journal.begin({'target': target, 'base': base, 'sources': [
            {'branch': car.branch, 'head': car.head, 'tag': car.fixed_tag} for car in ordered
        ]})
        accepted, candidate = self._clean_batch(target, base, ordered)
        prepared = self._verify_batch(target, base, accepted, candidate)
        if self.vcs.resolve_ref(f'refs/heads/{target}', repo_key=PRIMARY_REPO_KEY) != base:
            raise ValueError('The train base moved during verification')
        ejected = tuple(car for car in ordered if car not in prepared.accepted)
        self.journal.record('blocked' if prepared.blocked else 'prepared', {
            'target': target, 'base': base, 'head': prepared.candidate.head if prepared.candidate else None,
            'accepted': [car.branch for car in prepared.accepted], 'ejected': [car.branch for car in ejected],
        }, previous=0)
        return PreparedBatch(prepared.candidate, prepared.accepted, ejected, prepared.blocked)

    def _check_sources(self, cars: tuple[Car, ...]) -> None:
        for car in cars:
            if self.vcs.resolve_ref(f'refs/heads/{car.branch}', repo_key=PRIMARY_REPO_KEY) != car.head:
                raise ValueError('A pinned train source moved')
            if car.fixed_tag is None:
                raise ValueError('A train source has no fixed release tag')
            tag_sha = self.vcs.resolve_ref(f'refs/tags/{car.fixed_tag}^{{commit}}', repo_key=PRIMARY_REPO_KEY)
            if tag_sha != car.head:
                raise ValueError('A fixed train tag does not match its pinned source')

    def _verify_batch(self, target: str, base: str, cars: tuple[Car, ...],
                      candidate: Candidate | None) -> PreparedBatch:
        if candidate is None:
            return PreparedBatch(None, cars, ())
        if verify(self.gate, self.journal.run_id, 'pre_merge', candidate):
            return PreparedBatch(candidate, cars, ())

        def check(subset: tuple[Car, ...]) -> bool:
            included = {car.branch for car in subset}
            if any(set(car.dependencies) - included for car in subset):
                raise GateUnavailable('An isolation probe omitted a required dependency')
            _, probe = self._build(target, base, subset)
            if probe is None:
                raise GateUnavailable('An isolation probe could not be assembled')
            return verify(self.gate, self.journal.run_id, 'pre_merge', probe)

        try:
            bad = isolate(cars, check)
        except GateUnavailable:
            bad = None
        if bad is None:
            return PreparedBatch(None, cars, (), blocked=True)
        rejected = _dependents(cars, {bad.branch})
        remainder = tuple(car for car in cars if car.branch not in rejected)
        if not remainder:
            return PreparedBatch(None, (), ())
        _, head = self._build(target, base, remainder)
        if head is None or not verify(self.gate, self.journal.run_id, 'pre_merge', head):
            return PreparedBatch(None, cars, (), blocked=True)
        return PreparedBatch(head, remainder, ())
