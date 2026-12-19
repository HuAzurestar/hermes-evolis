"""Native allocations on private connections only. No default migration, Run or host."""

import json
import multiprocessing
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import TestCase
from unittest.mock import patch
from uuid import UUID, uuid4

from evolis.storage import native_creation as ledger
from evolis.storage.database import Database

__all__: list[str] = []

_CONTENDERS = 2
_SCHEMA = """
CREATE TABLE native_start_allocations (
    operation_id TEXT PRIMARY KEY NOT NULL,
    node_id TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK(typeof(generation) = 'integer' AND generation > 0),
    profile_digest TEXT NOT NULL,
    actor_digest TEXT NOT NULL,
    session_id TEXT NOT NULL,
    scope_digest TEXT NOT NULL,
    definition_digest TEXT NOT NULL,
    execution_digest TEXT NOT NULL,
    workspace_digest TEXT NOT NULL,
    base_sha TEXT NOT NULL,
    run_id TEXT UNIQUE NOT NULL,
    initial_binding_id TEXT UNIQUE NOT NULL,
    revision INTEGER NOT NULL CHECK(revision >= 0),
    attempt_id TEXT UNIQUE,
    revoked INTEGER NOT NULL CHECK(revoked IN (0, 1)),
    UNIQUE(node_id, generation)
)
"""


def _check(condition):
    if not condition:
        raise AssertionError('Unexpected native reservation or audit history')


def _denied(action, reason):
    try:
        action()
    except (ValueError, ledger.AllocationConflict) as exc:
        _check(str(exc) == reason)
    else:
        raise AssertionError('Unexpected allocation success')


