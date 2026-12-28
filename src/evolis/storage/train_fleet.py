"""Profile fleet snapshots and atomic command receipts; no provider calls under the lock."""

import json
from dataclasses import dataclass

from .database import Database
from .state import append_audit, load_run
from .train_dispatch import commit_automatic
from .train_events import train_transaction
from .train_queue import QueueChanged, QueueStorage

__all__ = ['FleetRow', 'FleetStore', 'REPOSITORY']

REPOSITORY = 'HuAzurestar/hermes-evolis'


@dataclass(frozen=True)
class FleetRow:
    train_id: str
    name: str
    target: str | None
    revision: int
    payload: str
    legacy: bool = False
    projects: tuple[str, ...] = ()
    profiles: tuple[str, ...] = ()
    reservation: str | None = None
    target_busy: bool = False
    dispatch: dict | None = None
    automatic: dict | None = None


def _versioned(conn):
    present = conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='train_fleet'").fetchone()
    if not present and conn.execute('PRAGMA user_version').fetchone() != (3,):
        raise OSError('incompatible_fleet_schema')
    return present


def _active(conn, target):
    dispatch = load_run(conn, 'train-dispatch:' + target)
    return bool(dispatch and dispatch['phase'] not in {'completed', 'released'})


def _links(rows):
    result: dict[str, list[str]] = {}
    for key, member in rows:
        result.setdefault(key, []).append(member)
    return {key: tuple(values) for key, values in result.items()}


def _rows(conn, key=None):
    if not _versioned(conn):
        old = conn.execute('SELECT target, revision, state_json FROM train_queue ORDER BY target')
        return [FleetRow('default-' + t, t, t, rev, body, legacy=True, target_busy=_active(conn, t))
                for t, rev, body in old]
    projects = _links(conn.execute('SELECT train_id, project_id FROM train_projects WHERE ? IS NULL OR train_id=? '
                                   'ORDER BY train_id, project_id', (key, key)))
    profiles = _links(conn.execute('SELECT train_id, profile_id FROM train_profiles WHERE ? IS NULL OR train_id=? '
                                   'ORDER BY train_id, profile_id', (key, key)))
    latest = {t: load_run(conn, 'train-dispatch:' + t) for t in ('develop', 'main')}
    busy = {t for t, row in latest.items() if row and row['phase'] not in {'completed', 'released'}}
    auto = load_run(conn, 'train-auto:develop') or {}
    if auto.get('active'):
        busy.add('develop')
    rows = conn.execute(
        'SELECT f.train_id, f.name, f.target, COALESCE(q.revision,f.revision), COALESCE(q.state_json,f.state_json), '
        'f.legacy, l.train_id, l.operation_id FROM train_fleet f '
        'LEFT JOIN train_queue q ON f.legacy=1 AND q.target=f.target '
        'LEFT JOIN train_locks l ON l.repository=? AND l.target=f.target '
        'WHERE ? IS NULL OR f.train_id=? ORDER BY f.train_id', (REPOSITORY, key, key))
    return [FleetRow(k, name, target, rev, payload, bool(legacy), projects.get(k, ()), profiles.get(k, ()),
                     operation if k == owner else None, owner is not None or target in busy,
                     latest.get(target) if legacy else None, auto if k == auto.get('train_id') else None)
            for k, name, target, rev, payload, legacy, owner, operation in rows]


def _replay(conn, key, digest):
    if not _versioned(conn):
        return None
    prior = conn.execute('SELECT digest, receipt_json FROM train_commands WHERE operation_id=?', (key,)).fetchone()
    if prior is None:
        return None
    if prior[0] != digest:
        raise QueueChanged('idempotency_conflict')
    return json.loads(prior[1])


def _bind(conn, row):
    conn.execute('DELETE FROM train_projects WHERE train_id=?', (row.train_id,))
    conn.execute('DELETE FROM train_profiles WHERE train_id=?', (row.train_id,))
    conn.executemany('INSERT INTO train_projects(train_id,project_id) VALUES (?,?)',
                     [(row.train_id, project) for project in row.projects])
    conn.executemany('INSERT INTO train_profiles(train_id,profile_id) VALUES (?,?)',
                     [(row.train_id, profile) for profile in row.profiles])


def _slot(conn, row, change):
    if change.action == 'reserve':
        if row.target_busy or _active(conn, row.target):
            raise QueueChanged('target_reserved')
        conn.execute('INSERT INTO train_locks(repository,target,train_id,operation_id) VALUES (?,?,?,?)',
                     (REPOSITORY, row.target, row.train_id, change.idempotency_key))
    elif change.action == 'release':
        removed = conn.execute('DELETE FROM train_locks WHERE repository=? AND target=? AND train_id=? '
                               'AND operation_id=?', (REPOSITORY, row.target, row.train_id, change.reservation))
        if removed.rowcount != 1:
            raise QueueChanged('not_reservation_owner')


def _persist(conn, row, change):
    if change.action == 'create':
        conn.execute('INSERT INTO train_fleet(train_id,name,target,revision,state_json,legacy) VALUES (?,?,?,?,?,0)',
                     (row.train_id, row.name, row.target, row.revision, row.payload))
    else:
        saved = conn.execute('UPDATE train_fleet SET name=?,target=?,revision=?,state_json=? '
                             'WHERE train_id=? AND revision=? AND legacy=0',
                             (row.name, row.target, row.revision, row.payload, row.train_id, change.expected_revision))
        if saved.rowcount != 1:
            raise QueueChanged('stale_revision')
    if change.action in ('create', 'edit'):
        _bind(conn, row)
    _slot(conn, row, change)


