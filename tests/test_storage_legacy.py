import json
from pathlib import Path
import tempfile
import unittest

from evolis.storage.database import Database
from evolis.storage.legacy import import_legacy_runs
from evolis.storage.state import load_run, save_run


class LegacyImportTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.profile = root / 'profile'
        self.runs = self.profile / 'evolis' / 'runs'
        self.database = Database(root / 'state.sqlite3')

    def snapshot(self, run_id, revision, summary='原始快照'):
        return {
            'schema': 'evolis.run/v1',
            'run_id': run_id,
            'revision': revision,
            'definition': {
                'schema': 'evolis.workflow/v1',
                'id': 'example',
                'tasks': [{'id': 'A', 'rely': []}, {'id': 'B', 'rely': ['A']}],
            },
            'task_states': {'A': 'P' if revision == 0 else 'R', 'B': 'C'},
            'decisions': [{'kind': 'checkout', 'task_name': 'A'} for _ in range(revision)],
            'summary': summary,
        }

    def write_snapshot(self, snapshot):
        path = self.runs / snapshot['run_id'] / 'run.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(snapshot, ensure_ascii=False), encoding='utf-8')
        return path

    def test_import_preserves_snapshot_and_source_and_is_idempotent(self):
        snapshot = self.snapshot('a' * 32, 1)
        source = self.write_snapshot(snapshot)
        staging = self.runs / ('b' * 32) / '.run-abandoned.tmp'
        staging.parent.mkdir()
        staging.write_text('not a committed snapshot', encoding='utf-8')
        before = {path.relative_to(self.runs): (path.read_bytes(), path.stat().st_mtime_ns)
                  for path in (source, staging)}

        self.assertEqual(import_legacy_runs(self.profile, self.database), 1)
        self.assertEqual(import_legacy_runs(self.profile, self.database), 0)
        with self.database.connect() as conn:
            self.assertEqual(load_run(conn, snapshot['run_id']), snapshot)
            self.assertIsNone(load_run(conn, staging.parent.name))
        after = {path.relative_to(self.runs): (path.read_bytes(), path.stat().st_mtime_ns)
                 for path in self.runs.rglob('*') if path.is_file()}
        self.assertEqual(after, before)

    def test_only_higher_legacy_revision_replaces_sqlite_snapshot(self):
        legacy = [self.snapshot(char * 32, 1) for char in 'abc']
        existing = [self.snapshot(snapshot['run_id'], revision, 'SQLite snapshot')
                    for snapshot, revision in zip(legacy, (0, 1, 2))]
        for snapshot in legacy:
            self.write_snapshot(snapshot)
        with self.database.connect() as conn:
            for snapshot in existing:
                self.assertTrue(save_run(conn, snapshot))

        self.assertEqual(import_legacy_runs(self.profile, self.database), 1)
        with self.database.connect() as conn:
            self.assertEqual([load_run(conn, snapshot['run_id']) for snapshot in legacy],
                             [legacy[0], *existing[1:]])

    def test_malformed_committed_snapshot_rolls_back_prior_inserts_and_updates(self):
        existing = self.snapshot('a' * 32, 0)
        new = self.snapshot('b' * 32, 0)
        self.write_snapshot(self.snapshot(existing['run_id'], 1))
        self.write_snapshot(new)
        # RunStore visits this ID after both valid snapshots.
        malformed = self.write_snapshot(self.snapshot('c' * 32, 0))
        malformed.write_text('{', encoding='utf-8')
        with self.database.connect() as conn:
            self.assertTrue(save_run(conn, existing))

        with self.assertRaisesRegex(ValueError, 'invalid committed Run'):
            import_legacy_runs(self.profile, self.database)

        with self.database.connect() as conn:
            self.assertEqual(load_run(conn, existing['run_id']), existing)
            self.assertIsNone(load_run(conn, new['run_id']))
        self.assertEqual(malformed.read_text(encoding='utf-8'), '{')

    def test_missing_runs_directory_is_a_no_op(self):
        self.assertEqual(import_legacy_runs(self.profile, self.database), 0)
        self.assertFalse(self.profile.exists())
