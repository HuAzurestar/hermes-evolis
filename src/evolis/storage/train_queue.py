"""Revisioned train queue storage, separate from engine Run snapshots."""

import json
import sqlite3
from collections.abc import Callable
from contextlib import closing

from .database import Database
from .state import append_audit, load_run
from .train_dispatch import (
    QueueChanged,
    admissions,
    commit_assembly,
    commit_board,
    commit_handoff,
    commit_isolation,
    commit_selection,
    commit_start,
    defer_admission,
    retire_tail,
)
from .train_events import train_transaction
from .train_snapshot import inspect_version

__all__ = ['QueueChanged', 'QueueStorage']


def _empty():
    return {'revision': 0, 'queue': None, 'dispatch': None, 'inbox': {}, 'board': {'nodes': []}, 'epoch': 0,
            'tail_selection': None, 'reservation_revision': 0, 'tail_holder': None}


def _retired_tail(tail, dispatch, fence):
    if (tail and dispatch and dispatch['phase'] == 'completed'
            and tail['fence'] == [fence[0] - 1, fence[1] - 1, fence[2]]):
        return tail['operation_id']
    return None


def _snapshot(conn, target):
    row = conn.execute('SELECT revision, state_json FROM train_queue WHERE target = ?', (target,)).fetchone()
    inbox = admissions(conn, target)
    dispatch = load_run(conn, 'train-dispatch:' + target)
    key = 'train-board:' + target
    board = load_run(conn, key) or {'run_id': key, 'revision': 0, 'nodes': []}
    epoch = dispatch['revision'] + 1 if dispatch else 0
    revision = (row[0] if row else 0) + inbox['revision'] + epoch + board['revision']
    # Only additive admissions and preview receipts may move independently of a frozen tail.
    fence = [row[0] if row else 0, epoch, board.get('last_edit', 0)]
    tail = load_run(conn, 'train-tail:' + target)
    holder = tail['operation_id'] if tail and tail['fence'] == fence else None
    saved = load_run(conn, 'train-selection:' + holder) if holder else None
    if holder and (not saved or saved['selection']['operation_id'] != holder
                   or saved['selection']['tail']['fence'] != fence):
        raise QueueChanged('missing_tail_selection')
    return {'revision': revision, 'queue': row, 'dispatch': dispatch, 'inbox': inbox, 'board': board,
            'tail_selection': saved['selection'] if saved else None,
            'reservation_revision': tail['revision'] if tail else 0,
            'previous_tail_operation_id': _retired_tail(tail, dispatch, fence),
            'epoch': epoch, 'tail_fence': fence, 'tail_holder': holder}


def _selection_dispatch(conn, record, active):
    selection = (record or {}).get('selection')
    if not selection:
        return None
    pointer = load_run(conn, 'train-handoff:' + selection['pack_run_id'])
    if not pointer or pointer['operation_id'] != selection['operation_id']:
        return None
    pack = pointer['pack_id']
    row = active if active and active['pack_id'] == pack else None
    for prefix in ('train-recovery:', 'train-outcome:', 'train-released:'):
        if row:
            break
        row = load_run(conn, prefix + pack)
    if row and any(row.get(k) != pointer[k] for k in ('pack_id', 'target', 'operation_id', 'manifest_digest')):
        raise QueueChanged('dispatch_identity_changed')
    return row


def _isolate(row, receipt):
    revision, payload = row
    state = json.loads(payload)
    suspect = receipt['suspect']
    key = suspect['source_run_id']
    nodes = {n['run_id']: n for n in state['nodes']}
    rest = [c['source_run_id'] for c in receipt['remaining_cars']]
    if not rest or rest != receipt['remaining_source_run_ids'] or key in rest:
        raise QueueChanged('invalid_remainder')
    node = nodes.get(key)
    if (state['paused'] or revision != receipt['queue_revision'] or not node or node['status'] != 'completed'
            or node['car']['fixed_tag'] != suspect['fixed_tag'] or node['car']['head'] != suspect['head_sha']
            or any(key in nodes[k]['after'] for k in receipt['remaining_source_run_ids'])):
        raise QueueChanged('unsafe_isolation')
    node['status'] = 'ejected'
    return json.dumps(state, allow_nan=False)


