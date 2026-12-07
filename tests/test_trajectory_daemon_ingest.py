"""Daemon ingestion exercises the v1 database alongside a real legacy Run."""

import tempfile
import unittest
from pathlib import Path

from evolis.core.run_store import RunStore
from evolis.core.trajectory.daemon_ingest import ingest_daemon_event
from evolis.core.trajectory.trajectory import TrajectoryStore
from evolis.core.trajectory.v1_store import SQLiteTrajectoryStore
from evolis.core.workflow import CapabilityRegistry
from evolis.ports.trajectory import EVENT_SCHEMA, RUN_HEADER_SCHEMA, RunHeader


class DaemonTrajectoryIngestTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = SQLiteTrajectoryStore.for_profile(self.root)

    def register(self, run_id):
        sha = 'a' * 40
        self.store.write_header(RunHeader.model_validate({
            'schema': RUN_HEADER_SCHEMA, 'run_id': run_id, 'repository': 'owner/repo', 'sha': sha,
            'experiment_vector': {'asset_refs': {}, 'fingerprints': {}, 'runtime': 'hermes',
                                  'tier': 3, 'baseline': {'primary': sha}},
            'work_snapshot': {'repositories': {'primary': {'head_sha': sha}}},
        }))

    def payload(self, run_id, **fields):
        return {'schema': EVENT_SCHEMA, 'run_id': run_id, 'event_type': 'host_approval_event',
                'ts': '2026-12-04T06:00:00+01:00', 'host_runtime': 'hermes', **fields}

    def test_existing_event_shapes_append_in_order_without_blobs(self):
        run_id = 'a' * 32
        self.register(run_id)
        payloads = [self.payload(run_id), self.payload(run_id, event_type='delivery_lifecycle'),
                    self.payload(run_id, event_type='tool.finished', ts='2026-12-04T01:00:00Z',
                                 host_runtime='claude_code', tool_call_id='original-call')]
        for payload in payloads:
            self.assertEqual(ingest_daemon_event(self.root, payload), {'recorded': True})
        reopened = SQLiteTrajectoryStore.for_profile(self.root)
        rows = list(reopened.iter_events_with_payloads(run_id))
        self.assertEqual([e.event_type for e, _ in rows], [p['event_type'] for p in payloads])
        self.assertEqual([blob for _, blob in rows], [None, None, None])
        self.assertEqual(rows[0][0].model_dump(mode='json')['ts'], '2026-12-04T05:00:00Z')
        self.assertEqual(rows[-1][0].tool_call_id, 'original-call')
        self.assertIsNone(rows[-1][0].turn_id)
        self.assertFalse((self.root / 'evolis' / 'blobs').exists())

    def test_rejects_noncontract_data_before_connecting_without_echoing_input(self):
        invalid_fields = [
            {'raw_secret_sentinel': 'raw_secret_sentinel'},
            {'tokens': {'raw_secret_sentinel': 'raw_secret_sentinel'}},
            {'tokens': {'input': True}},
            {'cost': {'usd': float('nan'), 'source': 'catalog'}},
            {'friction_code': 'F1'},
            {'schema': 'evolis.trajectory/v1'},
        ]
        for fields in invalid_fields:
            with (
                self.subTest(fields=fields),
                self.assertRaisesRegex(ValueError, r'^Invalid v1 trajectory observation\.$'),
            ):
                ingest_daemon_event(self.root, self.payload('a' * 32, **fields))
        self.assertFalse((self.root / 'evolis').exists())

    def test_legacy_run_is_unchanged_with_or_without_v1_header(self):
        workflow = self.root / 'workflow' / 'example.yaml'
        card = self.root / 'task' / 'check.yaml'
        workflow.parent.mkdir()
        card.parent.mkdir()
        workflow.write_text('schema: evolis.workflow/v1\nid: example\ntasks: [{id: A, uses: check, rely: []}]\n',
                            encoding='utf-8')
        card.write_text('title: Check\nguide: Check the fixture.\ntools: []\nacceptance: [{method: example.accept}]\n',
                        encoding='utf-8')
        legacy = RunStore(self.root)
        snapshot = legacy.create('example', CapabilityRegistry({}, {'example.accept': lambda: None}))
        run_id = snapshot['run_id']
        log = TrajectoryStore(self.root).log
        before = log.read_bytes()
        self.assertEqual(ingest_daemon_event(self.root, self.payload(run_id)),
                         {'recorded': False, 'reason': 'missing_run_header'})
        self.assertIsNone(self.store.read_header(run_id))
        self.assertEqual(list(self.store.iter_events(run_id)), [])
        self.register(run_id)
        self.assertEqual(ingest_daemon_event(self.root, self.payload(run_id)), {'recorded': True})
        self.assertEqual(legacy.read(run_id), snapshot)
        self.assertEqual(log.read_bytes(), before)
