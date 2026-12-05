"""Checks that train gates and state cannot be replayed or silently substituted."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from evolis.ports import NodeResult
from evolis.storage.database import Database
from evolis.storage.state import load_run
from evolis.workflows.merge_train.gates import Candidate, GateUnavailable, verify
from evolis.workflows.merge_train.journal import TrainJournal

__all__: list[str] = []


class TrainControlTest(unittest.TestCase):
    def test_journal_rejects_stale_writes_without_extra_audit(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / 'storage.sqlite3')
            journal = TrainJournal(db, 'example')
            journal.begin({'target': 'develop'})
            journal.record('merge_intent', {'head': 'a' * 40}, previous=0)
            self.assertRaisesRegex(RuntimeError, 'reconcile', journal.begin, {'target': 'main'})
            with db.connect() as conn:
                snapshot = load_run(conn, journal.run_id)
                assert snapshot is not None and snapshot['phase'] == 'merge_intent'
                assert conn.execute('SELECT count(*) FROM audit_events').fetchone()[0] == 2

    def test_gate_distinguishes_failure_pending_and_mismatched_evidence(self):
        candidate = Candidate('develop', 'a' * 40, 'b' * 40)
        gate = Mock(kind='gate')
        exact = {'repo_key': 'primary', 'target': candidate.target, 'base_sha': candidate.base,
                 'head_sha': candidate.head}
        gate.execute.return_value = NodeResult('succeeded', exact)
        assert verify(gate, 'train', 'pre_merge', candidate)
        gate.execute.return_value = NodeResult('failed', exact)
        assert not verify(gate, 'train', 'post_merge', candidate)
        gate.execute.return_value = NodeResult('pending', exact)
        self.assertRaises(GateUnavailable, verify, gate, 'train', 'post_merge', candidate)
        gate.execute.return_value = NodeResult('failed', dict(exact, head_sha='c' * 40))
        self.assertRaises(GateUnavailable, verify, gate, 'train', 'post_merge', candidate)
