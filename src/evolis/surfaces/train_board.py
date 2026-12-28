"""One local read/write boundary for the train board. Never starts a Workflow."""

from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from pydantic import TypeAdapter

from evolis.connectors.git.workspace import EVOLIS_REPO
from evolis.connectors.multica.multica_intake import binding
from evolis.contracts.train_board import (
    AssemblyPreview,
    AssemblySelection,
    AssemblyTail,
    AssemblyView,
    BindDelivery,
    DagView,
    DeclareWorkflow,
    SelectFirst,
    SetDependencies,
    SetPolicy,
    TrainOperation,
)
from evolis.core.run_store import RunStore
from evolis.core.workflow import read_workflow_definition
from evolis.gateway.train_sources import search
from evolis.storage.database import Database
from evolis.storage.train_fleet import FleetStore
from evolis.storage.train_queue import QueueChanged, QueueStorage
from evolis.surfaces import train_catalog, train_overview
from evolis.train.graph import HEAT, assembly, digest, project, validate
from evolis.train.overtake import select_first
from evolis.train.preview import compare_first
from evolis.train.receipts import dispatch_receipt
from evolis.train.start import StartJournal
from evolis.workflows.merge_train.fleet import Fleet
from evolis.workflows.merge_train.fleet_control import fleet_view
from evolis.workflows.merge_train.queue import RunNode

__all__ = ['TrainBoard']

_NODE = TypeAdapter(RunNode)


def _slot(row):
    if not row or row['phase'] in {'completed', 'released'}:
        return None
    fields = ('phase', 'promotion_run_id', 'pack_run_id', 'base_sha', 'manifest_digest', 'approval_ref',
              'await_state', 'integration_test')
    return {**{key: row.get(key) for key in fields}, 'train_id': row['pack_id'],
            'dispatch_receipt': dispatch_receipt(row), 'source_run_ids': [s['run_id'] for s in row.get('sources', [])]}


def _check_preview(edit, plan):
    if edit.expected_target_epoch != plan['target_epoch']:
        raise QueueChanged('stale_target')
    for batch in plan['batches']:
        pins = [(car['node_id'], car['generation']) for car in batch['cars']]
        if edit.plan_id == batch['plan_id'] and pins == [(p.node_id, p.generation) for p in edit.ordered_nodes]:
            return edit.plan_id
    raise QueueChanged('stale_plan')


