"""Offline inventory of a detached legacy queue. No upgrade, binding or writer path."""

import hashlib
import json
from dataclasses import asdict, replace
from pathlib import Path

from pydantic import TypeAdapter

from evolis.storage.database import Database
from evolis.storage.train_queue import QueueStorage
from evolis.workflows.merge_train.fleet import FleetState
from evolis.workflows.merge_train.queue import RunNode, plan_queue

from .graph import digest

__all__ = ['preview_migration']

_SCHEMA = 3
_STATE = TypeAdapter(FleetState)
_DEFERRED = TypeAdapter(dict[str, RunNode])
_ARCHIVE = {'landed', 'ejected', 'replaced'}


def _check_copy(path: Path, expected: str) -> None:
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
        if int.from_bytes(header[60:64], 'big') != _SCHEMA:
            raise ValueError('unsupported_snapshot_schema')
        checksum.update(header)
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            checksum.update(block)
    if checksum.hexdigest() != expected:
        raise ValueError('snapshot_changed')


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


def _inventory(path, target):
    view = QueueStorage(Database(path), target).snapshot(require_schema=True)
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
    _check_copy(path, snapshot_sha256)
    report = _project(target, *_inventory(path, target))
    _check_copy(path, snapshot_sha256)
    report.update(snapshot_sha256=snapshot_sha256, schema_version=_SCHEMA, cutover_allowed=False)
    return {**report, 'manifest_digest': digest(report)}