def _recent(conn, rows: list[FleetRow], limit: int) -> dict[str, list[dict]]:
    # A named train never owns legacy dispatch events just because its target is the same.
    result: dict[str, list[dict]] = {row.train_id: [] for row in rows}
    owners = {'train-dispatch:' + str(row.target): row.train_id for row in rows if row.legacy}
    events = conn.execute(
        "WITH history AS (SELECT event_id,created_at,event_type,details_json,run_id, "
        "CASE WHEN event_type IN ('merge_train.fleet_changed','merge_train.automatic') "
        "THEN json_extract(details_json,'$.train_id') "
        "ELSE run_id END AS owner FROM audit_events WHERE "
        "event_type='merge_train.automatic' OR (event_type='merge_train.fleet_changed' AND "
        "json_extract(details_json,'$.action') "
        "IN ('reserve','release','pause','resume')) OR (event_type GLOB 'merge_train.*' "
        "AND run_id IN ('train-dispatch:develop','train-dispatch:main'))), "
        "ranked AS (SELECT *,row_number() OVER (PARTITION BY owner ORDER BY event_id DESC) AS pos FROM history) "
        "SELECT event_id,created_at,event_type,details_json,owner FROM ranked WHERE pos<=? ORDER BY event_id DESC",
        (limit,))
    for key, timestamp, event, raw, owner in events:
        train_id = owners.get(owner, owner)
        if train_id not in result:
            continue
        fields = json.loads(raw)
        action = fields.get('action', event.removeprefix('merge_train.'))
        if event == 'merge_train.automatic':
            action = 'auto_' + fields['stage']
        result[train_id].append(dict(event_id=key, created_at=timestamp, action=action,
                                     pack_id=fields.get('pack_id'), operation_id=fields.get('operation_id'),
                                     promotion_run_id=fields.get('promotion_run_id')))
    return result


class FleetStore:
    def __init__(self, database: Database):
        self.database = database
        self.reader = QueueStorage(database, 'develop')

    def rows(self) -> list[FleetRow]:
        snapshot = self.reader.read(detail=lambda conn: {'trains': _rows(conn)})
        return snapshot['trains'] if snapshot else []

    def overview(self, limit: int) -> tuple[list[FleetRow], dict[str, list[dict]]]:
        """Load trains and bounded scheduling receipts in the same read transaction."""
        def collect(conn):
            rows = _rows(conn)
            return {'trains': rows, 'recent': _recent(conn, rows, limit)}

        data = self.reader.read(detail=collect)
        return (data['trains'], data['recent']) if data else ([], {})

    def replay(self, key: str, digest: str):
        return self.reader.read(detail=lambda conn: _replay(conn, key, digest))

    def commit(self, change, digest, transform, actor: str) -> dict:
        key = change.idempotency_key
        with train_transaction(self.database, 'develop') as conn:
            conn.execute('BEGIN IMMEDIATE')
            if receipt := _replay(conn, key, digest):
                return receipt
            old = None
            if change.action != 'create':
                candidates = _rows(conn, change.train_id)
                if not candidates:
                    raise QueueChanged('unknown_train')
                old = candidates[0]
            if change.expected_revision != (old.revision if old else 0):
                raise QueueChanged('stale_revision')
            row: FleetRow = transform(old)
            if row.legacy:
                if not row.target or change.action not in ('pause', 'resume'):
                    raise QueueChanged('legacy_control_required')
                storage = QueueStorage(self.database, row.target)
                storage.commit_queue(conn, change.expected_revision, row.payload, change.action)
            else:
                _persist(conn, row, change)
            receipt = dict(operation_id=key, train_id=row.train_id, revision=row.revision, action=change.action)
            conn.execute('INSERT INTO train_commands(operation_id,digest,receipt_json) VALUES (?,?,?)',
                         (key, digest, json.dumps(receipt)))
            append_audit(conn, 'merge_train.fleet_changed', actor=actor, details=receipt)
            return receipt

    def automatic(self):
        return self.reader.read(identity='train-auto:develop') or {}

    def advance(self, prior, row, update, *, payload=None, queue=None):
        # One durable owner per native repository/target. Never hold SQLite during host or provider calls.
        with train_transaction(self.database, 'develop') as conn:
            conn.execute('BEGIN IMMEDIATE')
            key = 'train-auto:develop'
            current = _rows(conn, row.train_id)[0]
            if (current.revision != row.revision or current.target != 'develop'
                    or (load_run(conn, key) or {}) != prior):
                raise QueueChanged('stale_automatic_step')
            if not prior.get('active'):
                if current.target_busy or current.reservation:
                    raise QueueChanged('target_reserved')
            elif prior['train_id'] != row.train_id:
                raise QueueChanged('wrong_dispatch_owner')
            if queue is not None:
                self.reader.commit_queue(conn, queue[0], queue[1], 'add')
            if payload is not None and not current.legacy:
                conn.execute('UPDATE train_fleet SET revision=revision+1,state_json=? WHERE train_id=?',
                             (payload, row.train_id))
            record = dict(update, run_id=key, train_id=row.train_id, revision=prior.get('revision', -1) + 1)
            return commit_automatic(conn, record)
