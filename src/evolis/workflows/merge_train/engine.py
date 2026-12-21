"""Merge train preparation; the normal promotion gates own protected landing."""

import hashlib
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from evolis.connectors.git.merge_train import Assembly, assemble, inspect_commit
from evolis.ports import PRIMARY_REPO_KEY, NodeExecutor, VcsPort

from .gates import Candidate, GateUnavailable, verify
from .journal import TrainJournal
from .planning import Car, batches, dependent_branches, isolate
from .topology import Topology

__all__ = ['PreparedBatch', 'StaleTrainBase', 'Train', 'SingleAssembly']


class StaleTrainBase(ValueError):
    """A new target tip requires a fresh preparation and fresh evidence."""


@dataclass(frozen=True)
class PreparedBatch:
    candidate: Candidate | None
    accepted: tuple[Car, ...]
    ejected: tuple[Car, ...]
    blocked: bool = False
    blocked_reason: str | None = None
    ejection_reasons: tuple[tuple[str, str], ...] = ()  # branch, operator-facing reason


class Train:
    def __init__(self, vcs: VcsPort, gate: NodeExecutor | None, journal: TrainJournal,
                 finalize: Callable[[Path, str, str], str], *, expected_base: str | None = None) -> None:
        self.vcs = vcs
        self.gate = gate
        self.journal = journal
        self.finalize = finalize
        self.expected_base = expected_base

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
            if isinstance(self, SingleAssembly):
                self.check_tree(tree.path, result.head_sha, (base, cars[0].head), head)
            return result, Candidate(target, base, head)
        finally:
            self.vcs.remove_worktree(tree, repo_key=PRIMARY_REPO_KEY)

    def prepare(self, target: str, cars: tuple[Car, ...]) -> PreparedBatch:
        """Prepare one connected batch on a fresh base; never update a remote ref."""
        plan = self.plan(target, cars)
        if len(plan) != 1:
            raise ValueError('Prepare one connected train batch at a time')
        return self._prepare(target, plan[0])

    def prepare_ordered(self, target: str, cars: tuple[Car, ...]) -> PreparedBatch:
        """Accept the queue's pinned order, including independent non-conflicting cars."""
        Topology.validate(target, cars)
        seen: set[str] = set()
        for car in cars:
            if car.branch in seen or not seen.issuperset(car.dependencies):
                raise ValueError('Queue batch contains an unordered dependency or duplicate branch')
            seen.add(car.branch)
        return self._prepare(target, cars)

    def _prepare(self, target: str, ordered: tuple[Car, ...]) -> PreparedBatch:
        base = self.vcs.resolve_ref(f'refs/heads/{target}', repo_key=PRIMARY_REPO_KEY)
        if self.expected_base is not None and base != self.expected_base:
            raise StaleTrainBase('Train base moved after the landing check')
        self._check_sources(ordered)
        self.journal.begin({'target': target, 'base': base, 'sources': [
            {'branch': car.branch, 'head': car.head, 'tag': car.fixed_tag} for car in ordered
        ]})
        evidence: list[dict[str, object]] = []
        prepared = self._verify_batch(target, base, ordered, evidence)
        ejected = tuple(car for car in ordered if car not in prepared.accepted)
        stale = self.vcs.resolve_ref(f'refs/heads/{target}', repo_key=PRIMARY_REPO_KEY) != base
        phase = 'stale_base' if stale else ('blocked' if prepared.blocked else 'prepared')
        self.journal.record(phase, {
            'target': target, 'base': base, 'head': prepared.candidate.head if prepared.candidate else None,
            'accepted': [car.branch for car in prepared.accepted], 'ejected': [car.branch for car in ejected],
            'probes': evidence,
            'blocked_reason': 'Target advanced' if stale else prepared.blocked_reason,
        }, previous=0)
        if stale:
            raise StaleTrainBase('The train base moved during verification')
        return replace(prepared, ejected=ejected)

    def _check_sources(self, cars: tuple[Car, ...]) -> None:
        for car in cars:
            if self.vcs.resolve_ref(f'refs/heads/{car.branch}', repo_key=PRIMARY_REPO_KEY) != car.head:
                raise ValueError('A pinned train source moved')
            if car.fixed_tag is None:
                raise ValueError('A train source has no fixed release tag')
            tag_sha = self.vcs.resolve_ref(f'refs/tags/{car.fixed_tag}^{{commit}}', repo_key=PRIMARY_REPO_KEY)
            if tag_sha != car.head:
                raise ValueError('A fixed train tag does not match its pinned source')

    def _probe(self, target: str, base: str, cars: tuple[Car, ...],
               evidence: list[dict[str, object]]) -> tuple[bool, Candidate | None]:
        assembly, candidate = self._build(target, base, cars)
        record: dict[str, object] = {
            'sources': [car.head for car in cars], 'head': candidate.head if candidate else None,
        }
        evidence.append(record)
        if assembly.conflicts:
            record.update(status='merge_conflict', conflict_files=dict(assembly.conflict_files))
            return False, None
        if candidate is None:
            record['status'] = 'already_integrated'
            return True, None
        record['status'] = 'gate_unavailable'
        if self.gate is None:
            raise GateUnavailable('Missing verification gate')
        passed = verify(self.gate, self.journal.run_id, 'pre_merge', candidate, evidence=record)
        record['status'] = 'passed' if passed else 'failed'
        return passed, candidate

    def _verify_batch(self, target: str, base: str, cars: tuple[Car, ...],
                      evidence: list[dict[str, object]]) -> PreparedBatch:
        probes: dict[tuple[Car, ...], tuple[bool, Candidate | None]] = {}

        def check(subset: tuple[Car, ...]) -> bool:
            if subset not in probes:
                probes[subset] = self._probe(target, base, subset, evidence)
            return probes[subset][0]

        try:
            if check(cars):
                return PreparedBatch(probes[cars][1], cars, ())
            bad = isolate(cars, check)
        except GateUnavailable:
            return PreparedBatch(None, cars, (), blocked=True, blocked_reason='Gate has no exact terminal result')
        if bad is None:
            return PreparedBatch(None, cars, (), blocked=True, blocked_reason='No uniquely isolated failing Run')
        rejected = dependent_branches(cars, {bad.branch})
        remainder = tuple(car for car in cars if car.branch not in rejected)
        reasons = tuple((car.branch, _failure_reason(bad, evidence) if car == bad
                         else 'Depends on ejected source ' + bad.branch) for car in cars if car.branch in rejected)
        return PreparedBatch(probes[remainder][1] if remainder else None, remainder, (), ejection_reasons=reasons)


