"""Profile-scoped train management shared by the CLI and HTTP transports."""

from pathlib import Path

from evolis.connectors.multica.train_catalog import verify_issue
from evolis.contracts.dashboard_train import (
    AttachRun,
    ConfigTrain,
    DispatchTrain,
    EjectTrain,
    GraphEdit,
    PackTrain,
    PauseTrain,
    ReconcileRollback,
    ReleaseDispatch,
    ReplaceRun,
    TrainTarget,
)
from evolis.contracts.train_fleet import FleetCommand
from evolis.contracts.train_picker import Associate, BindDraft, DraftChange, DraftIssue, Pick
from evolis.core.run_store import RunStore
from evolis.gateway.train_sources import candidate, resolve
from evolis.storage.database import Database
from evolis.storage.train_dispatch import DispatchIndex
from evolis.storage.train_fleet import FleetStore
from evolis.storage.train_queue import QueueStorage
from evolis.surfaces.train_catalog import pick
from evolis.train import single
from evolis.train.receipts import dispatch_receipt
from evolis.workflows.merge_train.dispatch import register_source, release_cancelled, reserve_dispatch
from evolis.workflows.merge_train.draft import Work
from evolis.workflows.merge_train.fleet import Fleet, QueueChanged, QueueSnapshot
from evolis.workflows.merge_train.fleet_control import apply_change, apply_draft
from evolis.workflows.merge_train.pack_service import pack_local
from evolis.workflows.merge_train.projections import assembly_view, dag_view
from evolis.workflows.merge_train.queue import RunNode
from evolis.workflows.merge_train.reconciliation import reconcile_car
from evolis.workflows.merge_train.recovery import reconcile_rollback
from evolis.workflows.merge_train.sources import read_source_state

__all__ = ['TrainControl']


