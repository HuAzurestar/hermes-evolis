"""Isolated SQLite backups only. No upgrade, queue writer or provider in the preview."""

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from train_rehearsal_fixture import v3_database

from evolis.storage.database import Database
from evolis.storage.state import save_run
from evolis.storage.train_queue import QueueStorage
from evolis.train.graph import digest
from evolis.train.store import preview_migration
from evolis.workflows.merge_train.fleet import Fleet
from evolis.workflows.merge_train.planning import Car
from evolis.workflows.merge_train.queue import RunNode

__all__: list[str] = []


def _car(number):
    suffix = f'20261209000000-{number:03x}'
    return Car(f'release-{suffix}', f'{number:040x}', fixed_tag='0.3.29.' + suffix.replace('-', '.'))


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class PreviewTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = v3_database(self.root)
        self.fleet = Fleet(QueueStorage(self.db, 'develop'))
        self.copy = self.root / 'backup #1.db'

    def backup(self, *records):
        with self.db.connect() as conn, closing(sqlite3.connect(self.copy)) as dest:
            for record in records:
                if not save_run(conn, record):
                    self.fail('Could not create isolated fixture')
            conn.backup(dest)
            dest.execute('PRAGMA journal_mode = DELETE')

    def read(self, target='develop'):
        return preview_migration(self.copy, snapshot_sha256=_sha(self.copy), target=target)

    def inventory(self):
        with closing(sqlite3.connect(self.copy.as_uri() + '?mode=ro', uri=True)) as conn:
            audit = conn.execute('SELECT * FROM audit_events ORDER BY event_id').fetchall()
        return sorted(self.root.iterdir()), self.copy.read_bytes(), self.copy.stat().st_mtime_ns, audit

    def reject(self, expected, fn):
        try:
            fn()
        except ValueError as exc:
            if expected not in str(exc):
                raise
        else:
            self.fail(f'Expected {expected}')

    def test_fifo_constraints_history_and_placeholders_without_new_authority(self):
        self.fleet.add(0, RunNode('a', _car(1), status='completed'))
        self.fleet.add(1, RunNode('b', None, after=('a',), placeholder=True, priority=7, no_pack=True))
        self.fleet.add(2, RunNode('c', _car(3), status='completed'))
        self.fleet.eject(3, 'c')
        self.fleet.set_pause(4, paused=True, reason='local fixture')
        self.backup()
        before = self.inventory()
        with patch.object(Database, 'connect', side_effect=AssertionError('writer opened')):
            report = self.read()
            if self.read() != report or before != self.inventory():
                self.fail('Preview changed the database, directory, audit or projection')
        a, b, c = report['entries']
        if ([e['legacy_run_id'] for e in report['entries']] != ['a', 'b', 'c'] or b['after'] != [a['node_id']]
                or (b['no_pack'], b['priority']) != (True, 7) or not b['placeholder'] or b['observed_pin']
                or a['observed_pin']['head'] != _car(1).head or c['disposition'] != 'archive'
                or (report['revision'], report['queue_count'], report['archived_count']) != (5, 3, 1)):
            self.fail(report)
        if report['blockers'] != ['legacy_unresolved', 'paused', 'reconcile_required']:
            self.fail(report)
        if any(e['run_id'] or e['generation'] != 1 for e in report['entries']) or report['cutover_allowed']:
            self.fail('Invented Run or authority')
        if report.pop('manifest_digest') != digest(report):
            self.fail('Manifest is not reproducible')
        self.fleet.set_pause(5, paused=False)
        self.backup()
        second = self.read()
        if second['entries'] != report['entries'] or second['state_digest'] == report['state_digest']:
            self.fail('Metadata change lost or legacy identifiers moved')

    def test_deferred_pin_is_not_a_second_car_or_a_completion(self):
        pending = RunNode('pending', None, no_pack=True)
        self.fleet.add(0, pending)
        completed = replace(pending, status='completed', car=_car(1))
        self.backup({'run_id': 'train-admission:develop', 'revision': 1, 'cars': {'pending': asdict(completed)}},
                    {'run_id': 'train-dispatch:develop', 'revision': 1, 'target': 'develop',
                     'phase': 'pending_promotion', 'approval_ref': 'never-export-this'})
        report = self.read()
        entry, = report['entries']
        if (not entry['deferred'] or entry['status'] != 'pending' or entry['observed_pin']
                or report['deferred_count'] != 1 or 'never-export-this' in json.dumps(report)
                or report['blockers'] != ['deferred_admission', 'dispatch_unresolved', 'legacy_unresolved']):
            self.fail(report)
        self.backup({'run_id': 'train-admission:develop', 'revision': 2,
                     'cars': {'pending': asdict(replace(completed, no_pack=False))}})
        self.reject('deferred_source_changed', self.read)

    def test_active_tail_board_and_failed_smoke_block_without_replay(self):
        fence = [0, 2, 0]
        self.backup({'run_id': 'train-board:develop', 'revision': 1, 'nodes': []},
                    {'run_id': 'train-dispatch:develop', 'revision': 1, 'target': 'develop',
                     'phase': 'post_smoke_failed'},
                    {'run_id': 'train-tail:develop', 'revision': 1, 'operation_id': 'op', 'fence': fence},
                    {'run_id': 'train-selection:op', 'revision': 0,
                     'selection': {'operation_id': 'op', 'tail': {'fence': fence}}})
        before = self.inventory()
        if self.read()['blockers'] != ['existing_board', 'post_smoke_failed', 'tail_unresolved']:
            self.fail('Unresolved intent lost')
        other = self.read('main')
        if other['blockers'] or other['entries'] or other['cutover_allowed'] or self.inventory() != before:
            self.fail('Target leakage, writer or cutover')

    def test_archive_and_identity_are_target_scoped(self):
        self.fleet.add(0, RunNode('same', None))
        main = Fleet(QueueStorage(self.db, 'main'))
        main.add(0, RunNode('same', Car('develop', 'f' * 40, fixed_tag='0.3.48'), status='completed'))
        self.backup({'run_id': 'train-dispatch:main', 'revision': 2, 'phase': 'released', 'target': 'main'})
        with closing(sqlite3.connect(self.copy)) as conn, conn:
            archived = [asdict(RunNode('same', _car(1), status='landed', landing_sha='c' * 40)),
                        asdict(RunNode('past', None, status='replaced'))]
            conn.execute('UPDATE train_queue SET state_json = ? WHERE target = ?',
                         (json.dumps({'nodes': archived}), 'develop'))
        report = self.read()
        other = self.read('main')
        if (report['archived_count'] != len(archived) or report['blockers'] or report['cutover_allowed']
                or other['entries'][0]['node_id'] == report['entries'][0]['node_id']
                or other['blockers'] != ['reconcile_required']):
            self.fail('Archived rows revived, inherited dispatch or cross-target collision')

    def test_detached_copy_required(self):
        self.reject('detached_snapshot_required', lambda: preview_migration(
            self.copy, snapshot_sha256='0' * 64, target='develop'))
        if self.copy.exists():
            self.fail('Missing file created')
        self.backup()
        self.reject('invalid_target', lambda: self.read('other'))
        self.reject('snapshot_changed', lambda: preview_migration(
            self.copy, snapshot_sha256='0' * 64, target='develop'))
        self.reject('standalone_backup_required', lambda: preview_migration(
            self.db.path, snapshot_sha256=_sha(self.db.path), target='develop'))
        for suffix in ('-journal', '-wal', '-shm'):
            path = Path(str(self.copy) + suffix)
            path.touch()
            self.reject('snapshot_sidecar', self.read)
            path.unlink()
        with closing(sqlite3.connect(self.copy)) as conn:
            conn.execute('PRAGMA user_version = 2')
        before = self.inventory()
        self.reject('unsupported_snapshot_schema', self.read)
        if self.inventory() != before:
            self.fail('Old schema changed')

    def test_snapshot_movement_during_read_never_returns_a_report(self):
        self.backup()
        original = QueueStorage.snapshot

        def change(storage, **kwargs):
            view = original(storage, **kwargs)
            with closing(sqlite3.connect(self.copy)) as conn:
                conn.execute('PRAGMA application_id = 3')
            return view

        with patch.object(QueueStorage, 'snapshot', change):
            self.reject('snapshot_changed', self.read)

    def test_malformed_or_cyclic_queue_is_not_an_empty_train(self):
        self.backup()
        for payload, error in [('{}', 'missing_queue_nodes'), ('{"nodes":[],"nodes":[]}', 'duplicate_snapshot_key'),
                               ('{"nodes":[],"unknown_policy":true}', 'unknown_snapshot_field'),
                               ('{"nodes":[{"run_id":"a","car":null,"after":["a"]}]}', 'cycle')]:
            with closing(sqlite3.connect(self.copy)) as conn, conn:
                conn.execute('INSERT OR REPLACE INTO train_queue VALUES (?, ?, ?)', ('develop', 1, payload))
            self.reject(error, self.read)
