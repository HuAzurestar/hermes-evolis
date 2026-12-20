"""Read-only inventory of legacy exports and independent journal observations. No upgrade, binding or writer path."""

import hashlib
import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from pydantic import TypeAdapter

from evolis.storage.database import Database
from evolis.storage.train_queue import QueueStorage
from evolis.storage.train_snapshot import SUPPORTED_VERSIONS, inspect_version
from evolis.workflows.merge_train.fleet import FleetState
from evolis.workflows.merge_train.queue import RunNode, plan_queue

from .graph import digest

__all__ = ['SQLiteObservation', 'preview_migration']

_STATE = TypeAdapter(FleetState)
_DEFERRED = TypeAdapter(dict[str, RunNode])
_ARCHIVE = {'landed', 'ejected', 'replaced'}


def _check_copy(path: Path, expected: str) -> int:
    if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError('detached_snapshot_required')
    for suffix in ('-wal', '-shm', '-journal'):
        sidecar = path.with_name(path.name + suffix)
        if sidecar.exists() or sidecar.is_symlink():
            raise ValueError('snapshot_sidecar')
    checksum = hashlib.sha256()
    with path.open('rb') as stream:
        # Only a self-contained rollback-journal copy: even a read-only WAL open can create sidecars.
        header = stream.read(100)
        if not header.startswith(b'SQLite format 3\x00') or header[18:20] != b'\x01\x01':
            raise ValueError('standalone_backup_required')
        version = int.from_bytes(header[60:64], 'big')
        if version not in SUPPORTED_VERSIONS:
            raise ValueError('unsupported_snapshot_schema')
        checksum.update(header)
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            checksum.update(block)
    if checksum.hexdigest() != expected:
        raise ValueError('snapshot_changed')
    return version


def _unique(items):
    record = dict(items)
    if len(record) != len(items):
        raise ValueError('duplicate_snapshot_key')
    return record


def _check_fields(raw, projected):
    # Legacy defaults may be absent, but never silently drop an unfamiliar policy or lineage field.
    if isinstance(raw, dict):
        if raw.keys() - projected.keys():
            raise ValueError('unknown_snapshot_field')
        for key, value in raw.items():
            _check_fields(value, projected[key])
    elif isinstance(raw, list):
        for value, item in zip(raw, projected, strict=True):
            _check_fields(value, item)


def _inventory(view, target):
    row = view['queue']
    revision, payload = row if row is not None else (0, '{"nodes": []}')
    if row and (type(revision) is not int or revision < 1):
        raise ValueError('invalid_queue_revision')
    raw = json.loads(payload, object_pairs_hook=_unique)
    if not isinstance(raw, dict) or 'nodes' not in raw:
        raise ValueError('missing_queue_nodes')
    state = _STATE.validate_json(payload, strict=True)
    _check_fields(raw, _STATE.dump_python(state, mode='json'))
    records = {'dispatch': view['dispatch'], 'admission': view['inbox'], 'board': view['board']}
    for kind, record in records.items():
        if record is not None and (record.get('run_id') != f'train-{kind}:{target}'
                                   or type(record.get('revision')) is not int or record['revision'] < 0):
            raise ValueError('snapshot_identity_mismatch')
    records['tail'] = {'revision': view['reservation_revision'], 'selection': view['tail_selection']}
    return revision, state, records


def _deferred(state: FleetState, records, target: str) -> dict[str, RunNode]:
    inbox = records['admission']
    cars = _DEFERRED.validate_json(json.dumps(inbox['cars'], allow_nan=False), strict=True)
    _check_fields(inbox['cars'], _DEFERRED.dump_python(cars, mode='json'))
    if any(key != node.run_id or node.status != 'completed' for key, node in cars.items()):
        raise ValueError('invalid_deferred_source')
    if cars:
        # A deferred completion overlays a pending node only at retirement. Validate without draining it.
        originals = {node.run_id: node for node in state.nodes}
        for key, completion in cars.items():
            old = originals.get(key)
            if (not old or old.status != 'pending' or old.placeholder or not completion.car
                    or replace(old, status='completed', car=completion.car) != completion
                    or (old.car and old.car != completion.car)):
                raise ValueError('deferred_source_changed')
        plan_queue((cars.get(n.run_id, n) for n in state.nodes), target=target, max_pack_size=state.max_pack_size)
    return cars


