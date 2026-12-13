"""Revisioned train queue storage, separate from engine Run snapshots."""

import json
import sqlite3
from contextlib import closing

from .database import Database
from .state import append_audit, load_run, save_run

__all__ = ['QueueChanged', 'QueueStorage', 'drain_admissions']


class QueueChanged(RuntimeError):
    """The operator was looking at a superseded queue revision."""


def _inbox(conn, target):
    key = 'train-admission:' + target
    return load_run(conn, key) or {'run_id': key, 'revision': 0, 'cars': {}}


def _save(conn, inbox):
    if not save_run(conn, {**inbox, 'revision': inbox['revision'] + 1}):
        raise QueueChanged('Concurrent train admission')


def _defer(conn, target, dispatch, node):
    inbox = _inbox(conn, target)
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


def drain_admissions(conn: sqlite3.Connection, target: str, payload: str) -> str:
    """Apply accepted pins in the same transaction as retirement, never before it."""
    inbox = _inbox(conn, target)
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


def _empty():
    return {'revision': 0, 'queue': None, 'dispatch': None, 'inbox': {}, 'board': {'nodes': []}, 'epoch': 0}


def _snapshot(conn, target):
    row = conn.execute('SELECT revision, state_json FROM train_queue WHERE target = ?', (target,)).fetchone()
    inbox = _inbox(conn, target)
    dispatch = load_run(conn, 'train-dispatch:' + target)
    key = 'train-board:' + target
    board = load_run(conn, key) or {'run_id': key, 'revision': 0, 'nodes': []}
    epoch = dispatch['revision'] + 1 if dispatch else 0
    revision = (row[0] if row else 0) + inbox['revision'] + epoch + board['revision']
    return {'revision': revision, 'queue': row, 'dispatch': dispatch, 'inbox': inbox, 'board': board, 'epoch': epoch}


class QueueStorage:
    def __init__(self, database: Database, target: str) -> None:
        if target not in {'develop', 'main'}:
            raise ValueError('Invalid train target')
        self.database = database
        self.target = target

    def read(self, *, detail: bool = False, identity: str = '', require_schema: bool = False):
        """Read all requested components under one committed SQLite snapshot."""
        path = self.database.path
        if not path.is_file():
            return _empty() if detail else None
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as conn:
            conn.execute('BEGIN')
            if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'train_queue'"
            ).fetchone():
                if identity or require_schema:
                    raise OSError('migration_required')
                return _empty() if detail else None
            if identity:
                return load_run(conn, identity)
            view = _snapshot(conn, self.target)
            return view if detail else view['queue']

    def publish(self, expected: int, nodes: list, record: dict) -> dict:
        """Commit local DAG and operation together. No external action is implied."""
        with self.database.connect() as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            if previous := load_run(conn, record['run_id']):
                if previous['digest'] != record['digest']:
                    raise QueueChanged('idempotency_conflict')
                return previous['receipt']
            view = _snapshot(conn, self.target)
            if view['revision'] != expected:
                raise QueueChanged('stale_revision')
            board = view['board']
            _save(conn, {**board, 'nodes': nodes})
            if not save_run(conn, record):
                raise QueueChanged('idempotency_conflict')
            append_audit(conn, 'merge_train.board_changed', actor=record['actor'], details=record['receipt'])
            return record['receipt']

    def snapshot(self, *, require_schema: bool = False) -> dict:
        view = self.read(detail=True, require_schema=require_schema)
        if not isinstance(view, dict):
            raise OSError('Train snapshot unavailable')
        return view

    def _reserved(self, conn, event, state, proof):
        dispatch = load_run(conn, 'train-dispatch:' + self.target)
        if not dispatch or dispatch['phase'] in {'completed', 'released'}:
            return False
        if event == 'complete':
            node = next(item for item in json.loads(state)['nodes'] if item['run_id'] == proof['run_id'])
            _defer(conn, self.target, dispatch, node)
            return True
        if event == 'resume' and dispatch['phase'] == 'post_smoke_failed':
            raise QueueChanged('Review the failed landing before resuming this train')
        if event in {'background_eject', 'external_landing'}:
            raise QueueChanged('A reserved dispatch takes precedence over queue reconciliation')
        if event != 'pause' and _inbox(conn, self.target)['cars']:
            raise QueueChanged('Retire the reservation before editing deferred sources')
        return False

    def write(self, expected: int, state: str, event: str, *, proof: dict[str, str | int] | None = None) -> int:
        with self.database.connect() as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT revision FROM train_queue WHERE target = ?', (self.target,)).fetchone()
            current = row[0] if row else 0
            if current != expected:
                raise QueueChanged('Train queue changed; reload and confirm the new revision')
            if self._reserved(conn, event, state, proof):
                return current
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