class TrainControl:
    def __init__(self, root: Path, target: TrainTarget) -> None:
        self.root = root
        self.target = target
        self.fleet = Fleet(QueueStorage(Database.for_profile(root), target))

    def control_fleet(self, change: FleetCommand, *, actor: str) -> dict:
        def verify(run_id: str, version: str) -> RunNode:
            return resolve(self.root, run_id, version, register_source=register_source)

        return apply_change(FleetStore(self.fleet.storage.database), change, actor, verify)

    def edit_draft(self, change: DraftChange, *, actor: str) -> dict:
        """Trusted operator entry, not a new Dashboard route or dispatch permission."""
        if self.target != 'develop' or not actor.strip():
            raise QueueChanged('invalid_draft_scope')
        return apply_draft(FleetStore(self.fleet.storage.database), change, actor, self._discover, self._bind)

    def _discover(self, edit: Associate | DraftIssue) -> Pick:
        allowed = ('github_pr', 'git_tag') if isinstance(edit, Associate) else ('multica_issue', 'github_issue')
        if edit.query.kind not in allowed:
            raise QueueChanged('issue_required')
        for item in pick(self.root, edit.query, fresh=True).items:
            if item.key == edit.key and item.version == edit.version:
                return item
        raise QueueChanged('source_mismatch')

    def _bind(self, work: Work, edit: BindDraft) -> RunNode:
        # The existing executable hot-test path only admits verified Multica deliveries.
        if work.workspace is None or work.issue.kind != 'multica_issue':
            raise QueueChanged('unsupported_source_binding')
        item, connection, fingerprint = candidate(self.root, edit.run_id, edit.version)
        if (item.workspace_id != work.workspace.workspace_id or connection != work.workspace.connection
                or item.project_id != work.issue.project_id or item.issue_id != work.issue.native_id
                or item.identifier != work.issue.number):
            raise QueueChanged('source_mismatch')
        current = verify_issue(self.root, work.workspace, item.issue_id, fingerprint)
        if current.key != work.issue.key or current.version != work.issue.version:
            raise QueueChanged('source_mismatch')
        return resolve(self.root, edit.run_id, edit.version, register_source=register_source)

    def read(self, view: str) -> dict:
        return self._project(view, self.fleet.read())

    def graph(self, edit: GraphEdit) -> dict:
        rev = edit.revision
        if self.fleet.read().revision != rev:
            raise QueueChanged('Train queue changed; reload and confirm the new revision')
        if edit.action == 'add':
            node = register_source(self.root, self.target, edit.run_id, priority=edit.priority, no_pack=edit.no_pack)
            saved = self.fleet.add(rev, node)
        elif edit.action == 'plan':
            saved = self.fleet.add(rev, RunNode(edit.run_id, None, priority=edit.priority, no_pack=edit.no_pack,
                                               placeholder=True))
        elif edit.action == 'dep':
            saved = self.fleet.add_dependency(rev, edit.run_id, edit.after)
        elif isinstance(edit, (AttachRun, ReplaceRun)):
            node = register_source(self.root, self.target, edit.replacement)
            action = self.fleet.attach if isinstance(edit, AttachRun) else self.fleet.replace_ejected
            saved = action(rev, edit.run_id, node)
        else:
            saved = self.fleet.remove(rev, edit.run_id)
        return self._project('graph', saved)

    def pause(self, edit: PauseTrain) -> dict:
        paused = edit.action == 'pause'
        snapshot = self.fleet.set_pause(edit.revision, paused=paused,
                                        reason=edit.reason if edit.action == 'pause' else '')
        return self._project('config', snapshot)

    def eject(self, edit: EjectTrain) -> dict:
        return self._project('queue', self.fleet.eject(edit.revision, edit.run_id))

    def config(self, edit: ConfigTrain) -> dict:
        return self._project('config', self.fleet.configure(edit.revision, edit.max_pack_size))

    def pack(self, request: PackTrain) -> dict:
        pack = pack_local(self.root, self.fleet, request.revision, tuple(request.run_ids))
        outcome = pack.preparation
        candidate = outcome.result.candidate
        status = 'blocked' if outcome.result.blocked else ('prepared' if candidate else 'no_candidate')
        return {'target': self.target, 'revision': outcome.revision, 'pack_id': pack.pack_id,
                'preparation': single.PENDING if candidate and pack.workflow_digest else None,
                'requested': list(outcome.requested), 'accepted': list(outcome.accepted),
                'ejected': list(outcome.ejected), 'status': status,
                'blocked_reason': outcome.result.blocked_reason,
                'base_sha': candidate.base if candidate else None, 'head_sha': candidate.head if candidate else None,
                'version': pack.version}

    def dispatch(self, request: DispatchTrain) -> dict:
        reserved = reserve_dispatch(self.root, self.fleet, request.revision, request.pack_id)
        return {**{key: reserved[key] for key in ('target', 'pack_id', 'base_sha', 'head_sha', 'tree_sha', 'version')},
                'revision': reserved['queue_revision'], 'status': reserved['phase'],
                'preparation': reserved.get('single', {}).get('stage'),
                'dispatch_receipt': dispatch_receipt(reserved),
                'run_ids': [source['run_id'] for source in reserved['sources']]}

    def reconcile(self, run_id: str, revision: int, plan_id: str | None) -> dict:
        return reconcile_car(self.root, self.fleet, run_id, revision, plan_id)

    def release(self, request: ReleaseDispatch) -> dict:
        if request.confirm == 'release-cancelled':
            receipt = release_cancelled(self.root, self.fleet, request.revision, request.pack_id)
        else:
            index = DispatchIndex(self.fleet.storage.database)
            receipt = index.release_unbound(self.target, request.pack_id, request.revision)
        return {'target': self.target, 'pack_id': request.pack_id, 'revision': receipt['queue_revision'],
                'status': receipt['phase']}

    def rollback(self, request: ReconcileRollback) -> dict:
        receipt = reconcile_rollback(self.root, self.fleet, request.revision, (request.pack_id, request.pull_request))
        return {'target': self.target, 'pack_id': request.pack_id, 'revision': receipt['queue_revision'],
                'status': receipt['phase'], 'merge_sha': receipt['rollback']['merge_sha'], 'paused': True}

    def _project(self, view: str, snapshot: QueueSnapshot) -> dict:
        state, plan = snapshot.state, snapshot.plan
        data = {'target': self.target, 'revision': snapshot.revision, 'paused': state.paused,
                'pause_reason': state.pause_reason}
        if view == 'graph':
            store = RunStore(self.root)
            return {**data, 'nodes': [_node(node) for node in state.nodes],
                    'dag': dag_view(snapshot, lambda run_id: read_source_state(store, run_id))}
        if view == 'config':
            return {**data, 'max_pack_size': state.max_pack_size}
        if view in {'queue', 'plan'}:
            return {**data, 'ready': list(plan.ready), 'batches': [list(batch) for batch in plan.batches],
                    'assembly': assembly_view(snapshot),
                    'blocked': [_blocked(node, plan.blocked[node.run_id]) for node in state.nodes
                                if node.run_id in plan.blocked]}
        raise ValueError('Unknown train view')


def _node(node: RunNode) -> dict:
    car = node.car
    return {'run_id': node.run_id, 'branch': car.branch if car else None, 'head_sha': car.head if car else None,
            'fixed_tag': car.fixed_tag if car else None, 'workflow_id': node.workflow_id, 'status': node.status,
            'priority': node.priority, 'no_pack': node.no_pack, 'after': list(node.after)}


def _blocked(node: RunNode, wait_for: tuple[str, ...]) -> dict:
    return {'run_id': node.run_id, 'wait_for': list(wait_for),
            'reason': 'dependencies' if node.status == 'completed' else node.status}
