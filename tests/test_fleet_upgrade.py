"""Rehearse the fleet upgrade and recovery only on disposable WAL databases."""

import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from train_rehearsal_fixture import v3_database

from evolis.storage.database import MIGRATIONS, Database
from evolis.storage.train_dispatch import DispatchIndex
from evolis.storage.train_queue import QueueStorage
from evolis.workflows.merge_train.fleet import Fleet
from evolis.workflows.merge_train.planning import Car
from evolis.workflows.merge_train.queue import RunNode

__all__: list[str] = []

_DEVELOP = ('default-develop', 'develop', 'develop', 0, None, 1)
_MAIN = ('default-main', 'main', 'main', 0, None, 1)


def _check(condition):
    if not condition:
        raise AssertionError('Fleet migration reconciliation failed')


def _check_db(conn, version):
    _check(conn.execute('PRAGMA user_version').fetchone() == (version,))
    _check(conn.execute('PRAGMA integrity_check').fetchall() == [('ok',)])
    _check(not conn.execute('PRAGMA foreign_key_check').fetchall())


def _history(conn):
    return (conn.execute('SELECT * FROM train_queue ORDER BY target').fetchall(),
            conn.execute('SELECT * FROM run_state ORDER BY run_id').fetchall(),
            conn.execute('SELECT * FROM audit_events ORDER BY event_id').fetchall())


def _archive(conn):
    return (conn.execute('SELECT * FROM train_queue_v3_backup ORDER BY target').fetchall(),
            conn.execute('SELECT * FROM train_run_state_v3_backup ORDER BY run_id').fetchall())


def _defaults(conn):
    return conn.execute('SELECT * FROM train_fleet WHERE legacy = 1 ORDER BY train_id').fetchall()


def _fleet(store, target='develop'):
    return Fleet(QueueStorage(store, target))


def _seed(store):
    fleet = _fleet(store)
    car = Car('release-20261209000000-001', 'a' * 40, fixed_tag='0.3.29.20261209000000.001')
    fleet.add(0, RunNode('first', car, status='completed'))
    fleet.add(1, RunNode('later', None, after=('first',), placeholder=True))
    index = DispatchIndex(store)
    index.record_pack('p1', dict(pack_id='p1', target='develop', queue_revision=2, sources=[dict(run_id='first')]))
    pack = index.pack('p1')
    if not pack:
        raise AssertionError('Missing v3 pack')
    index.dispatch('develop', 2, pack)
    binding = index.bind('develop', 'p1', 'promotion-1')
    graph = fleet.set_pause(2, paused=True, reason='operator hold')
    with store.connect() as conn:
        conn.execute("INSERT INTO run_state VALUES ('train-start-slot:orphan:1', 0, '{}')")
        conn.execute("INSERT INTO run_state VALUES ('ordinary-run', 0, '{}')")
    return graph, binding


def _reconcile(store, graph, binding):
    actual = _fleet(store).read()
    _check(actual == graph and actual.state.paused and actual.state.pause_reason == 'operator hold')
    first, later = actual.state.nodes
    _check(first.run_id == 'first' and later.run_id == 'later' and later.after == (first.run_id,))
    _check(DispatchIndex(store).current('develop') == binding and binding['promotion_run_id'] == 'promotion-1')
    _check(QueueStorage(store, 'develop').snapshot()['dispatch'] == binding)


class FleetUpgradeTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.old = v3_database(self.root)
        self.current = Database(self.old.path)

    def test_maps_both_targets_and_seals_only_train_records(self):
        graph, binding = _seed(self.old)
        main = _fleet(self.old, 'main').set_pause(0, paused=True, reason='stable')
        with self.old.connect() as conn:
            _check_db(conn, 3)
            before = _history(conn)
        queues, runs, _ = before
        train_rows = [row for row in runs if row[0].startswith('train-')]
        for _ in range(2):
            with self.current.connect() as conn:
                _check_db(conn, 4)
                _check(_history(conn) == before and _archive(conn) == (queues, train_rows))
                _check(_defaults(conn) == [_DEVELOP, _MAIN])
                _check(not conn.execute("SELECT 1 FROM sqlite_schema WHERE name GLOB 'native_start*'").fetchall())
            _reconcile(self.current, graph, binding)
            _check(_fleet(self.current, 'main').read() == main)

    def test_old_writer_creates_one_pointer_and_never_mirrors_live_state(self):
        with self.current.connect() as conn:
            _check(_defaults(conn) == [] and _archive(conn) == ([], []))
        fleet = _fleet(self.current)
        fleet.add(0, RunNode('planned', None, placeholder=True))
        with self.current.connect() as conn:
            _check(_defaults(conn) == [_DEVELOP])
        changed = fleet.set_pause(1, paused=True, reason='later edit')
        with self.current.connect() as conn:
            _check(_defaults(conn) == [_DEVELOP] and _archive(conn) == ([], []))
            _check(conn.execute('SELECT revision FROM train_queue').fetchone() == (changed.revision,))
        _check(fleet.read() == changed)

    def test_archives_reject_insert_replace_update_and_delete(self):
        _seed(self.old)
        with self.current.connect() as conn:
            before = _archive(conn)
            for statement in (
                "INSERT INTO train_queue_v3_backup VALUES ('main', 1, '{}')",
                'REPLACE INTO train_queue_v3_backup SELECT * FROM train_queue',
                'UPDATE train_queue_v3_backup SET revision = 42',
                'DELETE FROM train_queue_v3_backup',
                "INSERT INTO train_run_state_v3_backup VALUES ('x', 0, '{}')",
                'REPLACE INTO train_run_state_v3_backup SELECT * FROM train_run_state_v3_backup',
                'UPDATE train_run_state_v3_backup SET revision = 42',
                'DELETE FROM train_run_state_v3_backup',
            ):
                try:
                    conn.execute(statement)
                except sqlite3.IntegrityError as exc:
                    _check(str(exc) == 'immutable v3 train backup')
                else:
                    self.fail(statement)
            _check(_archive(conn) == before)

    def test_recover_train_rows_from_sealed_snapshot_after_legacy_edits(self):
        graph, binding = _seed(self.old)
        with self.current.connect() as conn:
            queues, runs = _archive(conn)
        _fleet(self.current).set_pause(graph.revision, paused=False)
        with self.current.connect() as conn:
            _check(_archive(conn) == (queues, runs) and _history(conn)[0] != queues)
        restored = v3_database(self.root / 'recovered')
        with restored.connect() as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.executemany('INSERT INTO train_queue VALUES (?, ?, ?)', queues)
            conn.executemany('INSERT INTO run_state VALUES (?, ?, ?)', runs)
        with restored.connect() as conn:
            _check_db(conn, 3)
            _check(_history(conn)[:2] == (queues, runs))
        _reconcile(restored, graph, binding)

    def test_late_fault_rolls_back_rows_schema_and_version_before_retry(self):
        graph, binding = _seed(self.old)
        with self.old.connect() as conn:
            before = list(conn.iterdump())
        scripts = self.root / 'fault'
        shutil.copytree(MIGRATIONS, scripts)
        with (scripts / '0004_train_fleet.sql').open('a', encoding='utf-8') as script:
            script.write('DELETE FROM train_queue; DELETE FROM run_state;')
            script.write('INSERT INTO missing_table VALUES (1);')
        try:
            with Database(self.old.path, migrations=scripts).connect():
                self.fail('Faulty migration unexpectedly committed')
        except sqlite3.OperationalError as exc:
            _check(str(exc) == 'no such table: missing_table')
        with self.old.connect() as conn:
            _check_db(conn, 3)
            _check(list(conn.iterdump()) == before)
        _reconcile(self.old, graph, binding)
        with self.current.connect() as conn:
            _check_db(conn, 4)
            _check(_defaults(conn) == [_DEVELOP])
        _reconcile(self.current, graph, binding)

    def test_restore_wal_backup_and_replay_upgrade_in_isolation(self):
        archive = self.root / 'detached.db'
        with self.old.connect() as reader:
            reader.execute('BEGIN')
            _check_db(reader, 3)
            graph, binding = _seed(self.old)
            _check(_history(reader) == ([], [], []))
            with self.old.connect() as source, closing(sqlite3.connect(archive)) as dest:
                before = _history(source)
                source.backup(dest)
                _check(dest.execute('PRAGMA journal_mode = DELETE').fetchone() == ('delete',))
                _check_db(dest, 3)
                _check(_history(dest) == before)
            raw = archive.read_bytes()
            with self.current.connect() as conn:
                _check_db(conn, 4)
                sealed = _archive(conn)
            _check_db(reader, 3)
        _fleet(self.current, 'main').set_pause(0, paused=True, reason='after upgrade')
        restored = v3_database(self.root / 'restore')
        restored.path.parent.mkdir(parents=True)
        with (closing(sqlite3.connect(archive.as_uri() + '?mode=ro', uri=True)) as source,
              closing(sqlite3.connect(restored.path)) as dest):
            source.backup(dest)
        with restored.connect() as conn:
            _check_db(conn, 3)
            _check(_history(conn) == before)
        _reconcile(restored, graph, binding)
        with Database(restored.path).connect() as conn:
            _check_db(conn, 4)
            _check(_defaults(conn) == [_DEVELOP] and _archive(conn) == sealed)
        _check(archive.read_bytes() == raw)

    def test_incomplete_or_mixed_v4_is_not_a_production_store(self):
        for ddl in ('DROP TRIGGER train_queue_default', 'DROP TABLE train_commands', 'DROP TABLE run_state',
                    'CREATE TABLE native_start_allocations(id TEXT)'):
            with TemporaryDirectory() as root:
                store = Database.for_profile(root)
                with store.connect() as conn:
                    conn.execute(ddl)
                try:
                    with store.connect():
                        self.fail(ddl)
                except ValueError as exc:
                    _check(str(exc) == 'Incompatible train fleet schema: 4')
