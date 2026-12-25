"""Native allocations on private connections only. No default migration, Run or host."""

import hashlib
import json
import multiprocessing
import shutil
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

from train_rehearsal_fixture import v3_database

from evolis.storage import native_creation as ledger
from evolis.storage.database import Database
from evolis.storage.train_queue import QueueStorage
from evolis.train.store import SQLiteObservation, preview_migration
from evolis.workflows.merge_train.fleet import Fleet
from evolis.workflows.merge_train.queue import RunNode

__all__ = ['ALLOCATION_SCHEMA']

_CONTENDERS = 2
ALLOCATION_SCHEMA = """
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
        private = v3_database(Path(tmp.name))
        self.path = private.path
        with private.connect() as db:
            _check(db.execute('PRAGMA journal_mode').fetchone() == ('wal',))
            _check(not db.execute("SELECT 1 FROM sqlite_master WHERE name='native_start_allocations'").fetchone())
            db.execute(ALLOCATION_SCHEMA)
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


# Test-only migration policy. Do not put this script in the installed migrations.
_V3 = 3
_V4 = 4
_GUARD = """
CREATE TABLE migration_guard (pending INTEGER CONSTRAINT unresolved_start CHECK (pending = 0));
INSERT INTO migration_guard SELECT EXISTS (
    SELECT 1 FROM run_state WHERE run_id GLOB 'train-start:*'
    OR run_id GLOB 'train-start-slot:*' OR run_id GLOB 'train-start-run:*'
);
DROP TABLE migration_guard;
"""


def _version(db):
    _check(db.execute('PRAGMA integrity_check').fetchall() == [('ok',)])
    _check(not db.execute('PRAGMA foreign_key_check').fetchall())
    return db.execute('PRAGMA user_version').fetchone()[0]


def _history(db):
    return (db.execute('SELECT * FROM train_queue ORDER BY target').fetchall(),
            db.execute('SELECT * FROM run_state ORDER BY run_id').fetchall(), _audit(db))


def _backup(source, path):
    _check(not path.exists())
    with closing(sqlite3.connect(path)) as dest:
        source.backup(dest)
        _check(dest.execute('PRAGMA journal_mode = DELETE').fetchone() == ('delete',))
        _check(_version(dest) == _version(source) and _history(dest) == _history(source))
    return path


def _preview(path):
    before = (path.read_bytes(), path.stat().st_mtime_ns, set(path.parent.iterdir()))
    try:
        return preview_migration(path, snapshot_sha256=hashlib.sha256(before[0]).hexdigest(), target='develop')
    finally:
        _check(before == (path.read_bytes(), path.stat().st_mtime_ns, set(path.parent.iterdir())))
        _check(all(not Path(str(path) + suffix).exists() for suffix in ('-wal', '-shm', '-journal')))


def _open_version(store):
    with store.connect() as db:
        return _version(db)


def _observe(path):
    return SQLiteObservation(path, lambda uri: sqlite3.connect(uri, uri=True)).read('develop')


def _unique_keys(db):
    return {tuple(row[0] for row in db.execute('SELECT name FROM pragma_index_info(?) ORDER BY seqno', (index,)))
            for (index,) in db.execute('SELECT name FROM pragma_index_list(?) WHERE "unique" = 1 AND partial = 0',
                                       ('native_start_allocations',))}


def _require_fixture_schema(db):
    if _version(db) != _V4:
        raise ValueError('wrong_fixture_version')
    required = {('operation_id',), ('node_id', 'generation'), ('run_id',), ('initial_binding_id',), ('attempt_id',)}
    if not required.issubset(_unique_keys(db)):
        raise ValueError('incomplete_fixture_schema')


class MigrationTests(TestCase):
    """Drive the real upgrader with a private script; the shipped v4 never installs allocations."""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.old = v3_database(self.root)
        self.queue = QueueStorage(self.old, 'develop')
        Fleet(self.queue).add(0, RunNode('legacy', None, placeholder=True))
        self.scripts = self.root / 'scripts'
        shutil.copytree(self.root / 'v3', self.scripts)
        self.script = self.scripts / '0004_fixture.sql'
        _check(not self.script.exists())
        self.script.write_text(ALLOCATION_SCHEMA + ';' + _GUARD, encoding='utf-8')
        self.future = Database(self.old.path, migrations=self.scripts)
        with self.old.connect() as db:
            _check(_version(db) == _V3)
            self.before = _history(db)
            self.archive = _backup(db, self.root / 'before #3.db')

    def unchanged(self):
        with self.old.connect() as db:
            _check(_version(db) == _V3 and _history(db) == self.before)
            _check(not db.execute("SELECT name FROM sqlite_master WHERE name IN "
                                  "('migration_guard','native_start_allocations')").fetchall())

    def test_upgrade_reopens_without_rewriting_legacy_archive(self):
        raw = self.archive.read_bytes()
        report = _preview(self.archive)
        _check(report['schema_version'] == _V3 and report['cutover_allowed'] is False)
        _check([e['legacy_run_id'] for e in report['entries']] == ['legacy'])
        for _ in range(2):
            with self.future.connect() as db:
                _require_fixture_schema(db)
                _check(_history(db) == self.before)
                _check(not db.execute('SELECT * FROM native_start_allocations').fetchall())
        _check(self.archive.read_bytes() == raw and _preview(self.archive) == report)
        _denied(lambda: _open_version(Database(self.old.path)), 'Incompatible train fleet schema: 4')
        with Database(self.root / 'unrelated.db').connect() as db:
            _check(_version(db) == _V4 and not db.execute(
                "SELECT 1 FROM sqlite_schema WHERE name = 'native_start_allocations'").fetchone())

    def test_late_failure_rolls_back_schema_data_and_version(self):
        with self.script.open('w', encoding='utf-8') as script:
            script.write(ALLOCATION_SCHEMA)
            script.write(';DELETE FROM train_queue;')
            script.write('INSERT INTO missing_table VALUES (1);')
        try:
            _open_version(self.future)
        except sqlite3.OperationalError as exc:
            _check(str(exc) == 'no such table: missing_table')
        else:
            self.fail('Broken upgrade succeeded')
        self.unchanged()
        self.script.write_text(ALLOCATION_SCHEMA + ';' + _GUARD, encoding='utf-8')
        with self.future.connect() as db:
            _require_fixture_schema(db)
            _check(_history(db) == self.before)

    def test_unknown_version_refused_by_upgrade_preview_and_observer(self):
        with self.old.connect() as db:
            db.execute('PRAGMA user_version = 99')
            copy = _backup(db, self.root / 'unknown.db')
        for store in (self.old, self.future):
            _denied(lambda store=store: _open_version(store), 'Unsupported database schema version: 99')
        _denied(lambda: _preview(copy), 'unsupported_snapshot_schema')
        _denied(lambda: _observe(self.old.path), 'unsupported_source_schema')
        with closing(sqlite3.connect(self.old.path.as_uri() + '?mode=ro', uri=True)) as db:
            _check(db.execute('PRAGMA user_version').fetchone() == (99,) and _history(db) == self.before)

    def test_fixture_guard_preserves_unknown_and_late_cancelled_report(self):
        operation = uuid4().hex
        node = uuid4().hex
        request = dict(operation_id=operation, node_id=node, generation=1, expected_revision=1, actor_digest='1' * 64)
        reserved = dict(request=request, phase='reserved', cancel_requested=False, observation=None)
        pending = dict(reserved, phase='unknown')
        self.queue.record_start(reserved, previous=None)
        self.queue.record_start(pending, previous=reserved)
        self.reject_pending()
        cancelled = dict(pending, cancel_requested=True)
        self.queue.record_start(cancelled, previous=pending)
        run_id = uuid4().hex
        late = dict(cancelled, phase='reported', observation=dict(run_id=run_id, binding_id=uuid4().hex))
        self.queue.record_start(late, previous=cancelled)
        self.reject_pending()
        with self.old.connect() as db:
            records = {k: json.loads(v) for k, v in db.execute('SELECT run_id, snapshot_json FROM run_state')}
            _check(records['train-start:' + operation]['entry'] == late)
            _check(records[f'train-start-slot:{node}:1']['operation_id'] == operation)
            _check(records['train-start-run:' + run_id]['operation_id'] == operation)

    def reject_pending(self):
        with self.old.connect() as db:
            self.before = _history(db)
            path = _backup(db, self.root / (uuid4().hex + '.db'))
        _denied(lambda: _preview(path), 'start_reconciliation_required')
        _denied(lambda: _observe(self.old.path), 'start_reconciliation_required')
        try:
            _open_version(self.future)
        except sqlite3.IntegrityError as exc:
            _check(str(exc) == 'CHECK constraint failed: unresolved_start')
        else:
            self.fail('Fixture discarded unresolved start ownership')
        self.unchanged()

    def test_v4_attempt_survives_old_reader_refusal_and_backup(self):
        request = ledger.AllocationRequest(uuid4().hex, uuid4().hex, 1, '1' * 64, '2' * 64, 'fixture',
                                           '3' * 64, '4' * 64, '5' * 64, '6' * 64, '7' * 40)
        with self.future.connect() as db:
            _require_fixture_schema(db)
            with db:
                db.execute('BEGIN IMMEDIATE')
                row, fresh = ledger.allocate(db, request)
                attempted = ledger.begin_attempt(db, row)
                _check(fresh and attempted.attempt_id is not None)
            history = _history(db)
            archive = _backup(db, self.root / 'pending.db')
        _denied(lambda: _open_version(self.old), 'Unsupported database schema version: 4')
        _denied(lambda: _preview(archive), 'allocation_reconciliation_required')
        _denied(lambda: _observe(self.old.path), 'allocation_reconciliation_required')
        for path in (archive, self.old.path):
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as reader:
                _require_fixture_schema(reader)
                _check(_history(reader) == history and ledger.lookup(reader, request.operation_id) == attempted)
        _check(_allocate(self.old.path, request) == (attempted, False))
        _check(_preview(self.archive)['schema_version'] == _V3)

    def test_version_alone_cannot_prove_fixture_constraints(self):
        with self.future.connect() as db:
            _require_fixture_schema(db)
            db.execute('DROP TABLE native_start_allocations')
            _denied(lambda: _require_fixture_schema(db), 'incomplete_fixture_schema')
            db.execute(ALLOCATION_SCHEMA.replace('run_id TEXT UNIQUE', 'run_id TEXT'))
            _denied(lambda: _require_fixture_schema(db), 'incomplete_fixture_schema')

    def test_pinned_wal_reader_does_not_mix_v3_and_v4(self):
        with self.old.connect() as reader:
            reader.execute('BEGIN')
            _check(_version(reader) == _V3 and _history(reader) == self.before)
            with self.future.connect() as writer:
                _require_fixture_schema(writer)
            pinned = _backup(reader, self.root / 'pinned.db')
            _check(_version(reader) == _V3 and _preview(pinned)['schema_version'] == _V3)
            reader.rollback()
            _require_fixture_schema(reader)
            current = _backup(reader, self.root / 'current.db')
        view = _preview(current)
        _check(view['schema_version'] == _V4 and view['cutover_allowed'] is False)
        _check(view['state_digest'] == _preview(pinned)['state_digest'])
        _check(_preview(pinned)['state_digest'] == _preview(self.archive)['state_digest'])

    def test_incomplete_or_weakened_v4_never_yields_a_preview(self):
        with self.future.connect() as db:
            for ddl in (None, ALLOCATION_SCHEMA.replace('UNIQUE(node_id, generation)', 'UNIQUE(node_id)'),
                        ALLOCATION_SCHEMA.replace('revoked IN (0, 1)', 'revoked >= 0'),
                        ALLOCATION_SCHEMA.replace('run_id TEXT UNIQUE', 'run_id TEXT')):
                db.execute('DROP TABLE IF EXISTS native_start_allocations')
                if ddl:
                    db.execute(ddl)
                path = _backup(db, self.root / (uuid4().hex + '.db'))
                _denied(lambda path=path: _preview(path), 'invalid_allocation_schema')
                _denied(lambda: _observe(self.old.path), 'invalid_allocation_schema')

    def test_downgraded_version_cannot_hide_the_allocation_table(self):
        with self.future.connect() as db:
            db.execute('PRAGMA user_version = 3')
            path = _backup(db, self.root / 'downgraded.db')
        _denied(lambda: _preview(path), 'unexpected_allocation_schema')
        _denied(lambda: _observe(self.old.path), 'unexpected_allocation_schema')

    def test_orphan_start_links_and_unknown_names_block_both_versions(self):
        for store in (self.old, self.future):
            with store.connect() as db:
                for key in ('train-start-run:unknown', 'train-start-slot:orphan:1', 'train-start-new:other'):
                    db.execute('INSERT INTO run_state VALUES (?, 0, ?)', (key, '{}'))
                    path = _backup(db, self.root / (uuid4().hex + '.db'))
                    _denied(lambda path=path: _preview(path), 'start_reconciliation_required')
                    _denied(lambda: _observe(self.old.path), 'start_reconciliation_required')
                    db.execute('DELETE FROM run_state WHERE run_id = ?', (key,))

    def test_audit_only_and_missing_queue_require_review(self):
        with self.future.connect() as db:
            db.execute("INSERT INTO audit_events(event_type,actor,details_json) VALUES ('native_start.lost','a','{}')")
            path = _backup(db, self.root / 'audit-only.db')
            _denied(lambda: _preview(path), 'start_reconciliation_required')
            _denied(lambda: _observe(self.old.path), 'start_reconciliation_required')
        with closing(sqlite3.connect(path)) as copy:
            copy.execute('DROP TABLE train_queue')
        _denied(lambda: _preview(path), 'incomplete_train_schema')
