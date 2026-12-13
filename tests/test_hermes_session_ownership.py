"""Hermes peer stamps, independent delegates and lineage fences for local wake."""

# ruff: noqa: PT009 - unittest suite uses TestCase assertions even under python -O

import json
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from evolis.adapters.hermes.external_wake_cli import session_ownership

ROOT = 'local-' + 'a' * 64
CHILD = 'local-' + 'b' * 64


class SessionOwnershipTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.db = self.home / 'state.db'
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute('''CREATE TABLE sessions (
                id TEXT PRIMARY KEY, source TEXT, created_source TEXT, parent_session_id TEXT,
                chat_id TEXT, end_reason TEXT, model_config TEXT)''')
            conn.execute("INSERT INTO sessions VALUES (?, 'local', 'cli', NULL, ?, 'ws_orphan_reap', NULL)",
                         (ROOT, ROOT))

    def worker(self, created='subagent', markers=None):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("INSERT OR REPLACE INTO sessions VALUES (?, 'local', ?, ?, ?, NULL, ?)",
                         (CHILD, created, ROOT, CHILD, json.dumps(markers or {})))

    def test_worker_provenance_survives_peer_refresh_but_does_not_make_the_worker_a_target(self):
        for created, markers in [('subagent', {}), (None, {'_delegate_from': ROOT})]:
            with self.subTest(created=created):
                self.worker(created, markers)
                self.assertEqual(session_ownership(self.home, ROOT), 'owned')
                self.assertEqual(session_ownership(self.home, CHILD), 'foreign')

    def test_ambiguous_descendants_and_mixed_edges_fail_closed(self):
        for markers in [{'_delegate_from': CHILD}, {'_reset_from': ROOT}, {'_chat_adopted': True},
                        {'_branched_from': ROOT}]:
            with self.subTest(markers=markers):
                self.worker(markers=markers)
                self.assertEqual(session_ownership(self.home, ROOT), 'foreign')
        self.worker()
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("INSERT INTO sessions VALUES ('another', 'local', 'cli', ?, ?, NULL, NULL)", (ROOT, ROOT))
        self.assertEqual(session_ownership(self.home, ROOT), 'foreign')

    def test_root_and_replacement_rejected_even_when_both_name_themselves(self):
        self.worker('cli')
        for reason in ['compression', 'session_reset']:
            with self.subTest(reason=reason):
                with closing(sqlite3.connect(self.db)) as conn, conn:
                    conn.execute('UPDATE sessions SET end_reason=? WHERE id=?', (reason, ROOT))
                self.assertEqual(session_ownership(self.home, ROOT), 'foreign')
                self.assertEqual(session_ownership(self.home, CHILD), 'foreign')

    def test_delegate_cannot_mask_closed_foreign_or_remapped_owner(self):
        self.worker()
        cases = [('cli', ROOT, 'cli_close', 'closed'), ('cli', ROOT, 'compression', 'foreign'),
                 ('subagent', ROOT, None, 'foreign'), ('telegram', ROOT, None, 'foreign'),
                 ('cli', CHILD, None, 'foreign'), ('cli', None, None, 'foreign')]
        for created, chat, reason, expected in cases:
            with self.subTest(created=created, chat=chat, reason=reason):
                with closing(sqlite3.connect(self.db)) as conn, conn:
                    conn.execute('UPDATE sessions SET created_source=?, chat_id=?, end_reason=? WHERE id=?',
                                 (created, chat, reason, ROOT))
                self.assertEqual(session_ownership(self.home, ROOT), expected)

    def test_malformed_provenance_is_not_a_worker_exception(self):
        self.worker()
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE sessions SET model_config='{' WHERE id=?", (CHILD,))
        self.assertEqual(session_ownership(self.home, ROOT), 'foreign')

    def test_worker_never_exempts_database_sidecars(self):
        self.worker()
        for suffix in ('-wal', '-shm', '-journal'):
            with self.subTest(suffix=suffix):
                sidecar = self.home / ('state.db' + suffix)
                sidecar.symlink_to(self.db)
                self.assertEqual(session_ownership(self.home, ROOT), 'foreign')
                sidecar.unlink()
