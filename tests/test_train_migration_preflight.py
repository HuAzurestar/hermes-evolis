"""Detached migration preflight against a separately observed synthetic authority."""

import hashlib
import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from test_native_creation import ALLOCATION_SCHEMA
from train_rehearsal_fixture import v3_database

from evolis.storage.database import Database
from evolis.train.graph import digest
from evolis.train.migration import MigrationSource, preflight_migration
from evolis.train.rehearsal import prepare_rehearsal
from evolis.train.store import SQLiteObservation, preview_migration
from evolis.workflows.merge_train.planning import Car
from evolis.workflows.merge_train.queue import RunNode

__all__: list[str] = []
_OBSERVATIONS = 2


def _coverage(evidence):
    # Independent producer: count each semantic row once, never reorder members inside it.
    records = {'intents', 'outcomes', 'deliveries', 'landings'}
    return digest({k: sorted({digest(row) for row in v}) if k in records else v for k, v in evidence.items()})


class PreflightFixture(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.snapshot = self.root / 'detached.db'
        self.db = v3_database(self.root)
        delivery = dict(run_id='1' * 32, head='a' * 40, tag='0.3.29.20261209000000.001')
        car = Car('release-20261209000000-001', delivery['head'], fixed_tag=delivery['tag'])
        proof = dict(landing_sha='c' * 40, promotion_run_id='e' * 32)
        node = RunNode(delivery['run_id'], car, status='landed', landing_sha=proof['landing_sha'],
                       promotion_run_id=proof['promotion_run_id'])
        with self.db.connect() as writer, closing(sqlite3.connect(self.snapshot)) as backup:
            writer.execute('INSERT INTO train_queue VALUES (?, ?, ?)',
                           ('develop', 1, json.dumps({'nodes': [asdict(node)]})))
            writer.backup(backup)
            backup.execute('PRAGMA journal_mode=DELETE')
        self.pin = hashlib.sha256(self.snapshot.read_bytes()).hexdigest()
        manifest = preview_migration(self.snapshot, snapshot_sha256=self.pin, target='develop')['manifest_digest']
        intent = dict(operation_id='merge:1', kind='merge', attempt=1, base_sha='b' * 40,
                      head_sha=delivery['head'], members=[delivery])
        receipt = dict(operation_id='merge:1', intent_digest=digest([manifest, intent]),
                       status='confirmed', result_sha=proof['landing_sha'])
        self.evidence: dict = dict(repository='HuAzurestar/hermes-evolis', target='develop', manifest_digest=manifest,
                             intents=[intent], outcomes=[receipt], deliveries=[delivery],
                             landings=[dict(proof, delivery=delivery)])
        self.export: dict = dict(repository=self.evidence['repository'], target='develop', source_id='fixture-a',
                                 revision=1, manifest_digest=manifest, journal_revision=4, journal_complete=True,
                                 operation_count=1, pending_writes=0, evidence_digest=_coverage(self.evidence))

    def source(self, change=None, **changes):
        pin = self.export | (change or {}) | changes
        return MigrationSource(pin, pin.copy)

    def plan(self, source, evidence=None):
        return prepare_rehearsal(self.snapshot, snapshot_sha256=self.pin, target='develop', source=source,
                                 evidence=self.evidence if evidence is None else evidence)

    def reject(self, message, action, *args):
        try:
            action(*args)
        except ValueError as exc:
            if message not in str(exc):
                raise
        else:
            self.fail(f'Expected {message}')


class PreflightTests(PreflightFixture):
    def test_matched_read_only_report_and_rehearsal_bind_journal_generation(self):
        observe = Mock(return_value=self.export)
        before = self.snapshot.read_bytes(), self.snapshot.stat().st_mtime_ns, deepcopy(self.evidence)
        with patch.object(Database, 'connect', side_effect=AssertionError('writer opened')):
            result = preflight_migration(self.snapshot, snapshot_sha256=self.pin, target='develop',
                                         source=MigrationSource(self.export, observe), evidence=self.evidence)
            plan = self.plan(self.source())
            newer = self.plan(self.source(journal_revision=5))
            repeated = self.plan(self.source(), self.evidence | {'outcomes': self.evidence['outcomes'] * 2})
        if before != (self.snapshot.read_bytes(), self.snapshot.stat().st_mtime_ns, self.evidence):
            self.fail('Modified inputs')
        if (observe.call_count != _OBSERVATIONS or result['blockers'] or result['cutover_allowed']
                or result['replay_allowed']):
            self.fail(result)
        if result['source_digest'] != digest(self.export) or result['report_digest'] != plan.report_digest:
            self.fail('Report did not bind the checkpoint')
        if plan != repeated or plan.identity(owner='lab', generation=1) == newer.identity(owner='lab', generation=1):
            self.fail('Wrong repeat or stale identity')

    def test_missing_or_malformed_observations_fail_closed(self):
        self.reject('migration_source_required', self.plan, None)
        self.reject('missing_source_checkpoint', self.plan, MigrationSource(self.export, Mock(return_value=None)))
        for key in self.export:
            incomplete = self.export.copy()
            del incomplete[key]
            with self.subTest(key=key):
                self.reject('Field required', MigrationSource, incomplete, Mock())
                self.reject('Field required', self.plan, MigrationSource(self.export, Mock(return_value=incomplete)))
        for change in [dict(pending_writes=False), dict(journal_complete=1), dict(revision=True),
                       dict(operation_count=-1), dict(source_id=''), dict(override=True)]:
            with self.subTest(change=change):
                self.reject('validation error', self.source, change)

    def test_independent_inventory_must_match_even_when_stable(self):
        for change in [dict(target='main'), dict(revision=2), dict(manifest_digest='f' * 64)]:
            self.reject('source_inventory_mismatch', self.plan, self.source(**change))
        self.reject('incomplete_journal', self.source, dict(journal_complete=False))
        self.reject('incomplete_journal', self.source, dict(journal_revision=0))
        self.reject('pending_write', self.source, dict(pending_writes=1))
        self.reject('journal_coverage_mismatch', self.plan, self.source(operation_count=2))
        self.reject('journal_coverage_mismatch', self.plan, self.source(evidence_digest='d' * 64))

    def test_deleted_pair_and_consistent_substitution_do_not_escape_coverage(self):
        empty = self.evidence | {'intents': [], 'outcomes': []}
        self.reject('journal_coverage_mismatch', self.plan, self.source(), empty)
        altered = deepcopy(self.evidence)
        altered['intents'][0]['attempt'] = 2
        altered['outcomes'][0]['intent_digest'] = digest([altered['manifest_digest'], altered['intents'][0]])
        self.reject('journal_coverage_mismatch', self.plan, self.source(), altered)
        unknown = deepcopy(self.evidence)
        unknown['outcomes'][0].update(status='unknown', result_sha=None)
        self.reject('write_unresolved', self.plan, self.source(evidence_digest=_coverage(unknown)), unknown)

    def test_changes_during_preflight_are_not_accepted(self):
        for key, value in [('source_id', 'fixture-b'), ('revision', 2), ('manifest_digest', 'b' * 64),
                           ('journal_revision', 5), ('operation_count', 2), ('evidence_digest', 'f' * 64)]:
            with self.subTest(key=key):
                read = Mock(side_effect=[self.export, self.export | {key: value}])
                self.reject('migration_source_changed', self.plan, MigrationSource(self.export, read))
        for change, error in [(dict(pending_writes=1), 'pending_write'),
                              (dict(journal_complete=False), 'incomplete_journal')]:
            read = Mock(side_effect=[self.export, self.export | change])
            self.reject(error, self.plan, MigrationSource(self.export, read))
        mutable = self.export.copy()
        source = MigrationSource(mutable, lambda: mutable)
        mutable['journal_revision'] += 1
        self.reject('migration_source_changed', self.plan, source)

    def test_late_pending_write_blocks_even_with_a_matching_merge_receipt(self):
        with self.db.connect() as writer:
            writer.execute('CREATE TABLE pending (operation_id TEXT PRIMARY KEY)')

            def observe():
                with closing(sqlite3.connect(self.db.path.as_uri() + '?mode=ro', uri=True)) as reader:
                    count = reader.execute('SELECT count(*) FROM pending').fetchone()[0]
                    return self.export | {'pending_writes': count}

            def concurrent_read(*args, **kwargs):
                view = preview_migration(*args, **kwargs)
                writer.execute("INSERT INTO pending VALUES ('late')")
                return view

            source = MigrationSource(observe(), observe)
            with patch('evolis.train.migration.preview_migration', side_effect=concurrent_read):
                self.reject('pending_write', self.plan, source)
            if not observe()['pending_writes'] or hashlib.sha256(self.snapshot.read_bytes()).hexdigest() != self.pin:
                self.fail('Lost the concurrent marker or changed the snapshot')

    def test_pinned_wal_reader_does_not_establish_freshness(self):
        sql = "SELECT revision FROM train_queue WHERE target='develop'"
        uri = self.db.path.as_uri() + '?mode=ro'

        def fresh():
            with closing(sqlite3.connect(uri, uri=True)) as reader:
                return self.export | {'revision': reader.execute(sql).fetchone()[0]}

        with self.db.connect() as writer, closing(sqlite3.connect(uri, uri=True)) as pinned:
            if writer.execute('PRAGMA journal_mode=WAL').fetchone() != ('wal',):
                self.fail('WAL unavailable')
            pinned.execute('BEGIN')
            initial = pinned.execute(sql).fetchone()
            source = MigrationSource(fresh(), fresh)
            writer.execute('BEGIN IMMEDIATE')
            writer.execute('UPDATE train_queue SET revision=revision+1')
            self.plan(source)  # Not committed yet.
            writer.commit()
            if pinned.execute(sql).fetchone() != initial or fresh()['revision'] == initial[0]:
                self.fail('Expected distinct read generations')
            self.reject('migration_source_changed', self.plan, source)
            self.reject('source_inventory_mismatch', self.plan, MigrationSource(fresh(), fresh))


class SQLitePreflightTests(PreflightFixture):
    def setUp(self):
        super().setUp()
        self.writer = self.enter_writer()
        self.writer.execute('CREATE TABLE train_migration_journal ('
                            'target, source_id, repository, snapshot_sha256, journal_revision, operation_count, '
                            'complete, deliveries_json, landings_json)')
        self.writer.execute('CREATE TABLE train_migration_operations ('
                            'target, operation_id, pending, intent_json, outcome_json)')
        self.writer.execute('INSERT INTO train_migration_journal VALUES (?,?,?,?,?,?,?,?,?)',
                            ('develop', 'fixture-a', self.export['repository'], self.pin, 4, 1, 1,
                             json.dumps(self.evidence['deliveries']), json.dumps(self.evidence['landings'])))
        self.writer.execute('INSERT INTO train_migration_operations VALUES (?,?,?,?,?)',
                            ('develop', 'merge:1', 0, json.dumps(self.evidence['intents'][0]),
                             json.dumps(self.evidence['outcomes'][0])))
        self.connections: list[sqlite3.Connection] = []
        self.reader = SQLiteObservation(self.db.path, self.connect)
        self.bound = MigrationSource.from_sqlite(self.export, self.reader)

    def enter_writer(self):
        writer = sqlite3.connect(self.db.path, isolation_level=None)
        self.addCleanup(writer.close)
        return writer

    def connect(self, uri):
        if uri != self.db.path.as_uri() + '?mode=ro&cache=private':
            self.fail('Read-only URI required')
        conn = sqlite3.connect(uri, uri=True)
        self.connections.append(conn)
        return conn

    def test_two_fresh_readers_and_matching_rehearsal_without_mutation(self):
        self.writer.execute("INSERT INTO train_migration_operations VALUES ('main','other',1,NULL,NULL)")
        before = list(self.writer.iterdump()), self.snapshot.read_bytes()
        with patch.object(Database, 'connect', side_effect=AssertionError('writer opened')):
            if self.plan(self.bound) != self.plan(self.source()):
                self.fail('Observed journal disagrees with independent pin')
        if len(self.connections) != _OBSERVATIONS or self.connections[0] is self.connections[1]:
            self.fail('Expected two new readers')
        for reader in self.connections:
            try:
                reader.execute('SELECT 1')
            except sqlite3.ProgrammingError:
                continue
            self.fail('Reader not closed')
        if before != (list(self.writer.iterdump()), self.snapshot.read_bytes()):
            self.fail('Observation changed source or snapshot')

    def test_wal_commit_between_queue_and_journal_cannot_mix_generations(self):
        commits = []

        def trace(statement):
            if 'FROM main.train_migration_journal' in statement and not commits:
                self.writer.execute('BEGIN IMMEDIATE')
                self.writer.execute('UPDATE train_queue SET revision=2')
                self.writer.execute('UPDATE train_migration_journal SET journal_revision=5')
                self.writer.execute('UPDATE train_migration_operations SET pending=1')
                self.writer.commit()
                commits.append(statement)

        def concurrent(uri):
            conn = self.connect(uri)
            conn.set_trace_callback(trace)
            return conn

        source = MigrationSource.from_sqlite(self.export, SQLiteObservation(self.db.path, concurrent))
        self.reject('pending_write', self.plan, source)

        # The first observation must still see the old, clean journal; only the second refuses.
        if len(self.connections) != _OBSERVATIONS or len(commits) != 1:
            self.fail('Mixed old queue and new pending journal')
        self.writer.execute('UPDATE train_migration_operations SET pending=0')
        observed, _ = self.reader.read('develop')
        if (observed['revision'], observed['journal_revision']) != (2, 5):
            self.fail('New reader lost committed generation')

    def test_uncommitted_and_rolled_back_changes_stay_invisible(self):
        self.writer.execute('BEGIN IMMEDIATE')
        self.writer.execute('UPDATE train_migration_operations SET pending=1')
        self.writer.execute('UPDATE train_migration_journal SET complete=0')
        self.writer.execute('UPDATE train_queue SET revision=2')
        before = self.plan(self.bound)
        self.writer.rollback()
        if before != self.plan(self.bound):
            self.fail('Dirty reads changed rehearsal')

    def test_missing_stale_incomplete_or_conflicting_journal_blocks(self):
        cases = [
            ('UPDATE train_migration_journal SET journal_revision=5', 'migration_source_changed'),
            ("UPDATE train_migration_journal SET source_id='fixture-b'", 'migration_source_changed'),
            ('UPDATE train_migration_journal SET complete=0', 'incomplete_journal'),
            ('UPDATE train_migration_journal SET operation_count=0', 'journal_coverage_mismatch'),
            ('DELETE FROM train_migration_journal', 'journal_header_required'),
            ('INSERT INTO train_migration_journal SELECT * FROM train_migration_journal', 'journal_header_required'),
            ('DELETE FROM train_migration_operations', 'journal_coverage_mismatch'),
            ('UPDATE train_migration_operations SET pending=1', 'pending_write'),
            ('UPDATE train_migration_operations SET outcome_json=NULL', 'pending_write'),
            ("UPDATE train_migration_operations SET operation_id='other'", 'journal_operation_mismatch'),
            ('INSERT INTO train_migration_operations SELECT * FROM train_migration_operations',
             'journal_operation_mismatch'),
            ('DELETE FROM train_queue', 'source_queue_required'),
            ('UPDATE train_queue SET revision=2', 'migration_source_changed'),
            ("UPDATE train_migration_journal SET landings_json='[]'", 'migration_source_changed'),
            ("UPDATE train_migration_journal SET snapshot_sha256='wrong'", 'migration_source_changed'),
            ("UPDATE train_migration_operations SET pending='0'", 'pending_write'),
            ("""UPDATE train_queue SET state_json='{"nodes":[]}'""", 'migration_source_changed'),
        ]
        backup = sqlite3.connect(':memory:')
        self.addCleanup(backup.close)
        self.writer.backup(backup)
        for sql, reason in cases:
            with self.subTest(sql=sql):
                self.writer.execute('BEGIN')
                self.writer.execute(sql)
                self.writer.commit()
                self.reject(reason, self.plan, self.bound)
                backup.backup(self.writer)

    def test_wrong_database_or_pinned_reader_is_rejected(self):
        detached = SQLiteObservation(self.snapshot, self.connect)
        self.reject('independent_source_required', self.plan, MigrationSource.from_sqlite(self.export, detached))
        uri = self.db.path.as_uri() + '?mode=ro'
        wrong = SQLiteObservation(self.snapshot, lambda _: sqlite3.connect(uri, uri=True))
        self.reject('source_database_mismatch', wrong.read, 'develop')
        reader = self.connect(self.db.path.as_uri() + '?mode=ro&cache=private')
        reader.execute('BEGIN')
        reader.execute('SELECT * FROM train_queue').fetchall()
        self.reject('fresh_reader_required', SQLiteObservation(self.db.path, lambda _: reader).read, 'develop')

    def test_same_count_replacement_and_unknown_result_block(self):
        intent = self.evidence['intents'][0] | {'attempt': 2}
        outcome = self.evidence['outcomes'][0] | {'intent_digest': digest([self.export['manifest_digest'], intent])}
        self.writer.execute('UPDATE train_migration_operations SET intent_json=?, outcome_json=?',
                            (json.dumps(intent), json.dumps(outcome)))
        self.reject('migration_source_changed', self.plan, self.bound)
        outcome.update(status='unknown', result_sha=None)
        self.writer.execute('UPDATE train_migration_operations SET outcome_json=?', (json.dumps(outcome),))
        self.reject('pending_write', self.plan, self.bound)

    def test_independent_component_revision_and_tail_fence(self):
        key = 'train-board:develop'
        board = json.dumps({'run_id': key, 'revision': 1, 'nodes': []})
        self.writer.execute('INSERT INTO run_state VALUES (?, 1, ?)', (key, board))
        self.reject('migration_source_changed', self.plan, self.bound)
        self.writer.execute('UPDATE run_state SET revision=2')
        self.reject('source_component_mismatch', self.plan, self.bound)
        key = 'train-tail:develop'
        self.writer.execute('INSERT INTO run_state VALUES (?, 1, ?)', (key, json.dumps({'run_id': key, 'revision': 1})))
        self.reject('tail_history_review', self.plan, self.bound)

    def test_v4_observation_binds_actual_version_without_authority(self):
        self.writer.execute(ALLOCATION_SCHEMA)
        self.writer.execute('PRAGMA user_version=4')
        self.reject('migration_source_changed', self.plan, self.bound)
        with closing(sqlite3.connect(self.snapshot)) as backup:
            backup.execute(ALLOCATION_SCHEMA)
            backup.execute('PRAGMA user_version=4')
        self.pin = hashlib.sha256(self.snapshot.read_bytes()).hexdigest()
        report = preview_migration(self.snapshot, snapshot_sha256=self.pin, target='develop')
        manifest = report['manifest_digest']
        self.writer.execute('UPDATE train_migration_journal SET snapshot_sha256=?', (self.pin,))
        outcome = self.evidence['outcomes'][0] | {'intent_digest': digest([manifest, self.evidence['intents'][0]])}
        self.writer.execute('UPDATE train_migration_operations SET outcome_json=?', (json.dumps(outcome),))
        self.evidence.update(manifest_digest=manifest, outcomes=[outcome])
        pin = self.export | {'manifest_digest': manifest, 'evidence_digest': _coverage(self.evidence)}
        before = list(self.writer.iterdump()), self.snapshot.read_bytes()
        with patch.object(Database, 'connect', side_effect=AssertionError('writer opened')):
            result = preflight_migration(self.snapshot, snapshot_sha256=self.pin, target='develop',
                                         source=MigrationSource.from_sqlite(pin, self.reader), evidence=self.evidence)
        if (result['blockers'] or result['cutover_allowed'] or result['replay_allowed']
                or manifest == self.export['manifest_digest'] or result['manifest_digest'] != manifest
                or before != (list(self.writer.iterdump()), self.snapshot.read_bytes())):
            self.fail('Unpinned or mutating v4 observation')

    def test_wal_schema_and_start_are_read_with_queue_generation(self):
        committed = []

        def trace(statement):
            if 'FROM main.train_queue' in statement and not committed:
                self.writer.execute('BEGIN IMMEDIATE')
                self.writer.execute(ALLOCATION_SCHEMA)
                self.writer.execute('PRAGMA user_version=4')
                self.writer.execute('UPDATE train_queue SET revision=2')
                self.writer.execute("INSERT INTO run_state VALUES ('train-start:unknown',0,'{}')")
                self.writer.commit()
                committed.append(statement)

        def concurrent(uri):
            conn = self.connect(uri)
            conn.set_trace_callback(trace)
            return conn

        first, _ = SQLiteObservation(self.db.path, concurrent).read('develop')
        if len(committed) != 1 or first['manifest_digest'] != self.export['manifest_digest']:
            self.fail('Mixed old schema and new queue')
        self.reject('start_reconciliation_required', self.reader.read, 'develop')

    def test_unrecognized_write_result_is_not_a_completed_operation(self):
        outcome = self.evidence['outcomes'][0] | {'status': 'unrecognized'}
        self.writer.execute('UPDATE train_migration_operations SET outcome_json=?', (json.dumps(outcome),))
        self.reject('pending_write', self.reader.read, 'develop')

    def test_detached_copy_with_pending_journal_cannot_hide_it(self):
        self.writer.execute('UPDATE train_migration_operations SET pending=1')
        self.check_copy('pending_write')

    def check_copy(self, reason=None):
        with closing(sqlite3.connect(self.snapshot)) as backup:
            self.writer.backup(backup)
            backup.execute('PRAGMA journal_mode=DELETE')

        def state():
            return self.snapshot.read_bytes(), self.snapshot.stat().st_mtime_ns, set(self.root.iterdir())

        original = state()
        checksum = hashlib.sha256(original[0]).hexdigest()

        def preview():
            return preview_migration(self.snapshot, snapshot_sha256=checksum, target='develop')

        with patch.object(Database, 'connect', side_effect=AssertionError('writer opened')):
            if reason:
                self.reject(reason, preview)
            elif preview()['cutover_allowed'] is not False:
                self.fail('Preview granted authority')
        if state() != original:
            self.fail('Preview changed backup or created sidecars')

    def test_embedded_complete_empty_and_absent_journal(self):
        self.check_copy()
        self.writer.execute(ALLOCATION_SCHEMA)
        self.writer.execute('PRAGMA user_version=4')
        self.check_copy()
        self.writer.execute('DELETE FROM train_migration_operations')
        self.writer.execute('UPDATE train_migration_journal SET operation_count=0')
        self.check_copy()
        self.writer.execute('DROP TABLE train_migration_operations')
        self.check_copy('incomplete_migration_journal')
        self.writer.execute('DROP TABLE train_migration_journal')
        self.check_copy()

    def test_embedded_header_scope_and_exact_coverage(self):
        cases = [
            ('DELETE FROM train_migration_journal', 'journal_header_required'),
            ('INSERT INTO train_migration_journal SELECT * FROM train_migration_journal', 'journal_header_required'),
            ('UPDATE train_migration_journal SET complete=0', 'incomplete_journal'),
            ('UPDATE train_migration_journal SET source_id=NULL', 'invalid_journal_header'),
            ("UPDATE train_migration_journal SET operation_count='1'", 'invalid_journal_header'),
            ('UPDATE train_migration_journal SET operation_count=1.0', 'invalid_journal_header'),
            ('UPDATE train_migration_journal SET operation_count=0', 'journal_coverage_mismatch'),
            ('DELETE FROM train_migration_operations', 'journal_coverage_mismatch'),
            ('UPDATE train_migration_operations SET target=NULL', 'journal_header_required'),
            ("UPDATE train_migration_operations SET target='main'", 'journal_header_required'),
            ("UPDATE train_migration_journal SET deliveries_json='[{}]'", 'invalid_journal_payload'),
            ('ALTER TABLE train_migration_operations RENAME COLUMN intent_json TO missing',
             'incomplete_migration_journal'),
        ]
        with closing(sqlite3.connect(':memory:')) as original:
            self.writer.backup(original)
            for sql, reason in cases:
                with self.subTest(sql=sql):
                    original.backup(self.writer)
                    self.writer.execute(sql)
                    self.check_copy(reason)

    def test_embedded_other_target_cannot_supply_selected_coverage(self):
        self.writer.execute("INSERT INTO train_migration_journal SELECT 'main', source_id, repository, "
                            "snapshot_sha256, journal_revision, operation_count, complete, deliveries_json, "
                            "landings_json FROM train_migration_journal")
        self.writer.execute("UPDATE train_migration_operations SET target='main'")
        self.check_copy('journal_coverage_mismatch')
        self.writer.execute("INSERT INTO train_migration_operations SELECT 'develop', operation_id, pending, "
                            "intent_json, outcome_json FROM train_migration_operations")
        self.check_copy()

    def test_embedded_duplicate_operation_cannot_fill_missing_slot(self):
        self.writer.execute('UPDATE train_migration_journal SET operation_count=2')
        self.writer.execute('INSERT INTO train_migration_operations SELECT * FROM train_migration_operations')
        self.check_copy('journal_operation_mismatch')

    def test_embedded_request_and_result_must_match_row_identity(self):
        intent, outcome = self.evidence['intents'][0], self.evidence['outcomes'][0]
        mismatch = 'journal_operation_mismatch'
        cases = [
            (intent | {'operation_id': 'other'}, outcome, mismatch),
            (intent, outcome | {'operation_id': 'other'}, mismatch),
            ({}, outcome, mismatch),
            (intent, {'status': 'confirmed'}, mismatch),
            (intent | {'members': []}, outcome, 'invalid_journal_payload'),
            (intent, outcome | {'result_sha': None}, 'invalid_journal_payload'),
            (intent, outcome | {'status': 'unknown'}, 'pending_write'),
        ]
        for request, result, reason in cases:
            with self.subTest(reason=reason):
                self.writer.execute('UPDATE train_migration_operations SET intent_json=?, outcome_json=?',
                                    (json.dumps(request), json.dumps(result)))
                self.check_copy(reason)
        self.writer.execute('UPDATE train_migration_operations SET intent_json=?',
                            ('{"operation_id":"other","operation_id":"merge:1"}',))
        self.check_copy('duplicate_snapshot_key')
