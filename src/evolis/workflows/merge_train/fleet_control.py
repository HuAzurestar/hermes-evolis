"""Fleet business rules. Membership is metadata, not cross-Profile execution authority."""

from dataclasses import replace
from uuid import uuid4

from evolis.contracts.train_fleet import (
    AddFleetSource,
    CreateFleetTrain,
    EditFleetTrain,
    FleetCommand,
    FleetDependencies,
    PauseFleetTrain,
    ReserveFleetTarget,
    ResumeFleetTrain,
)
from evolis.contracts.train_picker import Associate, BindDraft, DraftChange, DraftIssue, SetPacking
from evolis.storage.train_fleet import REPOSITORY, FleetRow, FleetStore
from evolis.train.graph import digest
from evolis.train.receipts import dispatch_receipt

from . import draft
from .draft import DraftState
from .fleet import QueueChanged

__all__ = ['apply_change', 'apply_draft', 'entry', 'fleet_view']


def entry(row: FleetRow, state: DraftState) -> dict:
    plan = draft.plan(row, state)
    auto = row.automatic or {}
    members = set(auto.get('ids', ()))
    stage = auto.get('stage')
    if (stage in ('promotion', 'pack') and auto.get('admission') != 'scheduled'
            and not auto.get(stage + '_run_id')):
        stage = 'unconfirmed'
    return dict(train_id=row.train_id, name=row.name, target=row.target, revision=row.revision, legacy=row.legacy,
                projects=list(row.projects), profiles=list(row.profiles), paused=state.paused,
                pause_reason=state.pause_reason, reservation=row.reservation, target_busy=row.target_busy,
                dispatch_receipt=dispatch_receipt(row.dispatch),
                ready=list(plan.ready), batches=[list(batch) for batch in plan.batches],
                nodes=[dict(run_id=n.run_id, after=list(n.after), status=n.status, priority=n.priority,
                            pack_run_id=auto.get('pack_run_id') if n.run_id in members else None,
                            automatic_stage=stage if n.run_id in members else None,
                            promotion_run_id=n.promotion_run_id or (
                                auto.get('promotion_run_id') if n.run_id in members else None),
                            landing_sha=n.landing_sha,
                            no_pack=n.no_pack, fixed_tag=n.car.fixed_tag if n.car else None,
                            head=n.car.head if n.car else None, blocked_by=list(plan.blocked.get(n.run_id, ())))
                       for n in state.nodes])


def fleet_view(store: FleetStore, *, train_id='', project='', profile_id='') -> dict:
    return {'repository': REPOSITORY, 'trains': [
        entry(row, draft.decode(row)) for row in store.rows() if (not train_id or row.train_id == train_id)
        and (not project or project in row.projects) and (not profile_id or profile_id in row.profiles)
    ]}


def _settings(row, change, state):
    if not change.name.strip():
        raise ValueError('empty_train_name')
    if not change.target and not state.paused:
        raise QueueChanged('pause_before_clearing_target')
    return replace(row, name=change.name.strip(), target=change.target, projects=tuple(sorted(set(change.projects))),
                   profiles=tuple(sorted(set(change.profiles))))


def _graph(state, change, node):
    if isinstance(change, AddFleetSource):
        if node is None or node.run_id != change.run_id or node.status != 'completed':
            raise QueueChanged('source_mismatch')
        if any(w.node_id == node.run_id for w in state.work):
            raise QueueChanged('duplicate_draft_source')
        added = replace(node, after=tuple(change.after), priority=change.priority, no_pack=change.no_pack)
        return replace(state, nodes=(*state.nodes, added))
    if not any(n.run_id == change.run_id for n in state.nodes):
        raise QueueChanged('missing_or_duplicate_source')
    return replace(state, nodes=tuple(replace(n, after=tuple(change.after)) if n.run_id == change.run_id else n
                                      for n in state.nodes))


def _update(row: FleetRow, state: DraftState, change, node):
    if isinstance(change, PauseFleetTrain):
        if not change.reason.strip():
            raise ValueError('missing_pause_reason')
        state = replace(state, paused=True, pause_reason=change.reason.strip())
    elif isinstance(change, ResumeFleetTrain):
        if not row.target:
            raise QueueChanged('target_required')
        state = replace(state, paused=False, pause_reason='')
    elif isinstance(change, (CreateFleetTrain, EditFleetTrain)):
        row = _settings(row, change, state)
    elif isinstance(change, (AddFleetSource, FleetDependencies)):
        state = _graph(state, change, node)
    elif isinstance(change, (Associate, DraftIssue, BindDraft, SetPacking)):
        state = draft.apply_edit(row, state, change, node)
    elif isinstance(change, ReserveFleetTarget):
        if not row.target or state.paused or not draft.plan(row, state).ready:
            raise QueueChanged('train_not_ready')
    return row, state


def _guard(row, change):
    if row.legacy and change.action not in ('pause', 'resume'):
        raise QueueChanged('legacy_control_required')
    if row.automatic and row.automatic['active'] and change.action not in ('pause', 'resume'):
        raise QueueChanged('target_reserved')
    if row.reservation and change.action not in ('release', 'pause', 'resume'):
        raise QueueChanged('target_reserved')
    if change.action == 'add' and row.target == 'main':
        raise QueueChanged('source_mismatch')


def _transform(old: FleetRow | None, change, node) -> FleetRow:
    if old is None:
        row = FleetRow(uuid4().hex, '', None, 0, '')
        state = DraftState(paused=True, pause_reason='draft')
    else:
        _guard(old, change)
        row = old
        state = draft.decode(old)
    row, state = _update(row, state, change, node)
    draft.plan(row, state)
    return replace(row, revision=row.revision + 1, payload=draft.encode(row, state))


def apply_change(store: FleetStore, change: FleetCommand, actor: str, resolve) -> dict:
    fingerprint = digest(change.model_dump(mode='json'))
    if prior := store.replay(change.idempotency_key, fingerprint):
        return prior
    node = None
    if isinstance(change, AddFleetSource):
        current = next((row for row in store.rows() if row.train_id == change.train_id), None)
        if current is None or current.revision != change.expected_revision:
            raise QueueChanged('stale_revision')
        _guard(current, change)
        try:
            node = resolve(change.run_id, change.version)
        except (ValueError, FileNotFoundError) as exc:
            raise QueueChanged('source_mismatch') from exc
    return store.commit(change, fingerprint, lambda old: _transform(old, change, node), actor)


def apply_draft(store: FleetStore, change: DraftChange, actor: str, discover, bind) -> dict:
    """Check revision before I/O; the FleetStore repeats CAS and replay inside the write transaction."""
    fingerprint = digest(change.model_dump(mode='json'))
    if prior := store.replay(change.idempotency_key, fingerprint):
        return prior
    row = next((r for r in store.rows() if r.train_id == change.train_id), None)
    if not row or row.revision != change.expected_revision:
        raise QueueChanged('stale_revision')
    _guard(row, change)
    state = draft.decode(row)
    if not state.paused or row.target == 'main':
        raise QueueChanged('paused_develop_draft_required')
    resolved = None
    if isinstance(change, (Associate, DraftIssue)):
        resolved = discover(change)
    elif isinstance(change, BindDraft):
        resolved = bind(draft.work_for(state, change.node_id), change)
    return store.commit(change, fingerprint, lambda old: _transform(old, change, resolved), actor)
