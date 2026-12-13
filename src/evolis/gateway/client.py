"""Fence one AwaitEngine -> Run -> Hermes delivery without owning Task transitions."""

import json
from collections.abc import Callable
from dataclasses import asdict
from enum import Enum
from hashlib import sha256
from pathlib import Path

from evolis.core.await_engine import AwaitStore
from evolis.core.continuation import PREFIX
from evolis.core.continuation_handoff import binding_epoch
from evolis.core.run_events import read_observations
from evolis.core.run_store import RunStore
from evolis.gateway.ledger import Ledger, Operation, Owner, Projection

__all__ = ['GatewayClient', 'Submission']


class Submission(Enum):
    ADMITTED = 'ADMITTED'
    REJECTED = 'REJECTED'
    UNKNOWN = 'OUTCOME_UNKNOWN'


def _start(run: dict, key: str) -> dict:
    rows = [d for d in run['decisions'] if d['kind'] == 'external_operation_started' and d.get('operation_id') == key]
    if len(rows) != 1 or not rows[0].get('session_id') or not rows[0].get('origin_turn_id'):
        raise ValueError('Missing unique external operation owner')
    return rows[0]


def _digest(start: dict) -> str:
    return sha256(json.dumps(start, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _owned(run: dict, start: dict, owner: Owner, state: str) -> bool:
    control = run['control']
    binding = control.get('binding') or {}
    claim = control['claims'].get(owner.task_name) or {}
    return (run['run_id'] == owner.run_id and run['task_states'].get(owner.task_name) == state
            and control.get('execution_allowed') is True and not control.get('cancelled')
            and control.get('stop_revision') == start.get('stop_revision')
            and owner.binding_epoch == binding_epoch(run) and binding.get('session_id') == start['session_id']
            and owner.task_name == start['task_name'] and claim.get('claim_id') == owner.claim_id == start['claim_id']
            and binding.get('binding_id') == owner.binding_id == claim.get('binding_id') == start['binding_id'])


def _completion(run: dict, op: Operation) -> tuple[int, dict] | None:
    rows = [(i, d) for i, d in enumerate(run['decisions'], 1)
            if d['kind'] == 'external_operation_finished' and d.get('operation_id') == op.operation_id]
    if not rows:
        return None
    rev, finish = rows[0]
    start = _start(run, op.operation_id)
    fields = ('task_name', 'claim_id', 'binding_id', 'session_id', 'origin_turn_id', 'provider', 'target',
              'started_at', 'stop_revision')
    if (len(rows) != 1 or finish.get('delivery_id') != op.delivery_id or finish.get('status') != 'finished'
            or any(finish.get(field) != start.get(field) for field in fields)):
        raise ValueError('Conflicting Run handoff')
    return rev, finish


def _verify_journal(root: Path, op: Operation, finish: dict) -> None:
    journal = AwaitStore.for_profile(root)
    state = journal.read(op.operation_id)
    scope = {k: str(finish[k]) for k in ('claim_id', 'binding_id', 'session_id', 'stop_revision')}
    scope['run_id'] = op.owner.run_id
    if (state.spec.scope != scope or state.spec.await_id != op.operation_id or state.started_at != finish['started_at']
            or state.spec.target != finish['target'] or state.spec.kind != finish['target']['kind']
            or journal.retirement(op.operation_id) or state.readback is None
            or json.loads(json.dumps(asdict(state.readback))) != finish.get('result')):
        raise ValueError('Unverified Await handoff')


def _receipt(store: RunStore, run: dict, op: Operation, revision: int, origin: str) -> str | None:
    rows = [e for e in read_observations(store, run) if e.get('delivery_id') == op.delivery_id
            and e['kind'] in ('delivery_consumed', 'delivery_rejected', 'delivery_accepted')]
    if any(e.get('task_name') != op.owner.task_name or e.get('binding_id') != op.owner.binding_id
           or e['revision'] < revision or (e['kind'] == 'delivery_consumed' and e['turn_id'] == origin) for e in rows):
        return 'FENCED'
    matches = {e['kind'] for e in rows}
    for event, kind in (('delivery_consumed', 'CONSUMED'), ('delivery_rejected', 'REJECTED'),
                        ('delivery_accepted', 'ADMITTED')):
        if event in matches:
            return kind
    return None


class GatewayClient:
    """One per Profile, called under the existing wake lease. Never retries a submit."""

    def __init__(self, profile_root: Path):
        self.root = profile_root.resolve()
        self.runs = RunStore(self.root)
        self.ledger = Ledger(self.root)

    def watch(self, operation_id: str, delivery_id: str, *, owner: Owner) -> Projection:
        if not isinstance(owner, Owner):
            raise ValueError('Owner required')
        if self.root.parent.name == 'profiles' and owner.profile != self.root.name:
            raise ValueError('Wrong Profile')
        run = self.runs.read(owner.run_id)
        issue = (run.get('execution_scope') or {}).get('issue') or {}
        if issue.get('issue_id') and not owner.issue_url.endswith('/issues/' + issue['issue_id']):
            raise ValueError('Wrong bound issue')
        start = _start(run, operation_id)
        waiting = run['control'].get('await') or {}
        if not _owned(run, start, owner, 'Q') or waiting.get('operation_id') != operation_id:
            raise ValueError('Only a current original Q may enroll')
        self.ledger.register(Operation(owner, operation_id, delivery_id, _digest(start)))
        return self.ledger.project(operation_id)

    def pending(self) -> tuple[str, ...]:
        return self.ledger.pending()

    def reconcile(self, operation_id: str) -> Projection:
        """Repair from authoritative files only; no poll, ACK or host injection."""
        op, state = self.ledger.read(operation_id)
        if state not in ('CONSUMED', 'REJECTED', 'FENCED'):
            self._observe(op)
        return self.ledger.project(operation_id)

    def _observe(self, op: Operation) -> None:
        key = op.operation_id
        run = self.runs.read(op.owner.run_id)
        start = _start(run, key)
        if _digest(start) != op.start_digest:
            raise ValueError('Source operation changed')
        completion = _completion(run, op)
        if completion is None:
            if not _owned(run, start, op.owner, 'Q'):
                self.ledger.advance(key, 'FENCED')
            return
        revision, finish = completion
        _verify_journal(self.root, op, finish)
        self.ledger.advance(key, 'READY')
        # A terminal receipt survives owner loss. Admission alone never does.
        receipt = _receipt(self.runs, run, op, revision, start['origin_turn_id'])
        if receipt in ('CONSUMED', 'REJECTED', 'FENCED'):
            self.ledger.advance(key, receipt)
        elif not _owned(run, start, op.owner, 'R'):
            self.ledger.advance(key, 'FENCED')
        elif receipt == 'ADMITTED':
            self.ledger.advance(key, receipt)

    def dispatch(self, operation_id: str, message: str, *, current: Callable[[dict, dict], bool],
                 submit: Callable[[dict, str], Submission]) -> Projection:
        """Only for an adapter-selected offer. Reserve durably before invoking host I/O."""
        view = self.reconcile(operation_id)
        if message != f'{PREFIX}{view.delivery_id}]':
            raise ValueError('Not the original opaque delivery')
        if view.state != 'READY':
            return view
        op, _ = self.ledger.read(operation_id)
        run = self.runs.read(op.owner.run_id)
        if not self._eligible(run, op, current):
            return self.reconcile(operation_id)
        if not self.ledger.advance(operation_id, 'OUTCOME_UNKNOWN'):
            return self.reconcile(operation_id)
        # No SQLite lock across a host call. A lost reply, crash or failed
        # receipt write leaves only reconciliation authorized.
        latest = self.runs.read(op.owner.run_id)
        if latest['revision'] != run['revision'] or not self._eligible(latest, op, current):
            return self.reconcile(operation_id)
        try:
            outcome = submit(latest['control']['binding'], message)
        except Exception:
            outcome = Submission.UNKNOWN
        if isinstance(outcome, Submission) and outcome is not Submission.UNKNOWN:
            self.ledger.advance(operation_id, outcome.value)
        return self.reconcile(operation_id)

    def _eligible(self, run: dict, op: Operation, current: Callable[[dict, dict], bool]) -> bool:
        start = _start(run, op.operation_id)
        completion = _completion(run, op)
        if not completion or _digest(start) != op.start_digest or not _owned(run, start, op.owner, 'R'):
            return False
        revision, finish = completion
        return (current(run, finish) is True
                and not _receipt(self.runs, run, op, revision, start['origin_turn_id']))
