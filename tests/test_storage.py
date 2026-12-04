import hashlib
import shutil
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

from evolis.storage.blobs import BlobStore
from evolis.storage.database import BUSY_TIMEOUT_MS, MIGRATIONS, Database
from evolis.storage.state import append_audit, load_run, save_run


class StorageTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.database = Database.for_profile(self.root)

    def test_fresh_database_and_reopen(self):
        for _ in range(2):
            with self.database.connect() as conn:
                self.assertEqual(conn.execute('PRAGMA user_version').fetchone(), (1,))
                self.assertEqual(conn.execute('PRAGMA foreign_keys').fetchone(), (1,))
                self.assertEqual(conn.execute('PRAGMA journal_mode').fetchone(), ('wal',))
                self.assertEqual(conn.execute('PRAGMA busy_timeout').fetchone(), (BUSY_TIMEOUT_MS,))

    def test_upgrade_and_migration_collision(self):
        with self.database.connect() as conn:
            append_audit(conn, 'settings.changed', actor='operator')
        migrations = self.root / 'migrations'
        shutil.copytree(MIGRATIONS, migrations)
        (migrations / '0002_stats.sql').write_text('CREATE TABLE stats(id INTEGER);', encoding='utf-8')
        upgraded = Database(self.database.path, migrations=migrations)
        for _ in range(2):
            with upgraded.connect() as conn:
                self.assertEqual(conn.execute('PRAGMA user_version').fetchone(), (2,))
                self.assertEqual(conn.execute('SELECT actor FROM audit_events').fetchone(), ('operator',))
                self.assertEqual(conn.execute('SELECT * FROM stats').fetchall(), [])
        with self.assertRaisesRegex(ValueError, 'Unsupported database schema version'):
            with self.database.connect():
                pass
        (migrations / '0002_conflict.sql').touch()
        with self.assertRaisesRegex(ValueError, 'Duplicate migration number'):
            with upgraded.connect():
                pass

    def test_failed_migration_rolls_back(self):
        with self.database.connect():
            pass
        migrations = self.root / 'migrations'
        shutil.copytree(MIGRATIONS, migrations)
        path = migrations / '0002_invalid.sql'
        for statement in ('COMMIT;', 'NO SUCH SQL;'):
            path.write_text('CREATE TABLE abandoned(id INTEGER); ' + statement, encoding='utf-8')
            with self.assertRaises(sqlite3.DatabaseError):
                with Database(self.database.path, migrations=migrations).connect():
                    pass
            with self.database.connect() as conn:
                self.assertEqual(conn.execute('PRAGMA user_version').fetchone(), (1,))
                self.assertIsNone(conn.execute('SELECT name FROM sqlite_master WHERE name = ?', ('abandoned',)).fetchone())

    def test_concurrent_first_open_readers_and_writers(self):
        barrier = Barrier(6)

        def client(index):
            barrier.wait(timeout=10)
            with self.database.connect() as conn:
                for counter in range(30):
                    if index < 2:
                        conn.execute('SELECT COUNT(*) FROM audit_events').fetchone()
                    else:
                        append_audit(conn, 'tool.completed', actor=str(index), details={'counter': counter})

        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(client, range(6)))
        with self.database.connect() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM audit_events').fetchone(), (120,))

    def test_reader_snapshot_does_not_block_writer(self):
        with self.database.connect() as reader:
            reader.execute('BEGIN')
            self.assertEqual(reader.execute('SELECT COUNT(*) FROM audit_events').fetchone(), (0,))
            with self.database.connect() as writer:
                append_audit(writer, 'settings.changed', actor='operator')
            self.assertEqual(reader.execute('SELECT COUNT(*) FROM audit_events').fetchone(), (0,))
            reader.commit()
            self.assertEqual(reader.execute('SELECT COUNT(*) FROM audit_events').fetchone(), (1,))

    def test_blob_round_trip_dedup_and_integrity(self):
        store = BlobStore(self.root / 'blobs')
        payload = b'\x00log output' * 100000
        sha = hashlib.sha256(payload).hexdigest()
        with self.database.connect() as conn:
            self.assertEqual(store.put(conn, payload), sha)
            self.assertEqual(store.put(conn, payload), sha)
            self.assertEqual(conn.execute('SELECT sha, byte_count FROM blob_objects').fetchall(), [(sha, len(payload))])
            append_audit(conn, 'tool.completed', actor='worker', blob_sha=sha)
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute('DELETE FROM blob_objects WHERE sha = ?', (sha,))
        self.assertEqual(store.get(sha), payload)
        with self.assertRaises(ValueError):
            store.get('../outside')
        with self.assertRaises(FileNotFoundError):
            store.get('0' * 64)
        (store.root / sha[:2] / sha).write_bytes(b'corrupt')
        with self.assertRaisesRegex(OSError, 'integrity'):
            store.get(sha)

    def test_append_only_audit(self):
        with self.database.connect() as conn:
            first = append_audit(conn, 'settings.changed', actor='operator')
            second = append_audit(conn, 'approval.recorded', actor='reviewer', run_id='example')
            self.assertGreater(second, first)
            for statement in (
                'UPDATE audit_events SET actor = ? WHERE event_id = ?',
                'DELETE FROM audit_events WHERE actor = ? AND event_id = ?',
                "INSERT OR REPLACE INTO audit_events (actor, event_id, event_type, details_json) VALUES (?, ?, 'other', '{}')",
            ):
                with self.assertRaisesRegex(sqlite3.IntegrityError, 'append-only'):
                    conn.execute(statement, ('operator', first))
            with self.assertRaises(sqlite3.IntegrityError):
                append_audit(conn, 'tool.completed', actor='worker', blob_sha='0' * 64)
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM audit_events').fetchone(), (2,))

    def test_run_state_survives_reopen_without_downgrade(self):
        snapshot = {'run_id': 'run-1', 'revision': 2, 'task_states': {'develop': 'R'}}
        with self.database.connect() as conn:
            self.assertTrue(save_run(conn, snapshot))
        with Database.for_profile(self.root).connect() as conn:
            self.assertFalse(save_run(conn, dict(snapshot, revision=1)))
            self.assertEqual(load_run(conn, snapshot['run_id']), snapshot)
            self.assertIsNone(load_run(conn, 'missing'))
