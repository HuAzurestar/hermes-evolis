"""Offline acceptance: real Evolis checkout, with replayed Hermes observations."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from evolis.checkout import Checkout
from evolis.session_binding import Caller, SessionBinding
from evolis.trajectory import TrajectoryStore
from evolis.trajectory_business import claim_tags, record_revision
from evolis.trajectory_hermes import HermesTrajectory
from evolis.trajectory_stats import summarize
from evolis.workflow import CapabilityRegistry


class TrajectoryRunSmoke(unittest.TestCase):
    def test_business_projection_preserves_known_turns_and_distinguishes_failures(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            snapshot = {'run_id': 'r1', 'revision': 1, 'task_states': {'capture': 'R'},
                        'definition': {'id': 'smoke', 'tasks': [
                            {'id': 'capture', 'task': {'title': 'Capture', 'guide': 'Capture it', 'tools': []}}]},
                        'control': {'binding': {'binding_id': 'b', 'session_id': 's'}}}
            records = [
                {'kind': 'await_operation', 'origin_turn_id': 'await-turn'},
                {'kind': 'external_operation_started', 'turn_id': 'direct-turn', 'origin_turn_id': 'origin'},
                {'kind': 'external_operation_finished', 'origin_turn_id': 'origin'},
                {'kind': 'external_operation_started', 'origin_turn_id': 'external-turn'},
                {'kind': 'await_operation'},
                {'kind': 'checkout', 'action': 'blocked', 'from': 'R', 'to': 'B',
                 'metadata': {'reason': 'Operation timed out'}},
                {'kind': 'checkout', 'action': 'success', 'from': 'R', 'to': 'E', 'error_kind': 'env_or_network'},
                {'kind': 'checkout', 'action': 'success', 'from': 'R', 'to': 'R', 'missing': ['evidence']},
                {'kind': 'task_tool_finished', 'status': 'error', 'error_kind': 'control_denied'},
                {'kind': 'task_tool_finished', 'status': 'error', 'git_failure': {'kind': 'timeout'}},
                {'kind': 'task_tool_finished', 'status': 'error', 'multica_failure': {'kind': 'spawn_error'}},
                {'kind': 'task_tool_finished', 'status': 'error', 'git_failure': {'kind': 'exit', 'exit_code': 2}},
                {'kind': 'task_tool_finished', 'status': 'ok', 'result': {'state': 'changes_requested'}},
                {'kind': 'task_tool_finished', 'status': 'ok', 'result': {'stdout': 'operation timed out'}},
                {'kind': 'checkout', 'action': 'fail', 'from': 'R', 'to': 'F'},
                {'kind': 'checkout', 'action': 'success', 'from': 'R', 'to': 'E',
                 'error': 'Acceptance method verify could not run or returned an invalid result.'},
            ]
            for revision, decision in enumerate(records, 1):
                record_revision(root, {**snapshot, 'revision': revision},
                                {'task_name': 'capture', 'claim_id': 'c', 'call_id': 'id', **decision})
            store = TrajectoryStore(root)
            rows = list(store.events(run_id='r1'))
            self.assertEqual(len(rows), len(records))
            self.assertEqual([row['turn_id'] for row in rows[:5]],
                             ['await-turn', 'direct-turn', 'origin', 'external-turn', None])
            self.assertEqual([(row['outcome'], row['error_kind']) for row in rows[5:]], [
                ('blocked', None), ('error', 'env_or_network'), (None, None), ('error', 'control_denied'),
                ('error', 'timeout_or_hang'), ('error', 'env_or_network'), ('error', 'tool_exec_error'),
                ('ok', 'review_rejected'), ('ok', None), ('error', None), ('error', 'tool_exec_error'),
            ])
            for row in rows:
                self.assertEqual(row['tool_call_id'], 'id' if row['kind'] == 'task.checkout' else None)
            for row in rows:
                task_digest = row['task'].split('@sha256:')[1]
                self.assertEqual(len(task_digest), 64)
                self.assertEqual(row['fingerprints']['task'], row['task'])
                self.assertIn(f'capture#{task_digest[:8]}', row['summary'])
                self.assertNotIn(task_digest, row['summary'])

    def test_real_run_and_replayed_host_observations_share_frozen_tags(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'workflow').mkdir()
            (root / 'task').mkdir()
            (root / 'workflow' / 'smoke.yaml').write_text(
                'schema: evolis.workflow/v1\nid: smoke\ntasks:\n'
                '  - {id: capture, uses: capture, rely: [], prompt: Record input}\n', encoding='utf-8')
            (root / 'task' / 'capture.yaml').write_text(
                'title: Capture\nguide: Record input\ntools: []\nacceptance: []\n'
                'checkout:\n  fail:\n    methods: [{method: smoke.failure}]\n', encoding='utf-8')
            service = SessionBinding(root)
            acceptance = {'smoke.failure': lambda metadata, _: [] if metadata.get('failed') is True else ['not failed']}
            checkout = Checkout(service, acceptance)
            observer = HermesTrajectory(root, binding_tags=lambda session: claim_tags(
                service.bound_run(Caller(session, 'route'))))
            try:
                for verdict, outcome in [('success', 'ok'), ('fail', 'error')]:
                    caller = Caller(verdict, 'route')
                    run = service.run(caller, {'workflow_name': 'smoke'}, CapabilityRegistry({}, acceptance))
                    self.assertTrue(checkout.submit(caller, 'capture', 'claim')['accepted'])
                    observer.observe('pre_llm_call', session_id=verdict, turn_id='turn',
                                     user_message='完整输入 token=fake-example-secret')
                    observer.observe('post_api_request', session_id=verdict, turn_id='turn',
                                     model='smoke', usage={'input_tokens': 5, 'output_tokens': 0})
                    ids = dict(session_id=verdict, turn_id='turn', tool_call_id='checkout',
                               tool_name='evolis_checkout')
                    observer.observe('pre_tool_call', **ids)
                    result = checkout.submit(caller, 'capture', verdict, metadata={'failed': verdict == 'fail'},
                                             call_id='checkout', turn_id='turn')
                    observer.observe('post_tool_call', **ids, status='ok')
                    self.assertTrue(result['accepted'], result)
                    self.assertEqual(service.store.read(run['run_id'])['task_states']['capture'],
                                     'S' if outcome == 'ok' else 'F')
            finally:
                observer.close()
            store = TrajectoryStore(root)
            events = list(store.events())
            stats = summarize(events, outcome_kind='task.checkout', group_by=('run_id',))
            self.assertEqual(stats['terminal_events'], 2)
            self.assertEqual((stats['outcomes']['ok'], stats['outcomes']['error']), (1, 1))
            self.assertEqual((stats['tokens']['input_tokens'], stats['tokens']['output_tokens'],
                              stats['tokens']['cache_read_tokens']), (10, 0, None))
            for event in (row for row in events if row['kind'] == 'turn.started'):
                self.assertEqual(store.resolve_payload(event)['user_message'], '完整输入 token=[REDACTED]')
                matching = list(store.events(run_id=event['run_id'], workflow=event['workflow'], task=event['task']))
                self.assertEqual({row['track'] for row in matching}, {'agent', 'evolis'})
                correlated = list(store.events(run_id=event['run_id'], turn_id='turn', tool_call_id='checkout',
                                               claim_id=event['claim_id']))
                self.assertEqual({row['kind'] for row in correlated}, {'tool.started', 'task.checkout', 'tool.finished'})
                self.assertEqual({row['fingerprints']['guide'] for row in correlated}, {event['fingerprints']['guide']})
            self.assertNotIn(b'fake-example-secret', store.log.read_bytes())
