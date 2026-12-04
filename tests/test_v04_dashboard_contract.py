"""Offline Dashboard v1 wire and generated artifact checks."""

import json
from pathlib import Path
import re
import unittest

from pydantic import TypeAdapter, ValidationError

from evolis.contracts.dashboard import (
    ApprovalAnswer, HealthInsights, InputAnswer, InteractionAnswer, ProfileName,
    RunDetail, TrajectoryEvent, openapi_document, openapi_json,
)


class DashboardContractTests(unittest.TestCase):
    def test_snapshot_matches_generator(self):
        artifact = Path(__file__).resolve().parents[1] / 'docs/contracts/dashboard-openapi.v1.json'
        self.assertEqual(artifact.read_bytes(), openapi_json().encode('utf-8'))

    def test_operation_ids_scope_and_relative_refs(self):
        document = openapi_document()
        schema_names = set(document['components']['schemas'])
        self.assertEqual(document['openapi'], '3.1.0')
        operations = set()
        for path, methods in document['paths'].items():
            self.assertTrue(path.startswith('/api/v1/profiles/{profile}/'))
            for method, operation in methods.items():
                key = operation['operationId']
                self.assertNotIn(key, operations)
                operations.add(key)
                self.assertEqual(set(re.findall(r'\{([^}]+)\}', path)), {
                    parameter['name'] for parameter in operation['parameters']
                    if parameter['in'] == 'path' and parameter['required']
                })
                if method == 'get':
                    self.assertNotIn('requestBody', operation)
                else:
                    self.assertEqual(method, 'post')
                    self.assertEqual(key, 'answerInteraction')
                    self.assertEqual(operation['security'], [{'DashboardCsrf': []}])
                    self.assertIn('409', operation['responses'])
                if key == 'subscribeInvalidations':
                    stream = operation['responses']['200']['content']['text/event-stream']
                    self.assertEqual(stream['x-event-data-schema'], {'$ref': '#/components/schemas/Invalidation'})
        self.assertEqual(operations, {
            'listRuns', 'getRun', 'getTrajectoryTree', 'listTrajectoryEvents', 'getInsights',
            'answerInteraction', 'getSystem', 'subscribeInvalidations',
        })
        for ref in re.findall(r'"\$ref": "([^"]+)"', json.dumps(document)):
            prefix = '#/components/schemas/'
            self.assertTrue(ref.startswith(prefix), ref)
            self.assertIn(ref.removeprefix(prefix), schema_names)

    def test_typed_answers_reject_cross_kind_and_unexpected_fields(self):
        adapter = TypeAdapter(InteractionAnswer)
        base = {'expected_revision': 7, 'claim_id': 'claim-1'}
        approval = dict(base, kind='approval', decision='decline')
        answer = dict(base, kind='input', answers={'0': ['yes']})
        self.assertIsInstance(adapter.validate_python(approval), ApprovalAnswer)
        self.assertIsInstance(adapter.validate_python(answer), InputAnswer)
        for invalid in (dict(approval, answers={}), dict(approval, expected_revision=-1),
                        dict(approval, decision='accept'), dict(answer, answers={'01': ['yes']}),
                        dict(answer, kind='secret'), dict(answer, env_vars={'X': 'y'})):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                adapter.validate_python(invalid)

    def test_safe_views_and_nullable_metrics(self):
        profile = TypeAdapter(ProfileName)
        self.assertEqual(profile.validate_python('preview-1'), 'preview-1')
        with self.assertRaises(ValidationError):
            profile.validate_python('../default')
        event = dict(event_id='event-1', node_id=None, task_name=None, occurred_at='2026-01-01T00:00:00Z',
                     track='evolis', kind='future_kind', outcome=None, summary=None)
        self.assertEqual(TrajectoryEvent.model_validate(event).kind, 'future_kind')
        with self.assertRaises(ValidationError):
            TrajectoryEvent.model_validate(dict(event, payload={'content': 'not projected'}))
        with self.assertRaises(ValidationError):
            TrajectoryEvent.model_validate(dict(event, occurred_at='2026-01-01T00:00:00'))
        self.assertNotIn('session_key', RunDetail.model_fields)
        metrics = dict(runs_observed=0, completion_rate=None, friction_free_first_pass_rate=None,
                       friction_density=None, waste_rate=None, silent_false_run_count=0)
        self.assertIsNone(HealthInsights.model_validate(metrics).completion_rate)
        self.assertEqual(HealthInsights.model_validate(dict(metrics, completion_rate=0)).completion_rate, 0)
        with self.assertRaises(ValidationError):
            HealthInsights.model_validate(dict(metrics, waste_rate=100))


if __name__ == '__main__':
    unittest.main()
