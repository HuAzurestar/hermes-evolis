"""Local development-node start journal. No sender, authority or delivery binding."""

import re
from dataclasses import asdict
from datetime import datetime

from evolis.connectors.git.workspace import EVOLIS_REPO
from evolis.connectors.multica.multica_intake import BINDING_IDENTITY, binding
from evolis.core.run_store import RunStore
from evolis.core.workflow import read_workflow_definition
from evolis.storage.train_queue import QueueChanged

from .graph import HEAT, digest

__all__ = ['StartJournal']


def _identifier(value):
    if not isinstance(value, str) or not re.fullmatch('[0-9a-f]{32}', value):
        raise ValueError('Invalid start identifier')
    return value


def _pin(board, request):
    rows = {row['node_id']: row for row in board.rows}
    row = rows.get(request['node_id'])
    if (board.view['revision'] != request['expected_revision'] or not row
            or row['generation'] != request['generation'] or row['workflow_id'] != HEAT
            or 'bind' not in row['eligibility']['actions']):
        raise QueueChanged('start_not_eligible')
    definition = read_workflow_definition(board.root, HEAT)
    if row['definition_digest'] != digest(asdict(definition)):
        raise QueueChanged('start_definition_changed')
    parents = []
    for key in row['after']:
        parent = rows[key]
        if parent['lifecycle'] != 'landed' or not parent['landing_receipt']:
            raise QueueChanged('start_missing_predecessor')
        parents.append([key, parent['generation'], parent['landing_receipt']])
    return {'target': board.view['target'], 'workflow_id': HEAT, 'project_id': row['project_id'],
            'issue_id': row['issue_id'], 'definition_digest': row['definition_digest'], 'parents': parents}


