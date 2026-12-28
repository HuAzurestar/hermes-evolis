"""Offline Dashboard v1 wire and generated artifact checks."""

import json
from pathlib import Path
import re
from typing import get_args
import unittest

from pydantic import TypeAdapter, ValidationError

from evolis.contracts.dashboard import (
    ApprovalAnswer, HealthInsights, InputAnswer, InputQuestion, InteractionAnswer, ProfileName,
    QueuedDelegation, RestartRequest, RunDetail, SystemPanel, TrajectoryEvent,
    openapi_document, openapi_json,
)
from evolis.ports.trajectory import ErrorClass, FrictionCode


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
            self.assertTrue(path == '/api/v1/profiles' or path.startswith('/api/v1/profiles/{profile}/'))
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
                    self.assertIn(key, {'answerInteraction', 'restartDaemon', 'requestRunWake', 'retryRunReady',
                                        'cancelRun', 'recoverRunInteraction', 'checkUpdates', 'recordFeedback',
                                        'applyAssetUpgrade', 'editProject', 'projectResources', 'editTrainGraph',
                                        'editTrainDag', 'previewTrainAssembly', 'controlTrainFleet', 'editTrainDraft',
                                        'setTrainPause', 'ejectTrainRun', 'setTrainConfig', 'prepareTrainPack',
                                        'dispatchTrainPack', 'releaseTrainDispatch', 'reconcileTrainRollback',
                                        'saveWorkflowConfiguration', 'saveIntegrationConfiguration',
                                        'installUpdate', 'pauseRun', 'resumeRun', 'testMulticaConnection',
                                        'discoverMulticaWorkspaces', 'discoverMulticaAgents',
                                        'inspectHostApprovals', 'respondHostApproval'})
                    self.assertEqual(operation['security'], [{'DashboardCsrf': []}])
                    self.assertIn('409', operation['responses'])
                if key == 'restartDaemon':
                    self.assertTrue(operation['requestBody']['required'])
                    self.assertIn('202', operation['responses'])
                    self.assertNotIn('200', operation['responses'])
                    self.assertIn('Forbidden in preview mode', operation['description'])
                if key == 'getRun':
                    revision = next(p for p in operation['parameters'] if p['name'] == 'revision')
                    self.assertEqual((revision['in'], revision['required']), ('query', False))
                    self.assertEqual(revision['schema'], {'type': 'integer', 'minimum': 0})
                if key == 'subscribeInvalidations':
                    stream = operation['responses']['200']['content']['text/event-stream']
                    self.assertEqual(stream['x-event-data-schema'], {'$ref': '#/components/schemas/Invalidation'})
        self.assertEqual(operations, {
            'listProfiles', 'listRuns', 'getRun', 'getTrajectoryTree', 'listTrajectoryEvents', 'getInsights',
            'listGatewayOperations', 'getGatewayOperation',
            'getRunTask', 'getEvidencePreview', 'answerInteraction', 'getSystem', 'restartDaemon', 'getReleaseNotice', 'getRunActions',
            'subscribeInvalidations', 'requestRunWake', 'retryRunReady', 'cancelRun', 'recoverRunInteraction',
            'inspectHostApprovals', 'respondHostApproval',
            'listProjects', 'getUpdates', 'checkUpdates', 'getIntegrations', 'listAssets', 'getAssetDefinition',
            'recordFeedback', 'getFeedbackHistory', 'getBenchmark', 'previewAssetUpgrade', 'applyAssetUpgrade',
            'getProjectEditor', 'editProject', 'projectResources',
            'getTrainDag', 'getTrainAssembly', 'getTrainAssemblyTail', 'getTrainSelection', 'getTrainOperation', 'editTrainDag', 'previewTrainAssembly',
            'getTrainCatalog', 'pickTrainSources', 'editTrainDraft',
            'getTrainOverview', 'getTrainFleet', 'controlTrainFleet', 'getTrainSources',
            'getTrainGraph', 'getTrainQueue', 'getTrainPlan', 'getTrainConfig',
            'editTrainGraph', 'setTrainPause', 'ejectTrainRun', 'setTrainConfig', 'prepareTrainPack', 'dispatchTrainPack',
            'releaseTrainDispatch', 'reconcileTrainRollback', 'installUpdate', 'pauseRun', 'resumeRun',
            'getWorkflowConfiguration', 'saveWorkflowConfiguration',
            'getIntegrationConfiguration', 'saveIntegrationConfiguration',
            'getRunSummary', 'getRunMilestones', 'getRunBlobPreview', 'openRunBlob', 'getExtensions',
            'getIntegrationProviders', 'testMulticaConnection', 'discoverMulticaWorkspaces', 'discoverMulticaAgents',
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
                        dict(approval, expected_revision='7'), dict(approval, expected_revision=True),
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
        self.assertEqual(TrajectoryEvent.model_validate_json(json.dumps(event)).kind, 'future_kind')
        for invalid in (dict(event, payload={'content': 'not projected'}),
                        dict(event, occurred_at='2026-01-01T00:00:00'),
                        dict(event, occurred_at=1767225600)):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                TrajectoryEvent.model_validate_json(json.dumps(invalid))
        with self.assertRaises(ValidationError) as error:
            InputQuestion.model_validate(dict(question='Continue?', kind='text_input', choices=[],
                                              required='not-for-display', allow_other=False))
        self.assertNotIn('not-for-display', str(error.exception))
        self.assertNotIn('session_key', RunDetail.model_fields)

    def test_run_activity_and_queued_delegation(self):
        base = dict(run_id='a' * 32, workflow_id='development', revision=7, state='Q',
                    control_state='active', current_task='review', created_at=None, updated_at=None,
                    task_states={'review': 'Q'}, pending_interaction=None, queued_delegation=None,
                    wait_cause=None)
        issue_url = 'https://multica.example/team/issues/POLA-188'
        queued = dict(target='reviewer', issue_url=issue_url, wait_duration_ms=12000, retry_count=1)
        for activity, cause in (('awaiting_human', 'host_approval_timeout'), ('stalled', 'ci_not_triggered')):
            detail = RunDetail.model_validate(dict(base, activity=activity, wait_cause=cause,
                                                   queued_delegation=queued))
            self.assertEqual(detail.model_dump()['queued_delegation'], queued)
            self.assertEqual(detail.activity, activity)
        ended = dict(base, control_state='session_ended', activity='pending_wake')
        self.assertEqual(RunDetail.model_validate(ended).activity, 'pending_wake')
        with self.assertRaises(ValidationError):
            RunDetail.model_validate(dict(ended, activity='active'))
        with self.assertRaises(ValidationError):
            RunDetail.model_validate(dict(base, activity='active', state='R', queued_delegation=queued))
        for url in ('javascript:alert(1)', 'https://user:password@multica.example/team/issues/POLA-188',
                    issue_url + '?token=hidden', issue_url + '#fragment'):
            with self.subTest(url=url), self.assertRaises(ValidationError):
                QueuedDelegation.model_validate(dict(queued, issue_url=url))

    def test_insights_breakdowns_and_exact_revision_refs(self):
        metrics = dict(runs_observed=0, completion_rate=None, friction_free_first_pass_rate=None,
                       friction_density=None, waste_rate=None, silent_false_run_count=0)
        ref = {'run_id': 'a' * 32, 'revision': 7}
        hotspots = [dict(repository='sample/repo', workflow='development', task='review',
                         subtype='state_desync', count=1, drilldown=[ref])]
        insights = dict(metrics,
                        breakdowns=[dict(dimension=d, key='sample', metrics=metrics)
                                    for d in ('workflow', 'model', 'agent_runtime')],
                        error_classes=[dict(error_class=c, count=1) for c in get_args(ErrorClass)],
                        friction_codes=[dict(friction_code=c, count=1) for c in get_args(FrictionCode)],
                        hotspots=hotspots)
        self.assertIsNone(HealthInsights.model_validate(insights).completion_rate)
        self.assertEqual(HealthInsights.model_validate(dict(insights, completion_rate=0)).completion_rate, 0)
        self.assertEqual(HealthInsights.model_validate(insights).hotspots[0].drilldown[0].model_dump(), ref)
        for invalid in (dict(waste_rate=100), dict(friction_density=float('inf')),
                        dict(completion_rate=float('nan')), dict(runs_observed=0.0),
                        dict(error_classes=[dict(error_class='F7', count=1)]),
                        dict(friction_codes=[dict(friction_code='F8', count=1)]),
                        dict(hotspots=[dict(hotspots[0], drilldown=[{'run_id': ref['run_id']}])])):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                HealthInsights.model_validate(dict(insights, **invalid))

    def test_system_status_and_restart_allowlists(self):
        daemon = {'state': 'running', 'version': '0.4.0'}
        system = dict(profile='operator', version='0.4.0', access_mode='local_operator', health='degraded',
                      daemon=daemon,
                      subprocesses=[{'component': 'adapter', 'state': 'failed', 'version': None}],
                      ports=[{'component': 'dashboard', 'port': 8000}],
                      config_errors=[{'component': 'daemon', 'code': 'invalid_config'}], restart_required=True,
                      hook_events_buffered=0)
        self.assertTrue(SystemPanel.model_validate(system).restart_required)
        for invalid in (dict(restart_required=1), dict(ports=[{'component': 'dashboard', 'port': 65536}]),
                        dict(daemon=dict(daemon, socket_path='/local/sample'))):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                SystemPanel.model_validate(dict(system, **invalid))
        self.assertEqual(RestartRequest.model_validate({'component': 'daemon'}).component, 'daemon')
        for invalid in ({'component': 'adapter'}, {'component': 'daemon', 'argv': ['restart']}):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                RestartRequest.model_validate(invalid)


if __name__ == '__main__':
    unittest.main()