def _allocate(path, request):
    with closing(sqlite3.connect(path, isolation_level=None)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        return ledger.allocate(db, request)


def _abandon(path, request):
    # Close the process connection without committing the outer transaction.
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.execute('BEGIN IMMEDIATE')
        row, created = ledger.allocate(db, request)
        _check(created and ledger.begin_attempt(db, row).attempt_id is not None)
        _check(db.in_transaction)
        _check([entry[0] for entry in _audit(db)] == ['native_start.allocated', 'native_start.attempted'])


def _audit(db):
    return db.execute('SELECT event_type, run_id, details_json FROM audit_events ORDER BY event_id').fetchall()


class AllocationTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'private.sqlite3'
        with Database(self.path).connect() as db:
            _check(db.execute('PRAGMA journal_mode').fetchone() == ('wal',))
            _check(not db.execute("SELECT 1 FROM sqlite_master WHERE name='native_start_allocations'").fetchone())
            db.execute(_SCHEMA)
        self.request = ledger.AllocationRequest(
            operation_id=uuid4().hex, node_id=uuid4().hex, generation=1, profile_digest='1' * 64,
            actor_digest='2' * 64, session_id='fixture', scope_digest='3' * 64, definition_digest='4' * 64,
            execution_digest='5' * 64, workspace_digest='6' * 64, base_sha='7' * 40,
        )
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.db.close)

    def race(self, action):
        barrier = Barrier(_CONTENDERS, timeout=15)

        def contender(index):
            with closing(sqlite3.connect(self.path, isolation_level=None)) as db, db:
                barrier.wait()
                db.execute('BEGIN IMMEDIATE')
                try:
                    return action(db, index)
                except ledger.AllocationConflict as exc:
                    return str(exc)

        with ThreadPoolExecutor(max_workers=_CONTENDERS) as pool:
            return list(pool.map(contender, range(_CONTENDERS)))

    def test_concurrent_replays_create_one_identity_and_event(self):
        results = self.race(lambda db, _i: ledger.allocate(db, self.request))
        first, second = results
        if not isinstance(first, tuple) or not isinstance(second, tuple):
            self.fail('Both replay calls must return the same allocation')
        _check(first[0] == second[0] and first[1] is not second[1])
        _check(_allocate(self.path, self.request) == (first[0], False))
        events = _audit(self.db)
        _check(len(events) == 1 and events[0][:2] == ('native_start.allocated', first[0].run_id))
        _check(json.loads(events[0][2]) == {'operation_id': self.request.operation_id, 'revision': 0})

    def test_competing_operations_and_sessions_keep_one_generation(self):
        other = replace(self.request, operation_id=uuid4().hex, session_id='other')
        results = self.race(lambda db, i: ledger.allocate(db, (self.request, other)[i]))
        _check(results.count('identity_conflict') == 1 and len(_audit(self.db)) == 1)
        winner = next(result for result in results if isinstance(result, tuple))[0]
        _check(ledger.lookup(self.db, winner.request.operation_id) == winner)
        next_row, created = _allocate(self.path, replace(other, generation=2, operation_id=uuid4().hex))
        _check(created and next_row.run_id != winner.run_id)

    def test_lost_answer_and_immutable_request(self):
        row, _ = _allocate(self.path, self.request)
        with closing(sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True)) as db:
            _check(ledger.lookup(db, self.request.operation_id) == row and not db.in_transaction)
            _check(ledger.lookup(db, uuid4().hex) is None and db.total_changes == 0)
        changes: list[dict] = [dict(session_id='new'), dict(generation=2), dict(actor_digest='e' * 64),
                   dict(execution_digest='e' * 64), dict(base_sha='a' * 40), dict(scope_digest='b' * 64)]
        for change in changes:
            modified = replace(self.request, **change)
            _denied(lambda modified=modified: _allocate(self.path, modified), 'operation_conflict')
        foreign = replace(self.request, operation_id=uuid4().hex, node_id=uuid4().hex, profile_digest='9' * 64)
        _denied(lambda: _allocate(self.path, foreign), 'profile_conflict')
        _check(len(_audit(self.db)) == 1)

    def test_run_and_initial_binding_collisions_do_not_replace(self):
        row, _ = _allocate(self.path, self.request)
        other = replace(self.request, operation_id=uuid4().hex, node_id=uuid4().hex)
        for ids in ([UUID(row.run_id), uuid4()], [uuid4(), UUID(row.initial_binding_id)]):
            with patch.object(ledger, 'uuid4', side_effect=ids):
                _denied(lambda: _allocate(self.path, other), 'identity_conflict')
        _check(ledger.lookup(self.db, other.operation_id) is None and len(_audit(self.db)) == 1)

    def test_audit_abort_rolls_back_even_if_outer_caller_catches(self):
        self.db.execute("CREATE TRIGGER fail_audit BEFORE INSERT ON audit_events BEGIN SELECT RAISE(ABORT,'no'); END")
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            try:
                ledger.allocate(self.db, self.request)
            except sqlite3.IntegrityError as exc:
                _check(str(exc) == 'no')
            else:
                self.fail('Missing audit failure')
            _check(self.db.in_transaction)
        _check(ledger.lookup(self.db, self.request.operation_id) is None and not _audit(self.db))

    def test_child_rollback_then_reopen(self):
        child = multiprocessing.get_context('spawn').Process(target=_abandon, args=(self.path, self.request))
        child.start()
        child.join(30)
        if child.is_alive():
            child.terminate()
            child.join(5)
            self.fail('Child failed to close its private connection')
        _check(child.exitcode == 0)
        with closing(sqlite3.connect(self.path)) as db:
            _check(db.execute('PRAGMA integrity_check').fetchone() == ('ok',))
            _check(ledger.lookup(db, self.request.operation_id) is None and not _audit(db))
        _check(_allocate(self.path, self.request)[1])

    def test_concurrent_attempt_and_revoke_are_fenced(self):
        row, _ = _allocate(self.path, self.request)
        results = self.race(lambda db, i: (ledger.begin_attempt, ledger.revoke)[i](db, row))
        _check(results.count('stale_allocation') == 1 and len(_audit(self.db)) == _CONTENDERS)
        current, fresh = _allocate(self.path, self.request)
        _check(not fresh and current in results and current.revision == 1)
        _check((current.attempt_id is None) == current.revoked)

    def test_revoke_retains_uncertainty_and_unique_slot(self):
        row, _ = _allocate(self.path, self.request)
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            started = ledger.begin_attempt(self.db, row)
            _denied(lambda: ledger.begin_attempt(self.db, started), 'attempt_unavailable')
            _denied(lambda: ledger.revoke(self.db, row), 'stale_allocation')
            cancelled = ledger.revoke(self.db, started)
            _check(ledger.revoke(self.db, cancelled) == cancelled)
            _denied(lambda: ledger.begin_attempt(self.db, cancelled), 'attempt_unavailable')
        _check(cancelled.revoked and cancelled.attempt_id == started.attempt_id and started.attempt_id is not None)
        _check(_allocate(self.path, self.request) == (cancelled, False))
        other = replace(self.request, operation_id=uuid4().hex)
        _denied(lambda: _allocate(self.path, other), 'identity_conflict')
        _check([json.loads(a[2])['revision'] for a in _audit(self.db)] == [0, 1, 2])

    def test_union_exposes_conflicts_without_filtering_revocation(self):
        rows = [_allocate(self.path, replace(self.request, operation_id=uuid4().hex, node_id=uuid4().hex))[0]
                for _ in range(3)]
        a, b, c = rows
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            revoked = ledger.revoke(self.db, b)
            _denied(lambda: ledger.begin_attempt(self.db, revoked), 'attempt_unavailable')
        _check(ledger.matches(self.db, a.request.operation_id, a.request.node_id, 1, a.run_id) == (a,))
        _check(set(ledger.matches(self.db, a.request.operation_id, b.request.node_id, 1, c.run_id)) == {a, revoked, c})

    def test_invalid_keys_counters_and_missing_transaction(self):
        _denied(lambda: ledger.allocate(self.db, self.request), 'transaction_required')
        _denied(lambda: replace(self.request, generation=True), 'invalid_counter')
        _denied(lambda: replace(self.request, generation=0), 'invalid_counter')
        _denied(lambda: replace(self.request, scope_digest=''), 'invalid_digest')
        _denied(lambda: ledger.lookup(self.db, 'invalid'), 'invalid_identifier')
        row, _ = _allocate(self.path, self.request)
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            _denied(lambda: ledger.revoke(self.db, replace(row, revision=False)), 'invalid_counter')
            _denied(lambda: ledger.begin_attempt(self.db, replace(row, run_id=uuid4().hex)), 'stale_allocation')
        _check(ledger.lookup(self.db, self.request.operation_id) == row and len(_audit(self.db)) == 1)
