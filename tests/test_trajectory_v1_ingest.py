"""Cross-host v1 compatibility through the same SQLite store."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from evolis.core.trajectory.ingest import ingest_host_event
from evolis.core.trajectory.v1_store import SQLiteTrajectoryStore
from evolis.ports.trajectory import EVENT_SCHEMA, RUN_HEADER_SCHEMA, RunHeader


class TrajectoryV1IngestTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = SQLiteTrajectoryStore.for_profile(Path(temp.name))
        sha = 'a' * 40
        self.store.write_header(RunHeader.model_validate({
            'schema': RUN_HEADER_SCHEMA, 'run_id': 'run-1', 'repository': 'owner/repo', 'sha': sha,
            'experiment_vector': {'asset_refs': {}, 'fingerprints': {}, 'runtime': 'hermes',
                                  'tier': 3, 'baseline': {'primary': sha, 'comparison': 'b' * 40}},
            'work_snapshot': {'repositories': {'primary': {'head_sha': sha}}},
        }))

    def ingest(self, runtime, event_type, *, run_id='run-1', context=None):
        return ingest_host_event(self.store, run_id='run-1', host_runtime=context or runtime, event_json=json.dumps({
            'schema': EVENT_SCHEMA, 'run_id': run_id, 'ts': '2026-12-04T05:00:00Z',
            'host_runtime': runtime, 'event_type': event_type,
        }))

    def test_cross_host_query_in_append_order(self):
        observations = [('hermes', 'human_decision'), ('claude_code', 'host_approval_event'),
                        ('pi', 'secret_used'), ('multica:reviewer', 'delivery_lifecycle')]
        events = [self.ingest(runtime, kind) for runtime, kind in observations]
        self.assertEqual(list(self.store.iter_events('run-1')), events)
        self.assertEqual(list(self.store.iter_events('unknown')), [])

    def test_rejects_unattributed_event_without_writing(self):
        with self.assertRaisesRegex(ValueError, 'does not match'):
            self.ingest('hermes', 'human_decision', run_id='other')
        with self.assertRaisesRegex(ValueError, 'does not match'):
            self.ingest('pi', 'human_decision', context='hermes')
        with self.assertRaisesRegex(ValueError, 'Unsupported'):
            self.ingest('multica:', 'human_decision')
        self.assertEqual(list(self.store.iter_events('run-1')), [])