class StartJournal:
    """One Profile, develop only. Actor is attribution, never permission to launch."""

    def __init__(self, board, *, creation_reader=None):
        self.creation_reader = creation_reader
        self.board = board
        self.storage = board.storage

    def lookup(self, operation_id: str) -> dict:
        row = self.storage.read(identity='train-start:' + _identifier(operation_id))
        if not row:
            raise FileNotFoundError('Unknown start operation')
        return row['entry']

    def reserve(self, node_id: str, generation: int, expected_revision: int, *, actor: str, key: str) -> dict:
        if type(generation) is not int or generation < 1 or type(expected_revision) is not int or expected_revision < 0:
            raise ValueError('Invalid start revision')
        if not isinstance(actor, str) or not actor.strip():
            raise ValueError('Missing start actor')
        operation = digest(['start', actor, _identifier(key)])[:32]
        request = dict(node_id=_identifier(node_id), generation=generation, expected_revision=expected_revision,
                       actor_digest=digest(actor), operation_id=operation)
        try:
            previous = self.lookup(operation)
        except FileNotFoundError:
            pin = _pin(self.board, request)
            entry = dict(request=request, pin=pin, scope_digest=digest([request, pin]), phase='reserved',
                         cancel_requested=False, observation=None)
            return self.storage.record_start(entry, previous=None)
        if previous['request'] != request:
            raise QueueChanged('start_key_conflict')
        return previous

    def mark_unknown(self, operation_id: str) -> dict:
        """Fence uncertain work before any possible side effect. Never a send grant."""
        saved = self.lookup(operation_id)
        if saved['phase'] != 'reserved' or _pin(self.board, saved['request']) != saved['pin']:
            raise QueueChanged('start_not_reserved')
        return self.storage.record_start(dict(saved, phase='unknown'), previous=saved)

    def cancel(self, operation_id: str) -> dict:
        saved = self.lookup(operation_id)
        if saved['cancel_requested']:
            return saved
        phase = 'cancelled' if saved['phase'] == 'reserved' else saved['phase']
        return self.storage.record_start(dict(saved, phase=phase, cancel_requested=True), previous=saved)

    def observe(self, operation_id: str, *, scope_digest: str, run_id: str, binding_id: str) -> dict:
        """Correlate a report, not a trusted host receipt. Never mark running or clear cancellation."""
        saved = self.lookup(operation_id)
        if scope_digest != saved['scope_digest']:
            raise QueueChanged('start_scope_changed')
        observed = dict(run_id=_identifier(run_id), binding_id=_identifier(binding_id))
        if saved['observation'] == observed:
            return saved
        if saved['phase'] != 'unknown':
            raise QueueChanged('start_observation_conflict')
        return self.storage.record_start(dict(saved, phase='reported', observation=observed), previous=saved)

    def verify_creation(self, operation_id: str) -> dict:
        """Read-only correlation, never a launch grant, delivery bind or reusable approval."""
        if not callable(self.creation_reader):
            raise QueueChanged('start_authority_unavailable')
        try:
            return self._verify(_identifier(operation_id), self.creation_reader)
        except (OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
            raise QueueChanged('start_evidence_invalid') from exc

    def _verify(self, operation, reader):
        saved = self.lookup(operation)
        if saved['phase'] != 'reported' or saved['cancel_requested'] is not False:
            raise QueueChanged('start_not_verifiable')
        request = saved['request']
        run_id = _identifier(saved['observation']['run_id'])
        node, generation = request['node_id'], request['generation']
        root = self.board.root.resolve()
        _check_identity(self.storage, saved, operation)
        path = root / 'evolis' / 'runs' / run_id / 'run.json'
        if path.resolve() != path or not path.is_file():
            raise QueueChanged('start_evidence_invalid')
        store = RunStore(root)
        snapshot = store.read(run_id)
        proof = _creation_proof(root, saved, snapshot)
        # A trusted reader returns the union of matches on operation, node generation OR Run.
        # Never filter out a conflicting row, even if the first row matches exactly.
        keys = (root, operation, node, generation, run_id)
        _match(reader(*keys), proof)
        if path.resolve() != path or digest(store.read(run_id)) != digest(snapshot):
            raise QueueChanged('start_changed')
        _match(reader(*keys), proof)
        _check_identity(self.storage, saved, operation)
        if digest(self.lookup(operation)) != digest(saved):
            raise QueueChanged('start_changed')
        return dict(operation_id=operation, run_id=run_id, receipt_digest=digest(proof))


def _match(rows, proof):
    if not isinstance(rows, (list, tuple)) or len(rows) != 1 or digest(rows[0]) != digest(proof):
        raise QueueChanged('start_receipt_conflict')


def _check_identity(storage, saved, operation):
    request, pin = saved['request'], saved['pin']
    node, generation = _identifier(request['node_id']), request['generation']
    if (request['operation_id'] != operation or type(generation) is not int or generation < 1
            or pin['target'] != storage.target or pin['target'] != 'develop' or pin['workflow_id'] != HEAT
            or digest([request, pin]) != saved['scope_digest']):
        raise QueueChanged('start_identity_conflict')
    keys = (f'train-start-slot:{node}:{generation}', 'train-start-run:' + saved['observation']['run_id'])
    for key in keys:
        index = storage.read(identity=key)
        if not index or index['run_id'] != key or index['operation_id'] != operation:
            raise QueueChanged('start_index_conflict')


def _source(snapshot, pin):
    scope = snapshot['execution_scope']
    issue = scope['issue']
    if (scope['tracker'] != 'multica' or scope['repository'] != EVOLIS_REPO
            or scope['review_only'] is not False or 'release_branch' in scope):
        raise QueueChanged('start_source_conflict')
    if (issue['repository'] != EVOLIS_REPO or issue['project_id'] != pin['project_id']
            or issue['issue_id'] != pin['issue_id']):
        raise QueueChanged('start_source_conflict')
    identity = {k: issue[k] for k in BINDING_IDENTITY}
    if not all(isinstance(v, str) and v.strip() for v in identity.values()):
        raise QueueChanged('start_source_incomplete')
    accepted = binding(snapshot)
    if accepted is not None and any(accepted.get(k) != v for k, v in identity.items()):
        raise QueueChanged('start_binding_conflict')
    return digest(scope)


def _creation_proof(root, saved, snapshot):
    request, pin = saved['request'], saved['pin']
    initial, control = snapshot['initial_binding'], snapshot['control']
    if (not isinstance(control, dict) or 'cancelled' in control or snapshot.get('status') == 'cancelled'
            or any(row['kind'] == 'run_cancel' for row in snapshot['decisions'])):
        raise QueueChanged('start_run_cancelled')
    if (set(initial) != {'binding_id', 'session_id'}
            or initial['binding_id'] != _identifier(saved['observation']['binding_id'])
            or not isinstance(initial['session_id'], str) or not initial['session_id'].strip()
            or snapshot['definition']['id'] != HEAT or digest(snapshot['definition']) != pin['definition_digest']):
        raise QueueChanged('start_origin_conflict')
    origin = dict(schema='train.start/v1', operation_id=request['operation_id'], node_id=request['node_id'],
                  generation=request['generation'], scope_digest=saved['scope_digest'])
    if digest(snapshot['train_start']) != digest(origin):
        raise QueueChanged('start_provenance_conflict')
    workspace = snapshot['workspace']
    if (not re.fullmatch('[a-f0-9]{40}(?:[a-f0-9]{24})?', workspace['base_sha'])
            or datetime.fromisoformat(snapshot['created_at']).tzinfo is None):
        raise QueueChanged('start_snapshot_incomplete')
    if not all(isinstance(workspace[k], str) and workspace[k].strip()
               for k in ('repo_dir', 'worktree', 'git_common_dir', 'git_dir')):
        raise QueueChanged('start_workspace_incomplete')
    return dict(**origin, profile_digest=digest(str(root)), run_id=snapshot['run_id'], initial_binding=initial,
                definition_digest=pin['definition_digest'], execution_digest=_source(snapshot, pin),
                workspace_digest=digest(workspace), created_at=snapshot['created_at'], creation_revision=0,
                revoked=False)
