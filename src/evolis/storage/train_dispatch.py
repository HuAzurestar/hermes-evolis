"""Atomic local handoff from a prepared train pack to native promotion."""

import json
import sqlite3
from contextlib import closing
from typing import Any

from .database import Database
from .state import append_audit, load_run, save_run
from .train_events import train_transaction

__all__ = ['DispatchIndex', 'QueueChanged', 'admissions', 'commit_assembly', 'commit_board', 'commit_selection',
           'commit_automatic', 'commit_start', 'commit_handoff', 'commit_isolation', 'defer_admission', 'retire_tail']


class QueueChanged(RuntimeError):
    """The operator was looking at a superseded queue revision."""


def admissions(conn, target):
    key = 'train-admission:' + target
    return load_run(conn, key) or {'run_id': key, 'revision': 0, 'cars': {}}


def _save(conn, inbox):
    if not save_run(conn, {**inbox, 'revision': inbox['revision'] + 1}):
        raise QueueChanged('Concurrent train admission')


def defer_admission(conn, target, dispatch, node):
    inbox = admissions(conn, target)
    cars = inbox['cars']
    key = node['run_id']
    if key in {source['run_id'] for source in dispatch['sources']}:
        raise QueueChanged('Cannot replace a reserved source')
    if key in cars:
        if cars[key] != node:
            raise QueueChanged('Conflicting delivery for a deferred source')
        return
    car = node['car']
    if any(saved['car']['branch'] == car['branch'] for saved in cars.values()):
        raise QueueChanged('Duplicate deferred branch')
    cars[key] = node
    _save(conn, inbox)
    append_audit(conn, 'merge_train.admitted', actor='merge-train', details={
        'target': target, 'source': key, 'tag': car['fixed_tag'], 'head': car['head'], 'pack_id': dispatch['pack_id'],
    })


def _drain_admissions(conn: sqlite3.Connection, target: str, payload: str) -> str:
    """Apply accepted pins in the same transaction as retirement, never before it."""
    inbox = admissions(conn, target)
    if not inbox['cars']:
        return payload
    state = json.loads(payload)
    nodes = {node['run_id']: node for node in state['nodes']}
    for key, completed in inbox['cars'].items():
        old = nodes.get(key)
        if not old or old['status'] != 'pending' or old['placeholder']:
            raise QueueChanged('Deferred source changed')
        if old['car'] is not None and old['car'] != completed['car']:
            raise QueueChanged('Deferred pin changed')
        old.update(status='completed', car=completed['car'])
    _save(conn, {**inbox, 'cars': {}})
    return json.dumps(state, allow_nan=False)


def commit_selection(conn, selection):
    """Commit once in the queue owner's revision-fenced transaction, without reserving dispatch."""
    key = selection['operation_id']
    identity = 'train-selection:' + key
    preview = load_run(conn, 'train-operation:' + key)
    receipt = (preview or {}).get('receipt', {})
    if (receipt.get('action') != 'preview' or receipt.get('status') != 'succeeded'
            or receipt.get('resource_ref') != selection['plan_id']
            or receipt.get('committed_revision') != selection['revision']):
        raise QueueChanged('stale_preview')
    if previous := load_run(conn, identity):
        if previous['selection'] != selection:
            raise QueueChanged('selection_conflict')
        return previous['selection']
    if tail := selection.get('tail'):
        pointer = 'train-tail:' + selection['target']
        old = load_run(conn, pointer) or {'run_id': pointer, 'revision': 0}
        _save(conn, {**old, 'fence': tail['fence'], 'operation_id': key})
    if not save_run(conn, {'run_id': identity, 'revision': 0, 'selection': selection}):
        raise QueueChanged('selection_conflict')
    append_audit(conn, 'merge_train.selection_claimed', actor=selection['pack_run_id'], details=selection)
    return selection


def retire_tail(conn, selection, revision, cancellation):
    """Tombstone the pointer, retaining immutable selection and assembly records."""
    key = 'train-tail:' + selection['target']
    pointer = load_run(conn, key)
    if (not pointer or pointer['revision'] != revision or pointer['operation_id'] != selection['operation_id']
            or pointer['fence'] != selection['tail']['fence']):
        raise QueueChanged('tail_reservation_changed')
    _save(conn, {**pointer, 'operation_id': None})
    append_audit(conn, 'merge_train.tail_released', actor='merge-train', run_id=key, details={
        'operation_id': selection['operation_id'], 'pack_run_id': selection['pack_run_id'],
        'cancel_revision': cancellation, 'reservation_revision': revision + 1, 'fence': pointer['fence'],
    })


