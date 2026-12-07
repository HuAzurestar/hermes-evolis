import subprocess
import unittest
from unittest.mock import Mock, patch

from evolis import builtin_pipeline as pipeline, github_delivery as gh, landing, task_tools
from evolis.workspace import WorkspaceError


HEAD = 'a' * 40
KEY = 'ready:' + HEAD
FACTS = {'head_sha': HEAD, 'pr_number': 9}
SCOPE = {'candidate': FACTS, 'node': 'PR_fixture'}


class ReadyRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.pr = {'node_id': 'PR_fixture', 'draft': True}
        self.reserve = Mock()
        self.checkpoint = Mock(side_effect=[41, 42, 43])
        self.read = Mock(side_effect=lambda: self.pr.copy())
        self.allowed = Mock(return_value=True)

    def run_ready(self):
        with patch.object(landing.time, 'sleep'):
            landing.retry_ready('.', self.pr, facts=FACTS, read_open=self.read, authorize=self.reserve,
                                allowed=self.allowed, checkpoint=self.checkpoint, prior=[])

    def test_lost_response_reads_ready_without_retrying_or_moving_checkpoint(self):
        def lost(*_):
            self.pr['draft'] = False
            raise gh.TransientNetworkError('response lost')

        with patch.object(gh, '_ready_for_review', side_effect=lost) as write:
            self.run_ready()
        self.assertEqual(self.reserve.call_args.kwargs['ready_after'], 41)
        self.checkpoint.assert_called_once()
        write.assert_called_once()

    def test_acknowledged_write_with_failed_readback_is_not_retryable(self):
        def accepted(*_):
            self.read.side_effect = gh.TransientNetworkError('readback timeout')

        with (patch.object(gh, '_ready_for_review', side_effect=accepted) as write,
              self.assertRaisesRegex(landing.ReadyRetryBlocked, 'verify the exact Ready PR') as caught):
            self.run_ready()
        write.assert_called_once()
        self.reserve.assert_called_once()
        self.assertEqual(task_tools._failure_kind(caught.exception), 'ready_retry_blocked')

    def test_ambiguous_ready_cannot_retry_a_different_node(self):
        def lost(*_):
            self.pr.update(node_id='different', draft=False)
            raise gh.TransientNetworkError('timeout')

        with (patch.object(gh, '_ready_for_review', side_effect=lost) as write,
              self.assertRaisesRegex(WorkspaceError, 'PR node')):
            self.run_ready()
        write.assert_called_once()
        self.reserve.assert_called_once()

    def test_drift_and_auth_expiry_after_failure_prevent_second_write(self):
        for drift in (False, True):
            with self.subTest(drift=drift):
                self.setUp()

                def failed(*_):
                    if drift:
                        self.read.side_effect = WorkspaceError('exact head drifted')
                    else:
                        self.allowed.return_value = False
                    raise gh.TransientNetworkError('temporary EOF')

                with (patch.object(gh, '_ready_for_review', side_effect=failed) as write,
                      self.assertRaisesRegex(WorkspaceError, 'head drifted|authorization changed')):
                    self.run_ready()
                write.assert_called_once()
                self.reserve.assert_called_once()

    def test_three_attempts_then_operator_wait_and_no_retry_of_permission_denied(self):
        for error, expected in ((gh.TransientNetworkError('EOF'), 3), (gh.ReadyTransitionError('denied'), 1)):
            with self.subTest(expected=expected):
                self.setUp()
                with (patch.object(gh, '_ready_for_review', side_effect=error) as write,
                      self.assertRaises(landing.ReadyRetryBlocked) as raised):
                    self.run_ready()
                self.assertEqual(write.call_count, expected)
                self.assertEqual([x.kwargs['ready_attempt'] for x in self.reserve.call_args_list],
                                 list(range(1, expected + 1)))
                self.assertEqual(task_tools._failure_kind(raised.exception), 'ready_retry_blocked')

    def test_persisted_intent_only_retries_exact_scope_and_eligible_outcomes(self):
        prior = dict(kind='delivery_write_intent', tool_name=pipeline.LAND, write_key=KEY,
                     call_id='old', turn_id='old-turn', claim_id='claim', binding_id='binding',
                     ready_scope=SCOPE, stop_revision=3)
        current = dict(call_id='new', turn_id='new-turn', claim_id='claim', binding_id='binding')
        snapshot = {'decisions': [prior], 'control': {'stop_revision': 3}}

        def plan(scope=SCOPE, call=current):
            return landing.ready_retry_of(snapshot, pipeline.LAND, KEY, scope, call)

        self.assertEqual(plan(), 'old')
        self.assertIsNone(plan(call=dict(current, turn_id='old-turn')))
        self.assertIsNone(plan(call=dict(current, turn_id='unknown')))
        self.assertIsNone(plan(scope=dict(SCOPE, node='changed')))
        self.assertIsNone(plan(call=dict(current, binding_id='changed')))
        self.assertIsNone(plan(call=dict(current, task_name='foreign')))
        del prior['ready_scope']
        self.assertIsNone(plan())
        prior['ready_scope'] = SCOPE
        outcome = dict(kind='task_tool_finished', call_id='old', status='error', error_kind='transient_network_error')
        snapshot['decisions'].append(outcome)
        self.assertEqual(plan(), 'old')
        prior['ready_operator_request'] = 'operator-retry'
        self.assertIsNone(plan())
        del prior['ready_operator_request']
        outcome['error_kind'] = 'ready_retry_blocked'
        self.assertIsNone(plan())
        outcome['error_kind'] = 'transient_network_error'
        snapshot['control']['stop_revision'] = 4
        self.assertIsNone(plan())
        snapshot['control']['stop_revision'] = 3
        snapshot['decisions'].extend([prior, prior])
        self.assertIsNone(plan())


    def test_blocker_ignores_late_or_wrong_scope_progress(self):
        scope = dict(task_name='landing', tool_name=pipeline.LAND, stop_revision=5,
                     binding_id='binding', claim_id='claim')
        facts = dict(FACTS, base_sha='b' * 40)
        start = dict(scope, kind='delivery_write_intent', write_key=KEY,
                     ready_scope=dict(SCOPE, candidate=facts))
        blocker = dict(scope, kind='task_tool_finished', status='error', ready_blocker='stopped')
        progress = dict(scope, kind='task_tool_finished', status='ok', result=dict(facts, draft=False))
        control = {'binding': {'binding_id': 'binding'}, 'claims': {'landing': {'claim_id': 'claim'}},
                   'stop_revision': 5, 'execution_allowed': True}
        rows = [start, blocker, dict(progress, late_after_stop=True), dict(progress, late_after_takeover=True),
                dict(progress, binding_id='foreign')]
        snapshot = {'control': control, 'task_states': {'landing': 'R'}, 'decisions': rows}
        self.assertEqual(landing.ready_blocker(snapshot), blocker)
        control['claims']['landing']['claim_id'] = 'revised'
        self.assertIsNone(landing.ready_blocker(snapshot))
        control['claims']['landing']['claim_id'] = 'claim'
        control['stop_revision'] = 6
        self.assertIsNone(landing.ready_blocker(snapshot))
        control['stop_revision'] = 5
        rows.append(dict(progress, result=dict(facts, draft=False, pr_number=99)))
        self.assertEqual(landing.ready_blocker(snapshot), blocker)
        rows.append(progress)
        self.assertIsNone(landing.ready_blocker(snapshot))


