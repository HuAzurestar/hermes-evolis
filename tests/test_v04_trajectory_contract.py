import json
import unittest
from copy import deepcopy
from datetime import timezone

from pydantic import ValidationError
from ruamel.yaml import YAML

from evolis.ports.trajectory import (
    DATASET_SCHEMA, EVENT_SCHEMA, RUN_HEADER_SCHEMA, FrictionDataset, RunHeader, TrajectoryEvent,
)


ERROR_CLASSES = (
    'network_transient', 'host_approval', 'state_desync', 'idle_spin', 'validation_contract',
    'model_provider', 'timeout', 'permission_policy',
)
DIAGNOSTIC_TYPES = (
    'friction_detected', 'budget_guard_triggered', 'human_wait_span', 'host_approval_event',
    'delivery_lifecycle', 'secret_used', 'human_decision',
)


class TrajectoryContractTests(unittest.TestCase):
    def event(self, **changes):
        return {'schema': EVENT_SCHEMA, 'run_id': 'run-42', 'event_type': 'llm.usage',
                'ts': '2026-04-01T01:00:00+01:00', **changes}

    def validate_event(self, **changes):
        return TrajectoryEvent.model_validate_json(json.dumps(self.event(**changes)))

    def test_event_round_trip_and_null_vs_zero(self):
        event = self.validate_event(turn_id='turn-1', tool_call_id='call-1', host_runtime='hermes',
                                    model_id='model-2', tokens={'input': 0, 'output': 30,
                                    'cache_read': 5, 'cache_write': 2, 'reasoning': 4},
                                    cost={'usd': 0, 'source': 'catalog'}, account_label='local')
        row = json.loads(event.model_dump_json())
        self.assertEqual(row['schema'], EVENT_SCHEMA)
        self.assertEqual(event.ts.tzinfo, timezone.utc)
        self.assertEqual(row['ts'], '2026-04-01T00:00:00Z')
        self.assertIsNone(event.error_class)
        self.assertEqual(row['tokens'], dict(input=0, output=30, cache_read=5,
                                             cache_write=2, reasoning=4))
        self.assertEqual(row['cost'], {'usd': 0, 'source': 'catalog'})
        self.assertEqual(TrajectoryEvent.model_validate_json(event.model_dump_json()), event)
        self.assertIsNone(self.validate_event().cost)
        tokens = self.validate_event(tokens={'input': 0}).tokens
        assert tokens is not None
        self.assertIsNone(tokens.output)

    def test_error_classes_and_independent_diagnostics(self):
        for value in ERROR_CLASSES:
            with self.subTest(error_class=value):
                self.assertEqual(self.validate_event(error_class=value).error_class, value)
        for kind in DIAGNOSTIC_TYPES[1:]:
            with self.subTest(event_type=kind):
                row = self.validate_event(event_type=kind)
                self.assertEqual(row.event_type, kind)
                self.assertIsNone(row.friction_code)
                self.assertIsNone(row.error_class)
        for code in ['F1', 'F2', 'F3', 'F4', 'F5', 'F6', 'F7']:
            with self.subTest(code=code):
                row = self.validate_event(event_type='friction_detected', friction_code=code)
                self.assertEqual(row.friction_code, code)

    def test_invalid_event_values(self):
        for changes in (
            {'schema': 'evolis.trajectory/v1'}, {'run_id': ''}, {'event_type': ''},
            {'ts': '2026-04-01T01:00:00'},
            {'error_class': 'other'}, {'tokens': {'input': True}}, {'tokens': {'output': -1}},
            {'tokens': {'cache_write': '1'}}, {'cost': {'usd': -1, 'source': 'catalog'}},
            {'cost': {'usd': float('inf'), 'source': 'catalog'}}, {'cost': {'usd': 0}},
            {'event_type': 'friction_detected'}, {'event_type': 'friction_detected', 'friction_code': 'F8'},
            {'event_type': 'budget_guard_triggered', 'friction_code': 'F4'}, {'payload': 'excluded'},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                self.validate_event(**changes)

    def header(self):
        return {
            'schema': RUN_HEADER_SCHEMA, 'run_id': 'run-42', 'repository': 'owner/repo',
            'sha': 'a' * 40, 'prompt_fp': 'sha256:prompt-fingerprint',
            'experiment_vector': {
                'asset_refs': {'workflow': 'build@v1'}, 'fingerprints': {'workflow': 'sha256:workflow-fingerprint'},
                'runtime': 'hermes', 'model': 'model-2', 'tier': 3,
                'baseline': {'primary': 'b' * 40, 'support': 'c' * 64},
            },
            'work_snapshot': {'repositories': {'primary': {'head_sha': 'a' * 40, 'dirty': False}}},
        }

    def test_multi_repo_baseline_does_not_select_multiple_active_checkouts(self):
        data = self.header()
        header = RunHeader.model_validate(data)
        header.validate_v04_execution()
        self.assertEqual(header.model_dump(mode='json', exclude_none=True), data)
        repos = data['work_snapshot']['repositories']
        repos['support'] = {'head_sha': 'c' * 64}
        with self.assertRaises(ValueError):
            RunHeader.model_validate(data).validate_v04_execution()
        del repos['primary']
        with self.assertRaises(ValueError):
            RunHeader.model_validate(data).validate_v04_execution()

    def test_header_strict_git_and_tier_validation(self):
        for tier in (True, '1', 1.0, 0, 4):
            data = self.header()
            data['experiment_vector']['tier'] = tier
            with self.subTest(tier=tier), self.assertRaises(ValidationError):
                RunHeader.model_validate(data)
        for commit in ('HEAD', 'a' * 7, 'G' * 40):
            data = self.header()
            data['experiment_vector']['baseline']['primary'] = commit
            with self.subTest(commit=commit), self.assertRaises(ValidationError):
                RunHeader.model_validate(data)


class FrictionDatasetTests(unittest.TestCase):
    def dataset(self):
        return {'schema': DATASET_SCHEMA, 'cases': [{'events': [
            {'event_type': 'friction_detected', 'offset_ms': 120000, 'friction_code': 'F4'},
            {'event_type': 'friction_detected', 'offset_ms': 150000, 'friction_code': 'F7'},
            {'event_type': 'human_decision', 'offset_ms': 180000},
        ]}]}

    def test_yaml_and_all_diagnostic_kinds(self):
        from io import StringIO

        yaml = YAML(typ='safe')
        yaml.allow_duplicate_keys = False
        data = self.dataset()
        data['cases'].extend({'events': [{'event_type': kind, 'offset_ms': 0}]}
                             for kind in DIAGNOSTIC_TYPES[1:])
        stream = StringIO()
        yaml.dump(data, stream)
        validated = FrictionDataset.model_validate(yaml.load(stream.getvalue()))
        result = validated.model_dump(mode='json', exclude_none=True)
        self.assertEqual(result, data)
        self.assertEqual(FrictionDataset.model_validate(result), validated)

    def test_redaction_allowlist_at_every_level(self):
        for field in ('run_id', 'turn_id', 'tool_call_id', 'ts', 'repository', 'sha', 'prompt_fp',
                      'asset_refs', 'model_id', 'account_label', 'grant_id', 'secret', 'notes', 'payload'):
            for level in ('root', 'case', 'event'):
                data = self.dataset()
                case = data['cases'][0]
                target = {'root': data, 'case': case, 'event': case['events'][0]}[level]
                target[field] = 'not-for-export'
                with self.subTest(field=field, level=level), self.assertRaises(ValidationError) as err:
                    FrictionDataset.model_validate(data)
                self.assertNotIn('not-for-export', str(err.exception))

    def test_strict_diagnostics_and_offsets(self):
        data = self.dataset()
        first = data['cases'][0]['events'][0]
        for replacement in (
            {'event_type': 'raw.provider.call'}, {'event_type': 'secret_used'}, {'friction_code': 'long hang'},
            {'friction_code': None}, {'error_class': 'free text'}, {'offset_ms': True}, {'offset_ms': -1},
            {'offset_ms': 200000}, {'duration_ms': '12'},
        ):
            invalid = deepcopy(data)
            invalid['cases'][0]['events'][0] = {**first, **replacement}
            with self.subTest(replacement=replacement), self.assertRaises(ValidationError):
                FrictionDataset.model_validate(invalid)