def _guard_starts(conn, before, nodes):
    updated = {n['node_id']: n for n in nodes}
    for node in before:
        key = node['node_id']
        replacement = updated.get(key)
        if replacement == node:
            continue
        slot = load_run(conn, f"train-start-slot:{key}:{node['generation']}")
        _check_start(conn, slot, replacement)


def _check_start(conn, slot, replacement):
    if replacement and replacement['run_id']:
        link = load_run(conn, 'train-start-run:' + replacement['run_id'])
        if link and (not slot or link['operation_id'] != slot['operation_id']):
            raise QueueChanged('start_run_conflict')
    if slot:
        record = load_run(conn, 'train-start:' + slot['operation_id'])
        if not record or not _allowed_edit(record['entry'], replacement):
            raise QueueChanged('start_protected')


def _allowed_edit(entry, replacement):
    if entry['phase'] == 'cancelled':
        return not replacement or replacement['generation'] > entry['request']['generation']
    # A reported ID is not a verified creation. A read-only check cannot authorize this transaction.
    return False


class QueueStorage:
    def __init__(self, database: Database, target: str) -> None:
        if target not in {'develop', 'main'}:
            raise ValueError('Invalid train target')
        self.database = database
        self.target = target

    def read(self, *, detail: bool | Callable[[sqlite3.Connection], dict | None] = False,
             identity: str = '', require_schema: bool = False, handoff=None, migration_version: int | None = None):
        """Read all requested components under one committed SQLite snapshot."""
        path = self.database.path
        if migration_version is None and not path.is_file():
            return _empty() if detail is True else None
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as conn:
            conn.execute('BEGIN')
            if migration_version is not None:
                conn.execute('PRAGMA query_only=ON')
                conn.execute('PRAGMA trusted_schema=OFF')
                inspect_version(conn, self.target, expected=migration_version)
            if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'train_queue'"
            ).fetchone():
                if identity or require_schema:
                    raise OSError('migration_required')
                return _empty() if detail is True else None
            return self._read_record(conn, identity, detail, handoff)

    def _read_record(self, conn, identity, detail: bool | Callable[[sqlite3.Connection], dict | None], handoff):
        if handoff is not None:
            return self._handoff(conn, *handoff, authorize=None)
        if not isinstance(detail, bool):
            return detail(conn)
        if identity:
            record = load_run(conn, identity)
            if detail:
                view = _snapshot(conn, self.target)
                return {'revision': view['revision'], 'record': record, 'tail_holder': view['tail_holder'],
                        'dispatch': _selection_dispatch(conn, record, view['dispatch'])}
            return record
        view = _snapshot(conn, self.target)
        return view if detail else view['queue']

    def _advance(self, conn, view, record, payload):
        choice = record['choice']
        previous = view['previous_tail_operation_id']
        if (self.target != 'develop' or not previous or previous != choice['previous_tail_operation_id']
                or view['epoch'] != choice['expected_target_epoch'] or view['inbox']['cars']
                or view['queue'][0] != choice['expected_queue_revision']):
            raise QueueChanged('stale_first_choice')
        preview = view['board'].get('last_preview')
        if preview and preview != previous:
            current = load_run(conn, 'train-selection:' + preview)
            if current and current['selection']['revision'] == view['revision']:
                raise QueueChanged('new_selection_claimed')
        changed = conn.execute(
            'UPDATE train_queue SET revision = revision + 1, state_json = ? WHERE target = ? AND revision = ?',
            (payload, self.target, view['queue'][0]),
        )
        if changed.rowcount != 1:
            raise QueueChanged('stale_queue')
        append_audit(conn, 'merge_train.queue_changed', actor=record['actor'], details={
            'operation': 'select_first', 'target': self.target, 'revision': view['queue'][0] + 1,
            'operation_id': record['receipt']['operation_id'], 'proof': choice,
        })

    def record_start(self, entry, *, previous):
        if self.target != 'develop':
            raise QueueChanged('invalid_start_target')
        with train_transaction(self.database, self.target) as conn:
            conn.execute('BEGIN IMMEDIATE')
            view = _snapshot(conn, self.target)
            if entry['observation'] and previous and not previous['observation'] and any(
                n['run_id'] == entry['observation']['run_id'] for n in view['board']['nodes']
            ):
                raise QueueChanged('start_run_conflict')
            if (entry['phase'] in {'reserved', 'unknown'} and not entry['cancel_requested']
                    and view['revision'] != entry['request']['expected_revision']):
                raise QueueChanged('stale_revision')
            return commit_start(conn, entry, previous)

    def publish(self, expected: int, nodes: list, record: dict, *, advance: str | None = None) -> dict:
        """Commit local DAG and operation together. No external action is implied."""
        with train_transaction(self.database, self.target) as conn:
            conn.execute('BEGIN IMMEDIATE')
            if previous := load_run(conn, record['run_id']):
                if previous['digest'] != record['digest']:
                    raise QueueChanged('idempotency_conflict')
                return previous['receipt']
            view = _snapshot(conn, self.target)
            if view['revision'] != expected:
                raise QueueChanged('stale_revision')
            board = view['board']
            _guard_starts(conn, board['nodes'], nodes)
            action = record['receipt']['action']
            if (action == 'select_first') != (advance is not None):
                raise QueueChanged('invalid_first_choice')
            if advance is not None:
                self._advance(conn, view, record, advance)
            if action == 'preview':
                board['last_preview'] = record['receipt']['operation_id']
            else:
                board['last_edit'] = board['revision'] + 1
            commit_board(conn, {**board, 'nodes': nodes}, record)
            return record['receipt']

    def claim_preview(self, selection: dict) -> dict:
        """A single owner per committed preview, separate from the promotion slot."""
        if self.target != 'develop' or selection['target'] != self.target:
            raise QueueChanged('invalid_selection_target')
        with train_transaction(self.database, self.target) as conn:
            conn.execute('BEGIN IMMEDIATE')
            view = _snapshot(conn, self.target)
            front = view['dispatch']
            busy = bool(front and front['phase'] not in {'completed', 'released'})
            if busy != bool(selection.get('tail')):
                raise QueueChanged('invalid_front')
            if tail := selection.get('tail'):
                holder = view['tail_holder']
                if tail['fence'] != view['tail_fence'] or holder not in (None, selection['operation_id']):
                    raise QueueChanged('tail_reservation_changed')
                if holder:
                    if view['tail_selection'] != selection:
                        raise QueueChanged('selection_conflict')
                    return selection
                if load_run(conn, 'train-selection:' + selection['operation_id']):
                    raise QueueChanged('stale_tail')
                if (not front or front['phase'] != 'pending_promotion' or not front.get('promotion_run_id')
                        or front['pack_id'] != tail['pack_id'] or front['promotion_run_id'] != tail['promotion_run_id']
                        or front.get('base_sha') != tail['base_sha'] or tail['base_sha'] != selection['base_sha']):
                    raise QueueChanged('invalid_front')
            if view['revision'] != selection['revision']:
                raise QueueChanged('stale_revision')
            return commit_selection(conn, selection)

    def retire_cancelled_tail(self, expected, checkpoint, revision: int, unchanged) -> bool:
        """Recheck the exact owner under the writer lock. Never edit the front or admissions."""
        with train_transaction(self.database, self.target) as conn:
            conn.execute('BEGIN IMMEDIATE')
            current = _snapshot(conn, self.target)
            selection = current['tail_selection']
            if (not selection or self.target != 'develop' or selection['target'] != self.target
                    or any(current[k] != expected[k] for k in ('tail_selection', 'reservation_revision', 'dispatch'))):
                return False
            owner = selection['pack_run_id']
            if load_run(conn, 'train-pack:' + owner):
                return False
            if (type(revision) is not int or revision <= 0
                    or load_run(conn, 'train-assembly:' + owner) != checkpoint or not unchanged()):
                return False
            retire_tail(conn, selection, current['reservation_revision'], revision)
            return True

    def isolate(self, selection, assembly, receipt, authorize):
        """Never rewrite a reserved front, deferred admission, or a different preview."""
        owner = selection['pack_run_id']
        with train_transaction(self.database, self.target) as conn:
            conn.execute('BEGIN IMMEDIATE')
            view = _snapshot(conn, self.target)
            front = view['dispatch']
            if (self.target != 'develop' or selection.get('tail') or view['tail_holder'] or view['inbox']['cars']
                    or (front and front['phase'] not in {'completed', 'released'})
                    or view['revision'] != selection['revision'] or not view['queue']
                    or any(receipt[k] != selection[k] for k in ('target', 'operation_id', 'pack_run_id',
                                                                'base_sha', 'revision', 'queue_revision'))):
                raise QueueChanged('stale_disposition')
            saved = load_run(conn, 'train-selection:' + selection['operation_id'])
            checkpoint = load_run(conn, 'train-assembly:' + owner)
            if (not saved or saved['selection'] != selection or not checkpoint or checkpoint['assembly'] != assembly
                    or load_run(conn, 'train-handoff:' + owner) or load_run(conn, 'train-pack:' + owner)
                    or receipt['suspect'] not in selection['cars']
                    or receipt['remaining_cars'] != [c for c in selection['cars'] if c != receipt['suspect']]):
                raise QueueChanged('changed_disposition_owner')
            payload = _isolate(view['queue'], receipt)
            authorize()
            changed = conn.execute(
                'UPDATE train_queue SET revision = revision + 1, state_json = ? WHERE target = ? AND revision = ?',
                (payload, self.target, selection['queue_revision']),
            )
            if changed.rowcount != 1:
                raise QueueChanged('stale_disposition')
            commit_isolation(conn, receipt)

    def checkpoint(self, selection: dict, receipt: dict) -> None:
        with train_transaction(self.database, self.target) as conn:
            conn.execute('BEGIN IMMEDIATE')
            view = _snapshot(conn, self.target)
            saved = load_run(conn, 'train-selection:' + selection['operation_id'])
            current = (view['tail_selection'] == selection if selection.get('tail')
                       else view['revision'] == selection['revision'])
            if (not current or not saved or saved['selection'] != selection or self.target != 'develop'
                    or any(receipt[k] != selection[k] for k in ('pack_run_id', 'operation_id', 'base_sha'))):
                raise QueueChanged('assembly_superseded')
            commit_assembly(conn, receipt)

    def handoff(self, selection, assembly, manifest, authorize=None):
        """Without a writer capability, use a single read-only snapshot, including both indexes."""
        if not self.database.path.is_file():
            raise QueueChanged('missing_handoff_store')
        if authorize is None:
            if not self.read(require_schema=True, handoff=(selection, assembly, manifest)):
                raise QueueChanged('missing_handoff_store')
            return
        with train_transaction(self.database, self.target) as conn:
            conn.execute('BEGIN IMMEDIATE')
            self._handoff(conn, selection, assembly, manifest, authorize)

    def _handoff(self, conn, selection, assembly, manifest, authorize):
        view = _snapshot(conn, self.target)
        owner = selection['pack_run_id']
        saved = load_run(conn, 'train-selection:' + selection['operation_id'])
        checkpoint = load_run(conn, 'train-assembly:' + owner)
        if (self.target != 'develop' or selection.get('tail') or view['revision'] != selection['revision']
                or not saved or saved['selection'] != selection or not checkpoint or checkpoint['assembly'] != assembly
                or load_run(conn, 'train-pack:' + owner)
                or any(manifest[k] != selection[k] for k in ('pack_run_id', 'operation_id', 'base_sha', 'target'))):
            raise QueueChanged('handoff_superseded')
        if authorize is not None:
            authorize()
            commit_handoff(conn, manifest)
        key = 'train-pack:' + manifest['pack_id']
        index = 'train-handoff:' + owner
        pointer = {k: manifest[k] for k in ('pack_id', 'target', 'manifest_digest', 'operation_id')}
        saved_pack = load_run(conn, key)
        if (saved_pack != dict(manifest, run_id=key, revision=0)
                or load_run(conn, index) != dict(pointer, run_id=index, revision=0)):
            raise QueueChanged('unverified_handoff')
        return saved_pack

    def snapshot(self, *, require_schema: bool = False, migration_version: int | None = None) -> dict:
        view = self.read(detail=True, require_schema=require_schema, migration_version=migration_version)
        if not isinstance(view, dict):
            raise OSError('Train snapshot unavailable')
        return view

    def _reserved(self, conn, event, state, proof):
        dispatch = load_run(conn, 'train-dispatch:' + self.target)
        if not dispatch or dispatch['phase'] in {'completed', 'released'}:
            return False
        if event == 'complete':
            node = next(item for item in json.loads(state)['nodes'] if item['run_id'] == proof['run_id'])
            defer_admission(conn, self.target, dispatch, node)
            return True
        if event == 'resume' and dispatch['phase'] == 'post_smoke_failed':
            raise QueueChanged('Review the failed landing before resuming this train')
        if event in {'eject', 'background_eject', 'external_landing'}:
            raise QueueChanged('A reserved dispatch takes precedence over queue reconciliation')
        if event != 'pause' and admissions(conn, self.target)['cars']:
            raise QueueChanged('Retire the reservation before editing deferred sources')
        return False

    def _guard_eject(self, conn, check_eject):
        # A native claim need not advance the Fleet revision or occupy the promotion slot.
        view = _snapshot(conn, self.target)
        board = view['board']
        preview = board.get('last_preview')
        saved = load_run(conn, 'train-selection:' + preview) if preview else None
        if view['tail_holder'] or (saved and saved['selection']['revision'] == view['revision']):
            raise QueueChanged('native_disposition_required')
        if board['nodes']:
            if check_eject is None:
                raise QueueChanged('missing_ejection_check')
            check_eject(board['nodes'])

    def write(self, expected: int, state: str, event: str, *, proof: dict[str, str | int] | None = None,
              check_eject=None) -> int:
        with train_transaction(self.database, self.target) as conn:
            conn.execute('BEGIN IMMEDIATE')
            return self.commit_queue(conn, expected, state, event, checks=(proof, check_eject))

    def commit_queue(self, conn, expected, state, event, *, checks=(None, None)) -> int:
        """Share one writer transaction with a fleet command and its receipt."""
        proof, check_eject = checks
        if not conn.in_transaction:
            raise RuntimeError('queue_transaction_required')
        row = conn.execute('SELECT revision FROM train_queue WHERE target = ?', (self.target,)).fetchone()
        current = row[0] if row else 0
        if current != expected:
            raise QueueChanged('Train queue changed; reload and confirm the new revision')
        if self._reserved(conn, event, state, proof):
            return current
        if event in {'eject', 'background_eject'}:
            self._guard_eject(conn, check_eject)
        revision = current + 1
        conn.execute(
            'INSERT INTO train_queue (target, revision, state_json) VALUES (?, ?, ?) '
            'ON CONFLICT(target) DO UPDATE SET revision = excluded.revision, state_json = excluded.state_json',
            (self.target, revision, state),
        )
        append_audit(conn, 'merge_train.queue_changed', actor='merge-train', details={
            'operation': event, 'target': self.target, 'revision': revision,
            **({'proof': proof} if proof is not None else {}),
        })
        return revision