def _landing(node):
    external = node.external_landing
    if external and (node.landing_sha or node.promotion_run_id):
        raise ValueError('ambiguous_landing_proof')
    if not external and not node.landing_sha and not node.promotion_run_id:
        return None
    return {'landing_sha': external.landing_sha if external else node.landing_sha,
            'promotion_run_id': (external.promotion_run_id or None) if external else node.promotion_run_id}


def _entry(node, ids, deferred):
    # A queue key can be an unbound placeholder. Never infer a Run or a Workflow declaration.
    disposition = 'archive' if node.status in _ARCHIVE else 'legacy_unresolved'
    if node.status == 'completed':
        disposition = 'reconcile_required'
    return {'legacy_run_id': node.run_id, 'node_id': ids[node.run_id], 'generation': 1, 'run_id': None,
            'status': node.status, 'placeholder': node.placeholder, 'disposition': disposition,
            'after': [ids[key] for key in node.after], 'priority': node.priority, 'no_pack': node.no_pack,
            'deferred': deferred is not None, 'lineage_digest': digest(asdict(node)),
            'deferred_pin': {'tag': deferred.car.fixed_tag, 'head': deferred.car.head} if deferred else None,
            'observed_landing': _landing(node),
            'observed_pin': {'tag': node.car.fixed_tag, 'head': node.car.head} if node.car else None}


def _blockers(state, records, entries):
    reasons = {entry['disposition'] for entry in entries if entry['disposition'] != 'archive'}
    dispatch = records['dispatch']
    if dispatch and dispatch.get('phase') not in {'completed', 'released'}:
        reasons.add('post_smoke_failed' if dispatch.get('phase') == 'post_smoke_failed' else 'dispatch_unresolved')
    if records['tail']['selection'] is not None:
        reasons.add('tail_unresolved')
    elif records['tail']['revision']:
        reasons.add('tail_history_review')
    if records['board']['revision'] or records['board']['nodes']:
        reasons.add('existing_board')
    if state.paused:
        reasons.add('paused')
    if any(entry['deferred'] for entry in entries):
        reasons.add('deferred_admission')
    return sorted(reasons)


def _project(target, revision, state, records):
    nodes = state.nodes
    deferred = _deferred(state, records, target)
    plan_queue(nodes, target=target, max_pack_size=state.max_pack_size)
    ids = {node.run_id: digest(['legacy-train/v1', target, node.run_id])[:32] for node in nodes}
    if len(set(ids.values())) != len(nodes):
        raise ValueError('mapping_collision')
    entries = [_entry(node, ids, deferred.get(node.run_id)) for node in nodes]
    dispatch = records['dispatch']
    if dispatch and dispatch.get('target') != target:
        raise ValueError('dispatch_target_mismatch')
    return {'target': target, 'revision': revision, 'paused': state.paused, 'max_pack_size': state.max_pack_size,
            'queue_count': len(state.nodes), 'deferred_count': len(deferred), 'entries': entries,
            'archived_count': sum(entry['disposition'] == 'archive' for entry in entries),
            'component_digests': {k: digest(v) if v else None for k, v in records.items()},
            'state_digest': digest(asdict(state)), 'blockers': _blockers(state, records, entries)}


def preview_migration(snapshot: Path, *, snapshot_sha256: str, target: str) -> dict:
    """Inspect a trusted, quiescent backup, not a Profile. A preview can never authorize cutover."""
    if target not in {'develop', 'main'}:
        raise ValueError('invalid_target')
    path = snapshot.absolute()
    version = _check_copy(path, snapshot_sha256)
    view = QueueStorage(Database(path), target).snapshot(require_schema=True, migration_version=version)
    report = _project(target, *_inventory(view, target))
    _check_copy(path, snapshot_sha256)
    report.update(snapshot_sha256=snapshot_sha256, schema_version=version, cutover_allowed=False)
    return {**report, 'manifest_digest': digest(report)}


def _component(conn, key, default):
    rows = conn.execute('SELECT revision, snapshot_json FROM main.run_state WHERE run_id = ?', (key,)).fetchall()
    if not rows:
        return default
    (revision, payload), = rows
    record = json.loads(payload, object_pairs_hook=_unique)
    if not isinstance(record, dict) or record.get('run_id') != key or record.get('revision') != revision:
        raise ValueError('source_component_mismatch')
    return record