class RemoteReadRetryTests(unittest.TestCase):
    def test_get_retries_redacted_transport_failure_but_posts_do_not_retry(self):
        failure = subprocess.CalledProcessError(1, ['gh', 'api'], stderr=b'HTTP 503; confidential')
        response = subprocess.CompletedProcess([], 0, stdout=b'{"ready":true}')
        with (patch.object(gh.subprocess, 'run', side_effect=[failure, response]) as run,
              patch.object(gh.time, 'sleep')):
            self.assertEqual(gh._gh('.', 'user'), {'ready': True})
            self.assertEqual(run.call_count, 2)
        with (patch.object(gh.subprocess, 'run', side_effect=failure) as run,
              self.assertRaises(gh.TransientNetworkError) as raised):
            gh._gh('.', 'fixture', body={'some': 'write'})
        self.assertIsNone(raised.exception.__context__)
        self.assertNotIn('confidential', str(raised.exception))
        run.assert_called_once()

    def test_graphql_failure_classification_is_closed_for_auth_errors(self):
        for kind, error in (('INTERNAL', gh.TransientNetworkError), ('FORBIDDEN', gh.ReadyTransitionError)):
            with (self.subTest(kind=kind), patch.object(gh, '_cli', return_value={'errors': [{'type': kind}]}),
                  self.assertRaises(error)):
                gh._ready_for_review('.', 'fixture')