def commit_isolation(conn, receipt):
    """The queue owner has already advanced the exact source inside this transaction."""
    owner = receipt['pack_run_id']
    identity = 'train-disposition:' + owner
    if load_run(conn, identity):
        raise QueueChanged('attempt_already_superseded')
    _save(conn, {'run_id': identity, 'revision': 0, 'receipt': receipt})
    append_audit(conn, 'merge_train.attempt_superseded', actor=owner, run_id=identity, details=receipt)


def commit_assembly(conn, receipt):
    """Freeze the local Git checkpoint only; no pack manifest or dispatch entry."""
    key = 'train-assembly:' + receipt['pack_run_id']
    if load_run(conn, key) or not save_run(conn, {'run_id': key, 'revision': 0, 'assembly': receipt}):
        raise QueueChanged('assembly_already_recorded')
    event = 'merge_train.assembly_conflict' if receipt['status'] == 'conflict_for_triage' else 'merge_train.assembled'
    append_audit(conn, event, actor=receipt['pack_run_id'], run_id=key, details=receipt)


def commit_handoff(conn, manifest):
    """A single content address per native Pack Run; no cache pointer or promotion reservation."""
    owner = 'train-handoff:' + manifest['pack_run_id']
    key = 'train-pack:' + manifest['pack_id']
    pointer = {k: manifest[k] for k in ('pack_id', 'target', 'manifest_digest', 'operation_id')}
    previous, saved = load_run(conn, owner), load_run(conn, key)
    if previous is not None or saved is not None:
        if (previous != dict(pointer, run_id=owner, revision=0)
                or saved != dict(manifest, run_id=key, revision=0)):
            raise QueueChanged('handoff_conflict')
        return
    _record(conn, key, manifest, 'native_pack_prepared')
    _record(conn, owner, pointer, 'native_pack_indexed')


def _link_start(conn, run_id, operation):
    link = 'train-start-run:' + run_id
    if load_run(conn, link):
        raise QueueChanged('start_run_conflict')
    _save(conn, {'run_id': link, 'revision': 0, 'operation_id': operation})


def commit_start(conn, entry, previous):
    """Write under QueueStorage's immediate lock. Slots survive cancellation and restart."""
    request = entry['request']
    operation = request['operation_id']
    identity = 'train-start:' + operation
    slot = f"train-start-slot:{request['node_id']}:{request['generation']}"
    owner = load_run(conn, slot)
    current = load_run(conn, identity)
    if current and not previous and current['entry']['request'] == request:
        return current['entry']
    if previous is None:
        if owner or current:
            raise QueueChanged('start_conflict')
        _save(conn, {'run_id': slot, 'revision': 0, 'operation_id': operation})
    elif not owner or owner['operation_id'] != operation or not current or current['entry'] != previous:
        raise QueueChanged('start_changed')
    if entry['observation'] and not (previous and previous['observation']):
        _link_start(conn, entry['observation']['run_id'], operation)
    revision = current['revision'] if current else 0
    _save(conn, {'run_id': identity, 'revision': revision, 'entry': entry})
    append_audit(conn, 'merge_train.start_recorded', actor=request['actor_digest'], details=entry)
    return entry


def commit_board(conn, board, record):
    """The train snapshot owner publishes board and operation in the caller's transaction."""
    if not board['run_id'].startswith('train-board:') or not record['run_id'].startswith('train-operation:'):
        raise ValueError('Invalid train record identity')
    _save(conn, board)
    if not save_run(conn, record):
        raise QueueChanged('idempotency_conflict')
    append_audit(conn, 'merge_train.board_changed', actor=record['actor'], details=record['receipt'])