def _current_queue(conn, target):
    rows = conn.execute('SELECT revision, state_json FROM main.train_queue WHERE target = ?', (target,)).fetchall()
    if len(rows) != 1:
        raise ValueError('source_queue_required')
    # No tail history is eligible for an archive-only rehearsal. Never infer a missing selection.
    if _component(conn, 'train-tail:' + target, None) is not None:
        raise ValueError('tail_history_review')
    inbox = 'train-admission:' + target
    board = 'train-board:' + target
    view = {'queue': rows[0], 'dispatch': _component(conn, 'train-dispatch:' + target, None),
            'inbox': _component(conn, inbox, {'run_id': inbox, 'revision': 0, 'cars': {}}),
            'board': _component(conn, board, {'run_id': board, 'revision': 0, 'nodes': []}),
            'reservation_revision': 0, 'tail_selection': None}
    return _project(target, *_inventory(view, target))


def _operations(conn, target, expected):
    rows = conn.execute('SELECT operation_id, pending, intent_json, outcome_json '
                        'FROM main.train_migration_operations WHERE target = ?', (target,))
    intents, outcomes, seen = [], [], set()
    for key, pending, request, response in rows:
        if type(pending) is not int or pending != 0 or response is None:
            raise ValueError('pending_write')
        intent = json.loads(request, object_pairs_hook=_unique)
        outcome = json.loads(response, object_pairs_hook=_unique)
        if (not isinstance(intent, dict) or not isinstance(outcome, dict) or key in seen
                or intent.get('operation_id') != key or outcome.get('operation_id') != key):
            raise ValueError('journal_operation_mismatch')
        if outcome.get('status') not in ('confirmed', 'not_written'):
            raise ValueError('pending_write')
        seen.add(key)
        intents.append(intent)
        outcomes.append(outcome)
    if len(seen) != expected:
        raise ValueError('journal_coverage_mismatch')
    return intents, outcomes


def _journal(conn, target, report, version):
    headers = conn.execute('SELECT source_id, repository, snapshot_sha256, journal_revision, operation_count, '
                           'complete, deliveries_json, landings_json FROM main.train_migration_journal '
                           'WHERE target = ?', (target,)).fetchall()
    if len(headers) != 1:
        raise ValueError('journal_header_required')
    identity, repo, checksum, revision, count, complete, deliveries, landings = headers[0]
    if type(complete) is not int or complete != 1:
        raise ValueError('incomplete_journal')
    intents, outcomes = _operations(conn, target, count)
    report.update(snapshot_sha256=checksum, schema_version=version, cutover_allowed=False)
    scope = dict(repository=repo, target=target, manifest_digest=digest(report))
    pin = dict(scope, source_id=identity, revision=report['revision'], journal_revision=revision,
               operation_count=count, journal_complete=True, pending_writes=0)
    bundle = dict(scope, intents=intents, outcomes=outcomes,
                  deliveries=json.loads(deliveries, object_pairs_hook=_unique),
                  landings=json.loads(landings, object_pairs_hook=_unique))
    return pin, bundle


@dataclass(frozen=True)
class SQLiteObservation:
    """Read the synthetic export contract, never initialize a Profile or create journal tables.

    The trusted connector must open the supplied mode=ro URI on a new private connection.
    Each call owns that connection and sees one committed generation across every query.
    """

    path: Path
    connect: Callable[[str], sqlite3.Connection]

    def read(self, target: str) -> tuple[dict, dict]:
        if target not in {'develop', 'main'} or not self.path.is_absolute() or not self.path.is_file():
            raise ValueError('invalid_migration_source')
        with closing(self.connect(self.path.as_uri() + '?mode=ro&cache=private')) as conn:
            if conn.in_transaction:
                raise ValueError('fresh_reader_required')
            conn.execute('PRAGMA query_only=ON')
            conn.execute('PRAGMA trusted_schema=OFF')
            conn.execute('PRAGMA read_uncommitted=OFF')
            conn.execute('BEGIN')
            main, = conn.execute('PRAGMA database_list').fetchall()
            if not main[2] or not self.path.samefile(main[2]):
                raise ValueError('source_database_mismatch')
            version = inspect_version(conn, target)
            report = _current_queue(conn, target)
            return _journal(conn, target, report, version)
