"""Exercise the projection's schema publication with independent SQLite readers."""
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

from evolis.storage import rollups


class RollupSchemaTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.folder = self.root / 'evolis'
        self.folder.mkdir()
        self.path = self.folder / 'dashboard-rollups-v3.sqlite3'

    def refresh(self):
        rollups.refresh(self.root, self.unexpected_projection, str)

    @staticmethod
    def unexpected_projection(*_args):
        raise AssertionError('fixture has no Run snapshots')

    def test_reader_cannot_see_uncommitted_schema_during_refresh(self):
        entered, release = Event(), Event()
        connect = sqlite3.connect

        def trace(statement):
            if statement.lstrip().startswith('CREATE TABLE IF NOT EXISTS runs_lite'):
                entered.set()
                release.wait(5)

        class GatedWriter(sqlite3.Connection):
            def executescript(self, sql):
                self.set_trace_callback(trace)
                try:
                    return super().executescript(sql)
                finally:
                    self.set_trace_callback(None)

        def connect_for_refresh(database, **kwargs):
            if database == self.path:
                return connect(database, factory=GatedWriter, **kwargs)
            return connect(database, **kwargs)

        with ThreadPoolExecutor(max_workers=1) as pool, patch.object(sqlite3, 'connect', connect_for_refresh):
            refresh = pool.submit(self.refresh)
            try:
                self.assertTrue(entered.wait(5), 'writer never reached the DDL gate')
                with closing(connect(self.path.as_uri() + '?mode=ro', uri=True, timeout=0.05)) as observer:
                    visible = observer.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                with rollups.read_index(self.root) as reader:
                    self.assertEqual(visible, [], 'writer exposed uncommitted schema')
                    self.assertIsNone(reader)
                self.assertFalse(refresh.done(), 'read must return before the writer is released')
            finally:
                release.set()
            refresh.result(timeout=5)

        with rollups.read_index(self.root) as reader:
            assert reader is not None
            self.assertEqual(reader.execute('SELECT count(*) FROM runs_lite').fetchone()[0], 0)

    def test_reader_rejects_legacy_partial_schema_without_repair(self):
        with closing(sqlite3.connect(self.path)) as writer:
            writer.execute('CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        before = self.path.read_bytes()
        with rollups.read_index(self.root) as reader:
            self.assertIsNone(reader)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.folder.iterdir()), [self.path])
        self.refresh()  # Only the writer can finish a partial schema.
        with rollups.read_index(self.root) as reader:
            assert reader is not None
            self.assertEqual(reader.execute('SELECT count(*) FROM daily_rollups').fetchone()[0], 0)

    def test_reader_accepts_complete_v3_without_writer_or_new_marker(self):
        self.refresh()
        with closing(sqlite3.connect(self.path)) as writer, writer:
            writer.execute('DELETE FROM metadata')  # No new readiness marker; existing schema is enough.
        with rollups.read_index(self.root) as reader:
            assert reader is not None
            self.assertEqual(reader.execute('SELECT count(*) FROM metadata').fetchone()[0], 0)
            with self.assertRaisesRegex(sqlite3.OperationalError, 'readonly'):
                reader.execute("INSERT INTO metadata VALUES ('unexpected', 'write')")