def _verify_selection(conn, manifest, stamp, epoch):
    target = manifest['target']
    owner = manifest['pack_run_id']
    pointer = load_run(conn, 'train-handoff:' + owner)
    saved = load_run(conn, 'train-selection:' + manifest['operation_id'])
    board = load_run(conn, 'train-board:' + target)
    revision = manifest['queue_revision'] + epoch + admissions(conn, target)['revision']
    if (not stamp or stamp['run_id'] != owner or not saved or not board or not pointer
            or pointer['manifest_digest'] != manifest['manifest_digest'] or pointer['pack_id'] != manifest['pack_id']
            or saved['selection']['pack_run_id'] != owner or saved['selection'].get('tail')
            or revision + board['revision'] != saved['selection']['revision']):
        raise QueueChanged('native_pack_superseded')


def _check_fleet_lock(conn, target):
    # Historical rehearsal databases precede fleet reservations.
    if (conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='train_locks'").fetchone()
            and conn.execute('SELECT 1 FROM train_locks WHERE repository = ? AND target = ?',
                             ('HuAzurestar/hermes-evolis', target)).fetchone()):
        raise QueueChanged('target_reserved')


def _check_edit(conn, target, expected):
    board = load_run(conn, 'train-board:' + target)
    edit = board.get('last_edit', 0) if board else 0
    if expected != edit and (board or expected is not None):
        raise QueueChanged('train_board_changed')