def _failure_reason(bad: Car, evidence: list[dict[str, object]]) -> str:
    candidates = [(len(heads), record) for record in evidence
                  if isinstance(heads := record.get('sources'), list) and bad.head in heads
                  and record.get('status') in ('failed', 'merge_conflict')]
    if candidates:
        record = min(candidates, key=lambda row: row[0])[1]
        if record['status'] == 'merge_conflict':
            files = record.get('conflict_files')
            paths = files.get(bad.head) if isinstance(files, dict) else None
            if isinstance(paths, (tuple, list)):
                safe = sorted(path for path in paths if isinstance(path, str)
                              and re.fullmatch(r'[A-Za-z0-9._/-]{1,100}', path))[:5]
                if safe:
                    return 'Isolated merge conflict: ' + ', '.join(safe)
            return 'Isolated merge conflict (paths in train evidence)'
    return 'Isolated local gate failure (details in train evidence)'


class SingleAssembly(Train):
    """No gate invocation, failure isolation or automatic ejection for develop singles."""

    @staticmethod
    def check_tree(path, merge, expected, head):
        tip, _, parents = inspect_commit(path, merge)
        if tip != head or parents != expected or (head != merge and inspect_commit(path, head)[2] != (merge,)):
            raise ValueError('Unexpected single assembly ancestry')

    def _verify_batch(self, target, base, cars, evidence):
        if target != 'develop' or len(cars) != 1 or self.gate is not None or not self.expected_base:
            raise ValueError('Expected one develop source for promotion verification')
        result, candidate = self._build(target, base, cars)
        if not candidate:
            reason = 'merge_conflict' if result.conflicts else 'already_integrated'
            evidence.append({'status': reason, 'sources': [cars[0].head]})
            return PreparedBatch(None, cars, (), blocked=True, blocked_reason=reason)
        evidence.append({'status': 'assembled_pending_verification', 'sources': [cars[0].head],
                         'head': candidate.head, 'merge': result.head_sha})
        return PreparedBatch(candidate, cars, ())
