import hashlib
import json
import shutil
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

from pydantic import ValidationError

from evolis.core.trajectory.v1_store import SQLiteTrajectoryStore
from evolis.ports.trajectory import EVENT_SCHEMA, RUN_HEADER_SCHEMA, RunHeader, TrajectoryEvent
from evolis.storage.database import MIGRATIONS, Database
from evolis.storage.state import append_audit, load_run, save_run


def header(run_id='run-1', **fields):
    return RunHeader.model_validate({
        'schema': RUN_HEADER_SCHEMA, 'run_id': run_id, 'repository': 'owner/repo', 'sha': 'a' * 40,
        'experiment_vector': {'asset_refs': {'workflow': 'build@v1'}, 'fingerprints': {},
                              'runtime': 'hermes', 'tier': 1, 'baseline': {'primary': 'b' * 40}},
        'work_snapshot': {'repositories': {'primary': {'head_sha': 'a' * 40, 'dirty': False}}},
        **fields,
    })


def event(run_id='run-1', **fields):
    return TrajectoryEvent.model_validate_json(json.dumps({
        'schema': EVENT_SCHEMA, 'run_id': run_id, 'event_type': 'llm.usage',
        'ts': '2026-04-01T01:00:00+01:00', **fields,
    }))


class SQLiteTrajectoryStoreTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = Database.for_profile(self.root)
        self.store = SQLiteTrajectoryStore.for_profile(self.root)

    def test_round_trip_and_per_run_append_order_after_reopen(self):
        first = event(ts='2026-04-03T12:00:00Z', tokens={'input': 0}, cost={'usd': 0, 'source': 'catalog'})
        second = event(event_type='friction_detected', friction_code='F4', duration_ms=0)
        self.store.write_header(header('run-2'))
        self.store.write_header(header())
        self.store.append_event(first)
        self.store.append_event(event('run-2'))
        self.store.append_event(second)
        self.store.append_event(second)  # Identical envelopes can be distinct occurrences.

        reopened = SQLiteTrajectoryStore.for_profile(self.root)
        self.assertEqual(reopened.read_header('run-1'), header())
        self.assertEqual(list(reopened.iter_headers()), [header(), header('run-2')])
        self.assertEqual(list(reopened.iter_events('run-1')), [first, second, second])
        self.assertEqual(list(reopened.iter_events('run-2')), [event('run-2')])
        self.assertIsNone(reopened.read_header('unknown'))
        self.assertIsNone(reopened.read_requirement_snapshot('unknown'))
        self.assertEqual(list(reopened.iter_events('unknown')), [])

    def test_missing_header_cannot_create_orphan_event_or_payload(self):
        for payload in (None, b'sanitized'):
            with self.subTest(payload=payload), self.assertRaises(sqlite3.IntegrityError):
                self.store.append_event(event(), payload=payload)
        with self.db.connect() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM trajectory_events').fetchone(), (0,))
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM blob_objects').fetchone(), (0,))

    def test_invalid_contract_changes_are_rejected_before_storing_blobs(self):
        invalid_header = header()
        invalid_header.experiment_vector.baseline['primary'] = 'HEAD'
        with self.assertRaises(ValidationError):
            self.store.write_header(invalid_header, requirement_snapshot=b'snapshot')
        self.store.write_header(header())
        invalid_event = event().model_copy(update={'event_type': 'friction_detected'})
        with self.assertRaises(ValidationError):
            self.store.append_event(invalid_event, payload=b'payload')
        self.assertFalse((self.root / 'evolis' / 'blobs').exists())
        self.assertEqual(list(self.store.iter_events('run-1')), [])

    def test_header_retry_is_idempotent_but_changes_are_rejected(self):
        self.store.write_header(header(), requirement_snapshot=b'snapshot')
        self.store.append_event(event())
        self.store.write_header(header(), requirement_snapshot=b'snapshot')
        with self.assertRaisesRegex(ValueError, 'different contents'):
            self.store.write_header(header(sha='c' * 40), requirement_snapshot=b'snapshot')
        with self.assertRaisesRegex(ValueError, 'different contents'):
            self.store.write_header(header(), requirement_snapshot=b'other snapshot')
        self.assertEqual(list(self.store.iter_headers()), [header()])
        self.assertEqual(list(self.store.iter_events('run-1')), [event()])
        self.assertEqual(self.store.read_requirement_snapshot('run-1'), b'snapshot')

    def test_opaque_data_is_content_addressed_and_verified_on_opt_in_reads(self):
        payload = b'redacted metadata\x00' * 4000
        sha = hashlib.sha256(payload).hexdigest()
        self.store.write_header(header(), requirement_snapshot=payload)
        self.store.append_event(event(), payload=payload)
        self.store.append_event(event())
        with self.db.connect() as conn:
            self.assertEqual(conn.execute('SELECT sha, byte_count FROM blob_objects').fetchall(), [(sha, len(payload))])
            header_json, snapshot_sha = conn.execute(
                'SELECT header_json, requirement_snapshot_sha FROM trajectory_run_headers',
            ).fetchone()
            stored_events = conn.execute('SELECT event_json, payload_sha FROM trajectory_events ORDER BY event_id')
            self.assertEqual(snapshot_sha, sha)
            self.assertEqual(json.loads(header_json), header().model_dump(mode='json'))
            self.assertEqual([(json.loads(row), ref) for row, ref in stored_events],
                             [(event().model_dump(mode='json'), sha), (event().model_dump(mode='json'), None)])
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute('DELETE FROM blob_objects WHERE sha = ?', (sha,))

        self.assertEqual(self.store.read_requirement_snapshot('run-1'), payload)
        self.assertEqual(list(self.store.iter_events_with_payloads('run-1')), [(event(), payload), (event(), None)])
        (self.root / 'evolis' / 'blobs' / sha[:2] / sha).write_bytes(b'corrupt')
        self.assertEqual(list(self.store.iter_headers()), [header()])
        self.assertEqual(list(self.store.iter_events('run-1')), [event(), event()])
        with self.assertRaisesRegex(OSError, 'integrity'):
            self.store.read_requirement_snapshot('run-1')
        with self.assertRaisesRegex(OSError, 'integrity'):
            list(self.store.iter_events_with_payloads('run-1'))

    def test_sensitive_diagnostics_never_write_payload_files_or_rows(self):
        self.store.write_header(header())
        kinds = ('secret_used', 'host_approval_event', 'human_decision')
        for kind in kinds:
            envelope = event(event_type=kind)
            for payload in (b'', b'raw payload'):
                with self.subTest(kind=kind, payload=payload), self.assertRaisesRegex(ValueError, 'not allow'):
                    self.store.append_event(envelope, payload=payload)
            self.store.append_event(envelope)
        with self.db.connect() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM blob_objects').fetchone(), (0,))
        self.assertFalse((self.root / 'evolis' / 'blobs').exists())
        self.assertEqual(list(self.store.iter_events('run-1')), [event(event_type=kind) for kind in kinds])

    def test_rows_cannot_be_mutated_deleted_or_replaced(self):
        self.store.write_header(header())
        self.store.append_event(event())
        statements = (
            'UPDATE trajectory_run_headers SET header_json = ?',
            'DELETE FROM trajectory_run_headers WHERE run_id = ?',
            "INSERT OR REPLACE INTO trajectory_run_headers VALUES (?, '{}', NULL)",
            'UPDATE trajectory_events SET event_json = ?',
            'DELETE FROM trajectory_events WHERE run_id = ?',
            "INSERT OR REPLACE INTO trajectory_events (event_id, run_id, event_json) VALUES (1, ?, '{}')",
        )
        # A plain SQLite connection with the default recursive_triggers setting
        # cannot bypass the replace guards, even without the connection policy.
        with closing(sqlite3.connect(self.db.path, isolation_level=None)) as conn:
            for statement in statements:
                with self.subTest(statement=statement), self.assertRaisesRegex(
                    sqlite3.IntegrityError, 'immutable|append-only',
                ):
                    conn.execute(statement, ('run-1',))
        self.assertEqual(self.store.read_header('run-1'), header())
        self.assertEqual(list(self.store.iter_events('run-1')), [event()])

    def test_parallel_writers_preserve_each_writers_order(self):
        barrier = Barrier(4)

        def worker(index):
            store = SQLiteTrajectoryStore.for_profile(self.root)
            barrier.wait(timeout=10)
            store.write_header(header())
            for number in range(12):
                store.append_event(event(turn_id=str(index), tool_call_id=str(number)))

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(worker, range(4)))
        events = list(self.store.iter_events('run-1'))
        self.assertEqual(len(events), 48)
        for index in range(4):
            self.assertEqual([row.tool_call_id for row in events if row.turn_id == str(index)],
                             [str(number) for number in range(12)])

    def test_upgrade_previous_version_with_existing_foundation_rows_and_reopen(self):
        directory = self.root / 'previous-migrations'
        directory.mkdir()
        shutil.copy(MIGRATIONS / '0001_foundation.sql', directory)
        previous = Database(self.db.path, migrations=directory)
        snapshot = {'run_id': 'run-1', 'revision': 3}
        with previous.connect() as conn:
            self.assertEqual(conn.execute('PRAGMA user_version').fetchone(), (1,))
            save_run(conn, snapshot)
            append_audit(conn, 'run.created', actor='operator', run_id='run-1')

        self.store.write_header(header())
        self.store.append_event(event())
        with self.db.connect() as conn:
            self.assertEqual(conn.execute('PRAGMA user_version').fetchone(), (2,))
            self.assertEqual(load_run(conn, 'run-1'), snapshot)
            self.assertEqual(conn.execute('SELECT event_type FROM audit_events').fetchall(), [('run.created',)])
            self.assertEqual(conn.execute('PRAGMA foreign_key_check').fetchall(), [])
        reopened = SQLiteTrajectoryStore.for_profile(self.root)
        self.assertEqual(reopened.read_header('run-1'), header())
        self.assertEqual(list(reopened.iter_events('run-1')), [event()])