class DispatchIndex:
    def __init__(self, database: Database) -> None:
        self.database = database

    def pack(self, pack_id: str) -> dict[str, Any] | None:
        return self._read('train-pack:' + pack_id)

    def latest_pack(self, key: str) -> dict[str, Any] | None:
        pointer = self._read('train-pack-cache:' + key)
        return self.pack(pointer['pack_id']) if pointer else None

    def current(self, target: str) -> dict[str, Any] | None:
        row = self._read('train-dispatch:' + target)
        return row if row and row['phase'] not in {'completed', 'released'} else None

    def last_dispatch(self, target: str) -> dict[str, Any] | None:
        return self._read('train-dispatch:' + target)

    def outcome(self, pack_id: str) -> dict[str, Any] | None:
        return self._read('train-outcome:' + pack_id)

    def _read(self, identity: str) -> dict[str, Any] | None:
        path = self.database.path
        if not path.is_file():
            return None
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as conn:
            return load_run(conn, identity)

    def record_pack(self, pack_id: str, manifest: dict[str, Any], *, cache_key: str | None = None) -> None:
        with train_transaction(self.database, manifest.get('target')) as conn:
            conn.execute('BEGIN IMMEDIATE')
            identity = 'train-pack:' + pack_id
            if load_run(conn, identity) is not None:
                raise QueueChanged('Train pack already has a manifest')
            _record(conn, identity, manifest, 'pack_prepared')
            if cache_key is not None:
                pointer = 'train-pack-cache:' + cache_key
                previous = load_run(conn, pointer)
                revision = previous['revision'] + 1 if previous else 0
                _record(conn, pointer, {'pack_id': pack_id, 'target': manifest['target']},
                        'pack_cached', revision=revision)

    def dispatch(self, target: str, revision: int, manifest: dict[str, Any], *,
                 pack_checkout: dict | None = None, unchanged=None) -> dict[str, Any]:
        return self._dispatch(target, revision, manifest, (pack_checkout, unchanged), None)

    def dispatch_single(self, target: str, revision: int, manifest: dict[str, Any], *,
                        board_edit: int) -> dict[str, Any]:
        return self._dispatch(target, revision, manifest, (None, None), board_edit)

    def _dispatch(self, target, revision, manifest, native, board_edit):
        pack_checkout, unchanged = native
        with train_transaction(self.database, target) as conn:
            conn.execute('BEGIN IMMEDIATE')
            _check_fleet_lock(conn, target)
            auto = load_run(conn, 'train-auto:' + target) or {}
            if auto.get('active') and auto.get('pack_id') != manifest['pack_id']:
                raise QueueChanged('target_reserved')
            identity = 'train-dispatch:' + target
            active = load_run(conn, identity)
            if active is not None and active['phase'] not in {'completed', 'released'}:
                pinned = load_run(conn, 'train-pack:' + manifest['pack_id'])
                if (pinned == manifest and active['pack_id'] == manifest['pack_id']
                        and active.get('pack_checkout') == pack_checkout
                        and active['queue_revision'] == revision and active['phase'] == 'pending_promotion'):
                    return active
                raise QueueChanged('A different promotion dispatch is still reserved for this target')
            row = conn.execute('SELECT revision FROM train_queue WHERE target = ?', (target,)).fetchone()
            if row is None or row[0] != revision:
                raise QueueChanged('Train queue changed before dispatch reservation')
            pinned = load_run(conn, 'train-pack:' + manifest['pack_id'])
            if (pinned != manifest or manifest['target'] != target or manifest.get('queue_revision') != revision
                    or load_run(conn, 'train-outcome:' + manifest['pack_id'])):
                raise QueueChanged('Train pack manifest changed before dispatch reservation')
            snapshot = {**manifest, 'queue_revision': revision, 'phase': 'pending_promotion'}
            sequence = active['revision'] + 1 if active else 0
            if pack_checkout is not None or 'pack_run_id' in manifest:
                _verify_selection(conn, manifest, pack_checkout, sequence)
                if unchanged is None or unchanged() is not True:
                    raise QueueChanged('native_pack_superseded')
                snapshot['pack_checkout'] = pack_checkout
            elif target == 'develop':
                _check_edit(conn, target, board_edit)
                if board_edit is not None:
                    snapshot['board_edit'] = board_edit
            return _record(conn, identity, snapshot, 'dispatch_reserved', revision=sequence)

    def release_unbound(self, target: str, pack_id: str, revision: int) -> dict[str, Any]:
        """Retire only an exact reservation that no promotion Run has claimed."""
        return self.release_pending(target, pack_id, revision, owner=None)

    def release_pending(self, target: str, pack_id: str, revision: int, *, owner: str | None) -> dict[str, Any]:
        """Compare the exact owner, which the workflow must verify before calling."""
        with train_transaction(self.database, target) as conn:
            conn.execute('BEGIN IMMEDIATE')
            identity = 'train-dispatch:' + target
            active = load_run(conn, identity)
            if (not active or active['pack_id'] != pack_id or active['phase'] != 'pending_promotion'
                    or active.get('promotion_run_id') != owner):
                raise QueueChanged('Only the exact unbound reservation or verified cancelled owner can be released')

            row = conn.execute('SELECT state_json FROM train_queue WHERE target = ?', (target,)).fetchone()
            updated = conn.execute(
                'UPDATE train_queue SET revision = revision + 1, state_json = ? WHERE target = ? AND revision = ?',
                (_drain_admissions(conn, target, row[0]), target, revision),
            )
            if updated.rowcount != 1:
                raise QueueChanged('Train queue changed before dispatch release')
            released = _record(conn, identity, {**active, 'phase': 'released', 'queue_revision': revision + 1},
                               'dispatch_released', revision=active['revision'] + 1)
            if 'pack_checkout' in active:
                _record(conn, 'train-released:' + pack_id, released, 'native_release_receipt')
            return released

    def bind(self, target: str, pack_id: str, promotion_run_id: str, *, expected=None,
             recheck=None) -> dict[str, Any]:
        with train_transaction(self.database, target) as conn:
            conn.execute('BEGIN IMMEDIATE')
            identity = 'train-dispatch:' + target
            active = load_run(conn, identity)
            if not active or active['pack_id'] != pack_id or active['phase'] != 'pending_promotion':
                raise QueueChanged('No current dispatch reservation for this pack')
            row = conn.execute('SELECT revision FROM train_queue WHERE target = ?', (target,)).fetchone()
            if row is None or row[0] != active['queue_revision']:
                raise QueueChanged('The queue changed after dispatch; the pack cannot be claimed')
            if ('pack_checkout' in active or expected is not None) and (
                    active != expected or recheck is None or recheck() is not True):
                raise QueueChanged('native_reservation_changed')
            if bound := active.get('promotion_run_id'):
                if bound != promotion_run_id:
                    raise QueueChanged('This dispatch already belongs to another promotion Run')
                return active
            if 'board_edit' in active:
                _check_edit(conn, target, active['board_edit'])
            bound = {**active, 'revision': active['revision'] + 1, 'promotion_run_id': promotion_run_id}
            if not save_run(conn, bound):
                raise QueueChanged('Train dispatch binding was not committed')
            append_audit(conn, 'merge_train.dispatch_bound', actor='merge-train', run_id=identity,
                         details={'pack_id': pack_id, 'promotion_run_id': promotion_run_id})
            return bound

    @staticmethod
    def replay_outcome(previous: dict, active: dict, smoke: dict) -> dict:
        """Compare the entire reservation, not just the owner and a smoke result."""
        phase = 'completed' if smoke.get('status') == 'passed' else 'post_smoke_failed'
        expected = dict(active, run_id='train-outcome:' + active['pack_id'], revision=0,
                        queue_revision=active['queue_revision'] + 1, phase=phase, smoke=smoke)
        if 'dispatch_revision' in previous:
            expected['dispatch_revision'] = active['revision']
        if (active.get('phase') != 'pending_promotion' or active.get('run_id') != 'train-dispatch:' + active['target']
                or not active.get('promotion_run_id') or expected != previous):
            raise QueueChanged('A different landing outcome is already committed for the pack')
        return previous

    def finish(self, active: dict[str, Any], queue_state: str, smoke: dict[str, Any]) -> dict[str, Any]:
        """Commit exact terminal smoke evidence and the corresponding queue update together."""
        target, pack_id = active['target'], active['pack_id']
        if smoke.get('status') not in {'passed', 'failed'} or smoke.get('fixed_tag') != active['version']:
            raise ValueError('Missing terminal smoke for the fixed train tag')
        phase = 'completed' if smoke['status'] == 'passed' else 'post_smoke_failed'
        with train_transaction(self.database, target) as conn:
            conn.execute('BEGIN IMMEDIATE')
            outcome_id = 'train-outcome:' + pack_id
            if previous := load_run(conn, outcome_id):
                return self.replay_outcome(previous, active, smoke)
            identity = 'train-dispatch:' + target
            if active['phase'] != 'pending_promotion' or load_run(conn, identity) != active:
                raise QueueChanged('Train reservation changed before landing completion')
            changed = conn.execute(
                'UPDATE train_queue SET revision = revision + 1, state_json = ? WHERE target = ? AND revision = ?',
                (_drain_admissions(conn, target, queue_state), target, active['queue_revision']),
            )
            if changed.rowcount != 1:
                raise QueueChanged('Train queue changed before landing completion')
            result = {**active, 'phase': phase, 'smoke': smoke, 'queue_revision': active['queue_revision'] + 1}
            _record(conn, identity, result, phase, revision=active['revision'] + 1)
            return _record(conn, outcome_id, dict(result, dispatch_revision=active['revision']), 'landing_outcome')

    def recover(self, active: dict[str, Any], revision: int, queue_state: str,
                rollback: dict[str, str]) -> dict[str, Any]:
        target = active['target']
        identity = 'train-dispatch:' + target
        with train_transaction(self.database, target) as conn:
            conn.execute('BEGIN IMMEDIATE')
            if active['phase'] != 'post_smoke_failed' or load_run(conn, identity) != active:
                raise QueueChanged('Failed dispatch changed before rollback reconciliation')
            changed = conn.execute(
                'UPDATE train_queue SET revision = revision + 1, state_json = ? WHERE target = ? AND revision = ?',
                (_drain_admissions(conn, target, queue_state), target, revision),
            )
            if changed.rowcount != 1:
                raise QueueChanged('Train queue changed before rollback reconciliation')
            receipt = {**active, 'phase': 'released', 'rollback': rollback, 'queue_revision': revision + 1}
            _record(conn, identity, receipt, 'rollback_reconciled', revision=active['revision'] + 1)
            return _record(conn, 'train-recovery:' + active['pack_id'], receipt, 'rollback_outcome')


def commit_automatic(conn, record):
    if not save_run(conn, record):
        raise QueueChanged('stale_automatic_step')
    append_audit(conn, 'merge_train.automatic', actor='daemon', run_id=record['run_id'], details=record)
    return record


def _record(conn: sqlite3.Connection, identity: str, manifest: dict[str, Any], event: str,
            *, revision: int = 0) -> dict[str, Any]:
    snapshot = {**manifest, 'run_id': identity, 'revision': revision}
    if not save_run(conn, snapshot):
        raise QueueChanged('Train dispatch state was not committed')
    append_audit(conn, 'merge_train.' + event, actor='merge-train', run_id=identity,
                 details={'pack_id': manifest['pack_id'], 'target': manifest['target']})
    return snapshot
