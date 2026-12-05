import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from ruamel.yaml import YAML

from evolis.core.trajectory.friction_export import build_friction_dataset, export_friction_yaml
from evolis.core.trajectory.v1_store import SQLiteTrajectoryStore
from evolis.ports.trajectory import (
    DATASET_SCHEMA,
    EVENT_SCHEMA,
    RUN_HEADER_SCHEMA,
    FrictionDataset,
    RunHeader,
    TrajectoryEvent,
)
from evolis.storage.blobs import BlobStore
from evolis.surfaces.cli.cli import main


def _header(run_id):
    sha = 'f' * 40
    return RunHeader.model_validate({
        'schema': RUN_HEADER_SCHEMA, 'run_id': run_id, 'repository': 'private/repo', 'sha': sha,
        'prompt_fp': 'private-prompt',
        'experiment_vector': {
            'asset_refs': {'workflow': 'private-workflow'}, 'fingerprints': {'workflow': 'private-fingerprint'},
            'runtime': 'private-runtime', 'model': 'private-model', 'tier': 1, 'baseline': {'primary': sha},
        },
        'work_snapshot': {'repositories': {'primary': {'head_sha': sha, 'branch': 'private-branch'}}},
    })


def _event(run_id, kind, ts='2026-11-28T01:00:00Z', **fields):
    return TrajectoryEvent.model_validate_json(json.dumps({
        'schema': EVENT_SCHEMA, 'run_id': run_id, 'event_type': kind, 'ts': ts,
        'turn_id': 'private-turn', 'tool_call_id': 'private-call', 'host_runtime': 'private-runtime',
        'model_id': 'private-model', 'account_label': 'private-account', 'tokens': {'input': 42},
        'cost': {'usd': 1.5, 'source': 'private-source'}, **fields,
    }))


def _load(text):
    yaml = YAML(typ='safe')
    yaml.allow_duplicate_keys = False
    return FrictionDataset.model_validate(yaml.load(text)).model_dump(mode='json', exclude_none=True)


class FrictionExportTests(unittest.TestCase):
    def setUp(self):
        profile = TemporaryDirectory()
        self.addCleanup(profile.cleanup)
        self.root = Path(profile.name)
        self.store = SQLiteTrajectoryStore.for_profile(self.root)

    def invoke(self):
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(['trajectory', 'export-friction', '--profile-root', str(self.root)])
        return code, stdout.getvalue(), stderr.getvalue()

    def test_yaml_explicit_fields_and_deterministic_relative_order(self):
        a, b, c = 'private-run-a', 'private-run-b', 'private-run-c'
        for run in (b, c, a):
            self.store.write_header(_header(run), requirement_snapshot=b'private-requirement-snapshot')
        append = self.store.append_event
        append(_event(a, 'friction_detected', '2026-11-28T01:00:01.9999Z', friction_code='F7', error_class='timeout'),
               payload=b'private-payload')
        append(_event(a, 'private-ordinary-kind', '2026-11-27T00:00:00Z'))
        append(_event(a, 'human_wait_span', duration_ms=0))
        append(_event(a, 'budget_guard_triggered', '2026-11-28T02:00:00+01:00'))
        append(_event(a, 'human_decision', '2026-11-28T01:00:00.0009Z'))
        append(_event(a, 'host_approval_event', '2026-11-28T01:00:01.5Z', error_class='host_approval'))
        append(_event(b, 'secret_used', '2026-11-28T00:00:00Z'))
        append(_event(b, 'delivery_lifecycle', '2026-11-28T00:00:02Z'))
        append(_event(c, 'ordinary.no_diagnostics'))

        with patch.object(BlobStore, 'get', side_effect=AssertionError('export must not open blobs')):
            text = export_friction_yaml(self.store)
            self.assertEqual(text, export_friction_yaml(self.store))
            self.assertEqual(self.invoke(), (0, text, ''))
        self.assertNotIn('private-', text)
        self.assertNotIn('2026-', text)
        self.assertNotIn('f' * 40, text)
        self.assertEqual(_load(text), {'schema': DATASET_SCHEMA, 'cases': [
            {'events': [
                {'event_type': 'human_wait_span', 'offset_ms': 0, 'duration_ms': 0},
                {'event_type': 'budget_guard_triggered', 'offset_ms': 0},
                {'event_type': 'human_decision', 'offset_ms': 0},
                {'event_type': 'host_approval_event', 'offset_ms': 1500, 'error_class': 'host_approval'},
                {'event_type': 'friction_detected', 'offset_ms': 1999, 'error_class': 'timeout', 'friction_code': 'F7'},
            ]},
            {'events': [
                {'event_type': 'secret_used', 'offset_ms': 0},
                {'event_type': 'delivery_lifecycle', 'offset_ms': 2000},
            ]},
        ]})

    def test_empty_profile_yields_valid_empty_dataset(self):
        code, output, error = self.invoke()
        self.assertEqual((code, error), (0, ''))
        self.assertEqual(_load(output), {'schema': DATASET_SCHEMA, 'cases': []})
        self.assertEqual(build_friction_dataset(self.store).cases, [])

    def test_cli_fails_without_echoing_record_errors_or_writing_partial_yaml(self):
        self.store.write_header(_header('private-run'))
        self.store.append_event(_event('private-run', 'secret_used'))
        original = SQLiteTrajectoryStore.iter_events

        def fail_after_first(store, run_id):
            yield from original(store, run_id)
            raise ValueError('private-record-error')

        with patch.object(SQLiteTrajectoryStore, 'iter_events', fail_after_first):
            code, output, error = self.invoke()
        self.assertEqual((code, output), (1, ''))
        self.assertIn('invalid or unreadable records', error)
        self.assertNotIn('private-', error)
