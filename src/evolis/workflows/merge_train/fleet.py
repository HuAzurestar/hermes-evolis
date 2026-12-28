"""Manual train graph mutations and durable snapshots shared by all surfaces."""

from dataclasses import asdict, dataclass, replace
from typing import Any

from pydantic import TypeAdapter

from ...storage.train_dispatch import DispatchIndex  # noqa: TID252 - relocatable Hermes payload
from ...storage.train_queue import QueueChanged, QueueStorage  # noqa: TID252 - relocatable Hermes payload
from ...train import admission  # noqa: TID252 - relocatable Hermes payload
from .planning import Car
from .queue import DEFAULT_PACK_SIZE, ExternalLanding, QueuePlan, RunNode, plan_queue

__all__ = ['Fleet', 'FleetState', 'QueueChanged', 'QueueSnapshot']


@dataclass(frozen=True)
class FleetState:
    nodes: tuple[RunNode, ...] = ()
    paused: bool = False
    pause_reason: str = ''
    max_pack_size: int = DEFAULT_PACK_SIZE


@dataclass(frozen=True)
class QueueSnapshot:
    revision: int
    state: FleetState
    plan: QueuePlan
    deferred: tuple[str, ...] = ()


_STATE = TypeAdapter(FleetState)


class Fleet:
    def __init__(self, storage: QueueStorage) -> None:
        self.storage = storage

    def read(self) -> QueueSnapshot:
        view = self.storage.snapshot()
        return self.decode(view['queue'], view['inbox'])

    def decode(self, row, inbox) -> QueueSnapshot:
        if row is None:
            revision, state = 0, FleetState()
        else:
            revision, payload = row
            state = _STATE.validate_json(payload, strict=True)
        return QueueSnapshot(revision, state, self._plan(state), tuple(inbox.get('cars', {})))

    def _plan(self, state: FleetState) -> QueuePlan:
        return plan_queue(state.nodes, target=self.storage.target, max_pack_size=state.max_pack_size)

    def _read_at(self, expected: int) -> FleetState:
        snapshot = self.read()
        if snapshot.revision != expected:
            raise QueueChanged('Train queue changed; reload and confirm the new revision')
        return snapshot.state

    def _commit(self, expected: int, state: FleetState, event: str) -> QueueSnapshot:
        plan = self._plan(state)
        revision = self.storage.write(expected, _STATE.dump_json(state).decode(), event)
        return QueueSnapshot(revision, state, plan)

    def add(self, expected: int, node: RunNode) -> QueueSnapshot:
        state = self._read_at(expected)
        if node.status not in {'pending', 'completed'}:
            raise ValueError('New train nodes must be pending or completed')
        return self._commit(expected, replace(state, nodes=(*state.nodes, node)), 'add')

    def add_dependency(self, expected: int, run_id: str, after: str) -> QueueSnapshot:
        state = self._read_at(expected)
        node = _node(state, run_id)
        if node.status not in {'pending', 'completed'} or _node(state, after).status == 'replaced':
            raise ValueError('Cannot add a dependency to or from an archived Run')
        return self._change(expected, state, run_id, replace(node, after=(*node.after, after)), 'dep')

    def remove(self, expected: int, run_id: str) -> QueueSnapshot:
        state = self._read_at(expected)
        if _node(state, run_id).status in {'landed', 'replaced'} or any(run_id in n.after for n in state.nodes):
            raise ValueError('Cannot remove an archived Run or a prerequisite')
        nodes = tuple(node for node in state.nodes if node.run_id != run_id)
        return self._commit(expected, replace(state, nodes=nodes), 'remove')

    def replace_ejected(self, expected: int, run_id: str, node: RunNode) -> QueueSnapshot:
        state = self._read_at(expected)
        old = _node(state, run_id)
        if old.status != 'ejected' or node.status not in {'pending', 'completed'}:
            raise ValueError('Only an ejected Run can be replaced by a pending or completed Run')
        if any(entry.run_id == node.run_id for entry in state.nodes):
            raise ValueError('Replacement requires a new Run ID')
        new = replace(node, after=old.after, priority=old.priority, no_pack=old.no_pack)
        nodes = tuple(new if entry.run_id == run_id else _rewire(entry, run_id, new.run_id)
                      for entry in state.nodes)
        archived = replace(old, status='replaced')
        return self._commit(expected, replace(state, nodes=(*nodes, archived)), 'replace')

    def attach(self, expected: int, planned_id: str, node: RunNode) -> QueueSnapshot:
        state = self._read_at(expected)
        planned = _node(state, planned_id)
        if (not planned.placeholder or planned.status != 'pending' or node.placeholder
                or node.status not in {'pending', 'completed'}):
            raise ValueError('Attach requires a pending planned node and an existing delivery Run')
        if any(entry.run_id == node.run_id for entry in state.nodes):
            raise ValueError('Run ID is already registered')
        bound = replace(node, after=planned.after, priority=planned.priority, no_pack=planned.no_pack)
        nodes = tuple(bound if entry.run_id == planned_id else _rewire(entry, planned_id, node.run_id)
                      for entry in state.nodes)
        return self._commit(expected, replace(state, nodes=nodes), 'attach')

    def complete(self, expected: int, run_id: str, *, car: Car | None = None) -> QueueSnapshot:
        """The caller must match a verified completion to the pinned source."""
        snapshot = self.read()
        state = snapshot.state
        node = _node(state, run_id)
        if node.status in {'completed', 'landed'} and node.car is not None and car in (None, node.car):
            return snapshot
        if snapshot.revision != expected:
            raise QueueChanged('Stale source completion')
        if node.status != 'pending' or node.placeholder:
            raise ValueError('Only a pending Run can complete')
        if node.car is not None and car is not None and node.car != car:
            raise ValueError('Completed delivery does not match the existing pin')
        ready = replace(node, status='completed', car=car or node.car)
        updated = replace(state, nodes=tuple(ready if item is node else item for item in state.nodes))
        self._plan(updated)
        self.storage.write(expected, _STATE.dump_json(updated).decode(), 'complete', proof={'run_id': run_id})
        return self.read()

    def eject(self, expected: int, run_id: str) -> QueueSnapshot:
        return self.eject_batch(expected, (run_id,))

    def eject_batch(self, expected: int, run_ids: tuple[str, ...], *, background: bool = False) -> QueueSnapshot:
        state = self._read_at(expected)
        if not run_ids or any(_node(state, run_id).status not in {'pending', 'completed'} for run_id in run_ids):
            raise ValueError('Only a pending or completed Run can be ejected')
        rejected = set(run_ids)
        nodes = tuple(replace(node, status='ejected') if node.run_id in rejected else node for node in state.nodes)
        updated = replace(state, nodes=nodes)
        plan = self._plan(updated)

        def check_eject(board_nodes):
            admission.require_legacy_eject(self.storage.database.path, board_nodes, rejected)

        event = 'background_eject' if background else 'eject'
        revision = self.storage.write(expected, _STATE.dump_json(updated).decode(), event, check_eject=check_eject)
        return QueueSnapshot(revision, updated, plan)

    def set_pause(self, expected: int, *, paused: bool, reason: str = '') -> QueueSnapshot:
        state = self._read_at(expected)
        if paused and not reason.strip():
            raise ValueError('Pausing a train requires a reason')
        return self._commit(expected, replace(state, paused=paused, pause_reason=reason if paused else ''),
                            'pause' if paused else 'resume')

    def configure(self, expected: int, max_pack_size: int) -> QueueSnapshot:
        state = self._read_at(expected)
        return self._commit(expected, replace(state, max_pack_size=max_pack_size), 'config')

    def reconcile_landed(self, run_id: str, receipt: ExternalLanding) -> QueueSnapshot:
        state = self._read_at(receipt.reviewed_revision)
        node = _node(state, run_id)
        if node.status != 'completed' or any(_node(state, parent).status != 'landed' for parent in node.after):
            raise QueueChanged('Reconcile only a completed car with all prerequisites already landed')
        car = node.pinned_car()
        landed = replace(node, status='landed', external_landing=receipt)
        updated = replace(state, nodes=tuple(landed if entry is node else entry for entry in state.nodes))
        plan = self._plan(updated)
        revision = self.storage.write(receipt.reviewed_revision, _STATE.dump_json(updated).decode(), 'external_landing',
                                      proof={**asdict(receipt), 'run_id': run_id, 'branch': car.branch,
                                             'source_sha': car.head, 'fixed_tag': car.fixed_tag or ''})
        return QueueSnapshot(revision, updated, plan)

    def finish_dispatch(self, dispatch: dict[str, Any], smoke: dict[str, Any]) -> dict[str, Any]:
        """Apply a terminal landing to exactly the cars still pinned at the queue head."""
        current = self.read()
        expected = tuple(row['run_id'] for row in dispatch['sources'])
        if (dispatch['target'] != self.storage.target or current.revision != dispatch['queue_revision']
                or not expected or current.plan.ready[:len(expected)] != expected):
            # The caller may have lost the commit response. Never reapply it to a successor.
            index = DispatchIndex(self.storage.database)
            if dispatch['target'] == self.storage.target and (saved := index.outcome(dispatch['pack_id'])):
                return index.replay_outcome(saved, dispatch, smoke)
            raise QueueChanged('Train changed before the landed cars could be reconciled')
        state = current.state
        if smoke['status'] == 'passed':
            accepted = set(expected)
            nodes = tuple(replace(node, status='landed', promotion_run_id=dispatch['promotion_run_id'],
                                  landing_sha=smoke.get('merge_sha')) if node.run_id in accepted else node
                          for node in state.nodes)
            state = replace(state, nodes=nodes)
        else:
            state = replace(state, paused=True, pause_reason='The landed train failed the fixed-tag installation smoke')
        self._plan(state)
        return DispatchIndex(self.storage.database).finish(dispatch, _STATE.dump_json(state).decode(), smoke)

    def recover_dispatch(self, active: dict[str, Any], revision: int, rollback: dict[str, str]) -> dict[str, Any]:
        state = self._read_at(revision)
        if not state.paused or active['target'] != self.storage.target:
            raise QueueChanged('Rollback reconciliation requires the exact paused train')
        failed = {source['run_id'] for source in active['sources']}
        nodes = tuple(replace(node, status='ejected') if node.run_id in failed and node.status == 'completed'
                      else node for node in state.nodes)
        updated = replace(state, nodes=nodes, pause_reason='Rollback verified; explicitly resume when ready')
        self._plan(updated)
        return DispatchIndex(self.storage.database).recover(active, revision, _STATE.dump_json(updated).decode(),
                                                            rollback)

    def _change(self, expected: int, state: FleetState, run_id: str, node: RunNode, event: str) -> QueueSnapshot:
        nodes = tuple(node if entry.run_id == run_id else entry for entry in state.nodes)
        return self._commit(expected, replace(state, nodes=nodes), event)


def _node(state: FleetState, run_id: str) -> RunNode:
    for node in state.nodes:
        if node.run_id == run_id:
            return node
    raise ValueError('Unknown train Run ID')


def _rewire(node: RunNode, previous: str, replacement: str) -> RunNode:
    return replace(node, after=tuple(replacement if parent == previous else parent for parent in node.after))