class TrainBoard:
    catalog = staticmethod(train_catalog.catalog)
    pick = staticmethod(train_catalog.pick)
    overview = staticmethod(train_overview.overview)

    @staticmethod
    def fleet(root: Path, **filters) -> dict:
        # No legacy DAG initialization, upgrade or implicit default on an empty Profile.
        return fleet_view(FleetStore(Database.for_profile(root)), **filters)

    @staticmethod
    def search_sources(root: Path, **filters) -> dict:
        return search(root, **filters).model_dump(mode='json')

    def __init__(self, root: Path):
        self.root = root
        self.storage = QueueStorage(Database.for_profile(root), 'develop')
        state = self.storage.snapshot(require_schema=True)
        queue = Fleet(self.storage).decode(state['queue'], state['inbox'])
        self._state, self._queue = state, queue
        self.nodes = state['board']['nodes']
        self.view = {'revision': state['revision'], 'target': 'develop', 'target_epoch': state['epoch'],
                     'queue_revision': queue.revision, 'paused': queue.state.paused}
        self.limit = queue.state.max_pack_size
        self.slot = _slot(state['dispatch'])
        self.reservation_revision = state['reservation_revision']
        self.tail_selection = state['tail_selection']
        self.sources = {n.run_id: n for n in queue.state.nodes if not n.placeholder}
        deferred = state['inbox'].get('cars', {})
        self.deferred = list(deferred)
        for key, node in deferred.items():
            self.sources[key] = _NODE.validate_python(node)
        self.rows = project(self.nodes, self.sources, self.slot, paused=queue.state.paused)

    def start_journal(self) -> StartJournal:
        """Internal only; no CLI/HTTP action or implicit host launch."""
        return StartJournal(self)

    def dag(self) -> dict:
        edges = [{'predecessor': k, 'successor': n['node_id']} for n in self.nodes for k in n['after']]
        return DagView.model_validate({**self.view, 'schema_id': 'train.dag.v1', 'nodes': self.rows,
                                       'edges': edges}).model_dump()

    def assembly(self) -> dict:
        groups = assembly(self.rows, self.sources, self.view, self.slot, self.limit)
        linked = {n['source_run_id'] for n in self.rows}
        members = {n['node_id']: {k: n[k] for k in ('project_id', 'issue_id', 'workflow_id', 'definition_digest')}
                   for n in self.rows}
        for batch in groups:
            batch['members'] = [{**car, **members[car['node_id']]} for car in batch['cars']]
        waiting = [{**{k: n[k] for k in ('node_id', 'generation', 'source_run_id', 'workflow_id')},
                    'reason': n['eligibility']['reason'], 'blocked_by': n['eligibility']['blocked_by']}
                   for n in self.rows if not n['eligibility']['eligible'] and n['lifecycle'] != 'landed']
        return AssemblyView.model_validate({
            **self.view, 'schema_id': 'train.assembly.v1', 'dispatch_slot': self.slot,
            'deferred_source_run_ids': self.deferred, 'preview_only': True, 'batches': groups,
            'previous_tail_operation_id': self._state.get('previous_tail_operation_id'),
            'first_batch_comparison': compare_first(self._state, self._queue, groups, self.rows, self.sources),
            'unlinked_source_run_ids': [key for key in self.sources if key not in linked],
            'waiting': waiting, 'blocked': [n['node_id'] for n in waiting],
        }).model_dump()

    def tail(self) -> dict:
        reservation = None
        if saved := self.tail_selection:
            public = ('operation_id', 'pack_run_id', 'plan_id', 'base_sha', 'cars')
            reservation = {**{k: saved[k] for k in public}, 'selection_revision': saved['revision']}
        return AssemblyTail.model_validate({
            **self.view, 'schema_id': 'train.assembly-tail.v1', 'dispatch_slot': self.slot,
            'reservation_revision': self.reservation_revision, 'reservation': reservation, 'dispatchable': False,
        }).model_dump()

    def selection(self, operation_id: str) -> dict:
        view = self.storage.read(detail=True, identity='train-selection:' + operation_id)
        if (not isinstance(view, dict) or not (row := view.get('record'))
                or row['selection']['operation_id'] != operation_id):
            raise FileNotFoundError('No recorded train selection')
        current = view['revision']
        saved = row['selection']
        stale = saved['revision'] != current or bool(saved.get('tail') and view['tail_holder'] != operation_id)
        public = ('target', 'operation_id', 'pack_run_id', 'plan_id', 'base_sha', 'cars', 'queue_revision')
        return AssemblySelection.model_validate({
            **{key: saved[key] for key in public}, 'schema_id': 'train.selection.v1', 'dispatchable': False,
            'selection_revision': saved['revision'], 'current_revision': current, 'stale': stale,
            'dispatch_receipt': dispatch_receipt(view['dispatch'], saved),
        }).model_dump()

    def operation(self, operation_id: str) -> dict:
        row = self.storage.read(identity='train-operation:' + operation_id)
        if not row:
            raise FileNotFoundError('Unknown train operation')
        return TrainOperation.model_validate(row['receipt']).model_dump()

    def _previous(self, identity: str):
        try:
            return self.storage.read(identity=identity)
        except OSError as exc:
            # A strict snapshot already succeeded. Another first writer may have created
            # the file but not committed its schema yet. Fail closed; never migrate on read.
            if self.view['revision'] == 0 and str(exc) == 'migration_required':
                raise QueueChanged('stale_revision') from exc
            raise

    def apply(self, edit, *, actor: str) -> dict:
        op_id = digest([actor, edit.idempotency_key])[:32]
        identity = 'train-operation:' + op_id
        fingerprint = digest([actor, edit.model_dump()])
        if previous := self._previous(identity):
            if previous['digest'] != fingerprint:
                raise QueueChanged('idempotency_conflict')
            return previous['receipt']
        if edit.expected_revision != self.view['revision']:
            raise QueueChanged('stale_revision')
        nodes = [dict(n) for n in self.nodes]
        advance = None
        record: dict = {'run_id': identity, 'revision': 0, 'digest': fingerprint, 'actor': actor}
        if isinstance(edit, SelectFirst):
            record['choice'] = edit.model_dump()
            previous = self.storage.read(identity='train-selection:' + edit.previous_tail_operation_id)
            advance = select_first(self.root, (self._state, self._queue), nodes, edit, previous)
            ref = edit.source_run_id
        else:
            ref = self._edit(nodes, edit)
        validate(nodes)
        committed = edit.expected_revision + 1 + int(advance is not None)
        record['receipt'] = TrainOperation(operation_id=op_id, action=edit.action, committed_revision=committed,
                                           resource_ref=ref, status='succeeded').model_dump()
        return self.storage.publish(edit.expected_revision, nodes, record, advance=advance)

    def _edit(self, nodes, edit):
        if isinstance(edit, AssemblyPreview):
            return _check_preview(edit, self.assembly())
        if isinstance(edit, DeclareWorkflow):
            definition = read_workflow_definition(self.root, edit.workflow_id)
            key = uuid4().hex
            nodes.append({'node_id': key, 'generation': 1, 'workflow_id': edit.workflow_id,
                          'project_id': edit.project_id, 'issue_id': edit.issue_id, 'run_id': None,
                          'after': edit.after, 'definition_digest': digest(asdict(definition)),
                          'priority': edit.priority, 'no_pack': edit.no_pack or edit.workflow_id == HEAT})
            return key
        row = next((n for n in self.rows if n['node_id'] == edit.node_id), None)
        if not row or edit.generation != row['generation'] or edit.action not in row['eligibility']['actions']:
            raise QueueChanged('invalid_transition')
        node = next(n for n in nodes if n['node_id'] == edit.node_id)
        if isinstance(edit, BindDelivery):
            self._bind(node, edit.run_id)
        elif isinstance(edit, SetDependencies):
            node.update(after=edit.after, generation=edit.generation + 1)
        elif isinstance(edit, SetPolicy):
            node.update(priority=edit.priority, no_pack=edit.no_pack or node['workflow_id'] == HEAT,
                        generation=edit.generation + 1)
        else:
            nodes.remove(node)
        return edit.node_id

    def _bind(self, node, run_id):
        if run_id not in self.sources or any(n['run_id'] == run_id for n in self.nodes):
            raise QueueChanged('missing_or_duplicate_source')
        if self.sources[run_id].status in {'ejected', 'replaced'}:
            raise QueueChanged('source_unavailable')
        snapshot = RunStore(self.root).read(run_id)
        issue = binding(snapshot) or {}
        if (issue.get('repository') != EVOLIS_REPO
                or issue.get('project_id') != node['project_id'] or issue.get('issue_id') != node['issue_id']
                or snapshot['definition']['id'] != HEAT or snapshot.get('execution_scope', {}).get('review_only')
                or digest(snapshot['definition']) != node['definition_digest']):
            raise QueueChanged('source_mismatch')
        node['run_id'] = run_id
