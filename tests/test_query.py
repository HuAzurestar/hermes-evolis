from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
import json
import os
import subprocess
import sys
from tempfile import TemporaryDirectory
from typing import Any
import unittest
from unittest.mock import patch

from evolis.adapters.hermes.gateway_bridge import GatewayBridge
from evolis.checkout import BUILTIN_ACCEPTANCE, Checkout
from evolis.core.continuation_state import ExecutionObservation
from evolis.query import Queries
from evolis.run_events import record_hook
from evolis.run_store import _publish
from evolis.session_binding import Caller, SessionBinding
from evolis.workflow import CapabilityRegistry, WorkflowLoadError, load_workflow


class QueryTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix='evolis offline ')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / 'profile'
        (self.root / 'workflow').mkdir(parents=True)
        (self.root / 'task').mkdir()
        self.definition = self.root / 'workflow' / 'demo.yaml'
        self.definition.write_text('schema: evolis.workflow/v1\nid: demo\ntasks: '
            '[{id: A, uses: card, rely: []}, {id: B, uses: card, rely: [A]}]\n', encoding='utf-8')
        self.card = self.root / 'task' / 'card.yaml'
        self.card.write_text('''title: Check evidence
guide: Read only
tools: [{ref: custom.read}]
acceptance: []
checkout:
  fail:
    evidence: {failure_report: file}
    methods: [{method: evolis.nonzero_exit}]
''', encoding='utf-8')
        self.binding = SessionBinding(self.root)
        self.actor = Caller('session', 'route-must-not-leak')
        self.registry = CapabilityRegistry({'custom.read': lambda: self.fail('unexpected tool call')},
                                           BUILTIN_ACCEPTANCE)
        self.checkout = Checkout(self.binding, BUILTIN_ACCEPTANCE)
        self.queries = Queries(self.root)

    def cli(self, *args, code=0) -> Any:
        result = subprocess.run([sys.executable, str(Path(__file__).resolve().parents[1] / 'evolis.py'),
                *args, '--profile-root', str(self.root), '--json'], cwd=self.root.parent,
                env={**os.environ, 'HERMES_PYTHON': 'does-not-exist', 'HERMES_HOME': 'wrong-profile'},
                capture_output=True, encoding='utf-8', timeout=15)
        self.assertEqual(result.returncode, code, result.stderr)
        if code:
            self.assertFalse(result.stdout)
            self.assertNotIn('Traceback', result.stderr)
            return result.stderr
        self.assertFalse(result.stderr)
        return json.loads(result.stdout)

    def test_state_observer_is_shared_by_list_and_detail(self):
        run = self.binding.run(self.actor, {'workflow_name': 'demo'}, self.registry)['run_id']
        self.assertEqual(self.queries.run_show(run)['execution_state'], 'paused_ghost')
        self.checkout.submit(self.actor, 'A', 'claim')
        seen = []

        def observe(snapshot):
            seen.append(snapshot['revision'])
            return ExecutionObservation(run, snapshot['revision'], snapshot['control']['binding']['binding_id'],
                                        'leased', 'private lease', datetime.now(timezone.utc) + timedelta(minutes=1))

        queries = Queries(self.root, state_observer=observe)
        listed, = queries.run_list()['runs']
        shown, _timeline = queries.run_detail(run)
        self.assertEqual(seen, [listed['revision'], shown['revision']])
        for row in (listed, shown):
            self.assertEqual((row['execution_state'], row['execution_reason']), ('active', 'execution_lease'))
            self.assertNotIn('private lease', json.dumps(row))

    def test_gateway_readback_is_used_by_cli_without_a_lease(self):
        from evolis.surfaces.cli.cli import main

        actor = Caller('20261208_120000_abcdef', 'agent:main:local:dm:session')
        run = self.binding.run(actor, {'workflow_name': 'demo'}, self.registry)['run_id']
        self.checkout.submit(actor, 'A', 'claim')
        def query(*command):
            with redirect_stdout(StringIO()) as stream:
                self.assertEqual(main([*command, '--profile-root', str(self.root), '--json']), 0)
            return json.loads(stream.getvalue())

        with (patch.object(GatewayBridge, 'session_info', return_value={'status': 'ready', 'running': True}) as info,
              patch.object(GatewayBridge, 'pending_approvals', return_value={'status': 'ready', 'approvals': []}) as asks):
            self.assertEqual(query('run', 'show', run)['execution_state'], 'paused_ghost')
            asks.return_value = {'status': 'ready', 'approvals': [{'request_id': 'private prompt'}]}
            [listed] = query('run', 'list')['runs']
            self.assertEqual((listed['execution_state'], listed['execution_reason']),
                             ('needs_human', 'host_approval_pending'))
            self.assertNotIn('private prompt', json.dumps(listed))
            asks.reset_mock()
            info.return_value = {'status': 'dead', 'reason': 'gateway_absent'}
            shown = query('run', 'show', run)
            self.assertEqual((shown['execution_state'], shown['execution_reason']), ('stale_degraded', 'host_dead'))
            info.assert_called_with(actor.session_id)
            asks.assert_not_called()

    def test_successor_and_failure_offline_after_templates_removed(self):
        self.assertEqual(self.cli('workflow', 'list'), self.queries.workflow_list())
        shown = self.cli('workflow', 'show', 'demo')
        self.assertEqual(shown, self.queries.workflow_show('demo'))
        self.assertEqual(shown['definition']['tasks'][0]['task']['tools'], ['custom.read'])
        with self.assertRaisesRegex(WorkflowLoadError, 'custom.read'):
            load_workflow(self.root, 'demo', CapabilityRegistry({}, BUILTIN_ACCEPTANCE))
        run = self.binding.run(self.actor, {'workflow_name': 'demo'}, self.registry)['run_id']
        self.assertIsNone(self.queries.task_show(run, 'A')['latest_decision'])
        self.checkout.submit(self.actor, 'A', 'claim')
        hook = {'session_id': 'session', 'turn_id': 'turn', 'tool_call_id': 'call', 'tool_name': 'read'}
        record_hook(self.binding, self.actor, dict(hook, hook='pre_tool_call'))
        evidence = {'source': {'kind': 'url', 'ref': 'https://example.invalid/input'}}
        self.checkout.submit(self.actor, 'A', 'success', {'sha': 'abc'}, evidence)
        seen = self.queries.run_show(run)
        self.assertEqual((seen['task_states'], seen['current_task']), ({'A': 'S', 'B': 'P'}, 'B'))
        self.checkout.submit(self.actor, 'B', 'claim')
        record_hook(self.binding, self.actor, dict(hook, hook='post_tool_call', status='error'))
        self.assertEqual(self.cli('run', 'show', run)['task_states'], {'A': 'S', 'B': 'R'})
        folder = self.root / 'evolis' / 'evidence' / run
        folder.mkdir(parents=True)
        (folder / 'failed.json').write_text('{"exit_code": 2}', encoding='utf-8')
        failed = {'failure_report': {'kind': 'file', 'ref': 'failed.json'}}
        self.checkout.submit(self.actor, 'B', 'fail', evidence=failed)
        self.binding.logout(self.actor)
        self.definition.unlink()
        self.card.unlink()
        # Deliberately leave abandoned staging and an unpublished run directory.
        run_dir = self.root / 'evolis' / 'runs' / run
        (run_dir / 'events' / '.run-abandoned.tmp').write_bytes(b'{')
        (run_dir.parent / ('f' * 32)).mkdir()
        before = {p: p.read_bytes() if p.is_file() else None for p in self.root.rglob('*')}
        listing = self.cli('run', 'list')
        self.assertEqual(listing, self.queries.run_list())
        self.assertEqual([(r['run_id'], r['state']) for r in listing['runs']], [(run, 'F')])
        run_view = self.cli('run', 'show', run)
        self.assertEqual(run_view, self.queries.run_show(run))
        self.assertNotIn('route-must-not-leak', json.dumps(run_view))
        self.assertEqual(run_view['definition'], shown['definition'])
        task = self.cli('task', 'show', run, 'A')
        self.assertEqual(task, self.queries.task_show(run, 'A'))
        self.assertEqual((task['state'], task['metadata'], task['evidence']), ('S', {'sha': 'abc'}, evidence))
        failure = self.cli('task', 'show', run, 'B')
        self.assertEqual((failure['state'], failure['evidence'], failure['latest_decision']['to']), ('F', failed, 'F'))
        timeline = self.cli('events', run)
        self.assertEqual(timeline, self.queries.events(run))
        self.assertEqual([e['kind'] for e in timeline['events']],
                         ['bind', 'checkout', 'hook', 'checkout', 'checkout', 'hook', 'checkout', 'logout'])
        filtered = self.cli('events', run, '--task', 'A')['events']
        self.assertEqual([e['hook'] for e in filtered if e['source'] == 'hermes'],
                         ['pre_tool_call', 'post_tool_call'])
        self.assertEqual(self.cli('events', run, '--task', 'B')['events'][0]['kind'], 'checkout')
        self.cli('task', 'show', run, 'unknown', code=3)
        self.cli('run', 'show', '0' * 32, code=3)
        self.cli('workflow', 'show', 'demo', code=3)
        self.assertEqual({p: p.read_bytes() if p.is_file() else None for p in self.root.rglob('*')}, before)

    def test_stalled_alert_history_and_current_scope(self):
        run = self.binding.run(self.actor, {'workflow_name': 'demo'}, self.registry)['run_id']
        store = self.binding.store
        started = '2026-11-30T12:34:56+00:00'

        def record(kind, task='A', **extra):
            snapshot = store.read(run)
            control = snapshot['control']
            scope = dict(task_name=task, binding_id=control['binding']['binding_id'],
                         claim_id=control['claims'].get(task, {}).get('claim_id'),
                         stop_revision=control.get('stop_revision'))
            return store.commit(run, expected_revision=snapshot['revision'], task_states={},
                                decision=dict(kind=kind, **{**scope, **extra}))['revision']

        alert = dict(task_name='A', consecutive_idle_turns=2, fingerprint='a' * 64, timestamp=started)
        first = record('stalled_alert', stalled_alert={**alert, 'secret_signal': 'do-not-project',
                                                      'reason': 'unrecognized-private-reason'},
                       origin_turn_id='private-origin', created_at='2026-11-30T00:00:00+00:00')
        snapshot_path = self.root / 'evolis/runs' / run / 'run.json'
        before = snapshot_path.read_bytes()
        shown, timeline = self.queries.run_detail(run)
        self.assertEqual(shown['state'], 'P')
        self.assertEqual(shown['display_status'], 'Stalled')
        self.assertEqual(shown['control_state'], 'active')
        self.assertTrue(shown['execution_allowed'])
        self.assertEqual(shown['stalled_alert'], {**alert, 'revision': first})
        self.assertEqual(self.queries.run_list()['runs'][0]['stalled_alert'], shown['stalled_alert'])
        self.assertEqual(self.cli('run', 'show', run)['stalled_alert'], shown['stalled_alert'])
        event = timeline['events'][-1]
        self.assertEqual((event['kind'], event['observed_at'], event['revision']), ('stalled_alert', started, first))
        self.assertEqual(event['decision']['stalled_alert'], alert)
        self.assertEqual(self.queries.events(run, 'A')['events'][-1], event)
        self.assertEqual(self.queries.events(run, 'B')['events'], [])
        for secret in ('do-not-project', 'private-origin', 'unrecognized-private-reason'):
            self.assertNotIn(secret, json.dumps((shown, timeline, self.queries.task_show(run, 'A'))))
        self.assertEqual(snapshot_path.read_bytes(), before)

        self.assertTrue(self.checkout.submit(self.actor, 'A', 'claim')['accepted'])
        self.assertNotIn('stalled_alert', self.queries.run_show(run))
        heat_alert = {**alert, 'reason': 'heat_approval_not_requested'}
        active = record('stalled_alert', stalled_alert=heat_alert)
        record('stalled_alert_cleared', claim_id='stale-claim')
        self.assertEqual(self.queries.run_show(run)['stalled_alert'], {**heat_alert, 'revision': active})
        self.assertEqual(self.queries.run_list()['runs'][0]['stalled_alert'], {**heat_alert, 'revision': active})
        self.assertEqual(self.queries.events(run, 'A')['events'][-2]['decision']['stalled_alert'], heat_alert)
        cleared = record('stalled_alert_cleared')
        self.assertNotIn('stalled_alert', self.queries.run_show(run))
        self.assertEqual(self.queries.run_show(run)['display_status'], '执行暂停（无活跃租约）')
        self.assertEqual(self.queries.events(run, 'A')['events'][-1]['revision'], cleared)

        record('stalled_alert', stalled_alert=alert)
        store.set_execution(run, allowed=False)
        store.set_execution(run, allowed=True)
        self.assertNotIn('stalled_alert', self.queries.run_show(run))
        record('stalled_alert', stalled_alert=alert)
        self.assertTrue(self.checkout.submit(self.actor, 'A', 'success')['accepted'])
        advanced = self.queries.run_show(run)
        self.assertEqual(advanced['current_task'], 'B')
        self.assertNotIn('stalled_alert', advanced)

    def test_workflow_show_reports_yaml_date_location_without_reading_run_records(self):
        original = self.definition.read_text(encoding='utf-8')
        self.definition.write_text(original.replace('rely: []', 'rely: [], prompt: 2026-02-30'), encoding='utf-8')
        with self.assertRaisesRegex(WorkflowLoadError, r'demo.*workflow/demo\.yaml.*day.*\n.*line 3, column \d+'):
            self.queries.workflow_show('demo')
        err = self.cli('workflow', 'show', 'demo', code=1)
        self.assertIn('workflow/demo.yaml', err)
        self.assertIn('line 3, column', err)
        self.assertNotIn('could not read records', err)

        self.definition.write_text(original, encoding='utf-8')
        self.card.write_text(self.card.read_text(encoding='utf-8').replace('Read only', '2026-02-30'), encoding='utf-8')
        with self.assertRaisesRegex(WorkflowLoadError, r'demo.*节点 A.*task/card\.yaml.*day.*\n.*line 2, column 8'):
            load_workflow(self.root, 'demo', self.registry)
        self.card.write_text(self.card.read_text(encoding='utf-8').replace('2026-02-30', '"2026-02-30"'), encoding='utf-8')
        shown = self.cli('workflow', 'show', 'demo')
        self.assertEqual(shown['capability_check'], 'not_performed')
        self.assertEqual(shown['definition']['tasks'][0]['task']['guide'], '2026-02-30')
        self.assertFalse((self.root / 'evolis').exists())

    def test_empty_profile_and_corruption_are_distinct(self):
        self.root = self.root.parent / 'never-created'
        self.assertEqual(self.cli('run', 'list')['runs'], [])
        self.assertEqual(self.cli('workflow', 'list')['workflows'], [])
        self.assertFalse(self.root.exists())
        self.root = self.binding.profile_root
        self.card.unlink()
        self.assertIn('task/card.yaml', self.cli('workflow', 'show', 'demo', code=1))
        run = '0' * 32
        directory = self.root / 'evolis' / 'runs' / run
        directory.mkdir(parents=True)
        (directory / 'run.json').write_bytes(b'{')
        self.assertIn('invalid committed Run', self.cli('run', 'show', run, code=1))
        self.assertIn('invalid committed Run', self.cli('run', 'list', code=1))
        self.cli('run', 'show', '../outside', code=1)

    def test_delivery_observations_are_independent_and_allowlisted(self):
        run = self.binding.run(self.actor, {'workflow_name': 'demo'}, self.registry)['run_id']
        self.checkout.submit(self.actor, 'A', 'claim')
        directory = self.root / 'evolis/runs' / run / 'events'
        directory.mkdir()
        common = dict(source='hermes', revision=1, binding_id='binding', delivery_id='delivery-1',
                      task_name='A', route='private-route')
        _publish(directory / ('1' * 32 + '.json'), dict(common, kind='delivery_accepted', observed_at='2026-11-22T12:00:00Z'))
        first = self.cli('events', run, '--task', 'A')['events']
        self.assertEqual([e['kind'] for e in first], ['checkout', 'delivery_accepted'])
        _publish(directory / ('2' * 32 + '.json'), dict(common, kind='delivery_consumed', turn_id='turn-2',
                                                        observed_at='2026-11-22T12:00:01Z'))
        events = self.cli('events', run, '--task', 'A')['events']
        self.assertEqual([e['kind'] for e in events], ['checkout', 'delivery_accepted', 'delivery_consumed'])
        self.assertNotIn('private-route', json.dumps(events))
        self.assertEqual(self.queries.task_show(run, 'A')['state'], 'R')
        self.assertEqual(self.queries.events(run, 'B')['events'], [])

    def test_failed_hook_publication_does_not_change_run(self):
        run = self.binding.run(self.actor, {'workflow_name': 'demo'}, self.registry)['run_id']
        before = self.queries.run_show(run)
        with patch('evolis.run_store._replace', side_effect=OSError('failed publication')):
            with self.assertRaises(OSError):
                record_hook(self.binding, self.actor, {'hook': 'pre_llm_call'})
        self.assertEqual(self.queries.run_show(run), before)
        self.assertEqual([e['kind'] for e in self.queries.events(run)['events']], ['bind'])
