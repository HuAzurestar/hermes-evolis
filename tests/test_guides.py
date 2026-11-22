from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from evolis import _plugin as plugin
from evolis.run_events import read_observations
from evolis.run_store import RunStore


class Host:
    def __init__(self):
        self.sections, self.hooks, self.tools = {}, {}, {}
        self.sent = []
        self.accept_delivery = True

    def inject_message(self, text, *, session_key):
        self.sent.append((text, session_key))
        return self.accept_delivery

    def get_config(self, key):
        return None

    def register_system_prompt_section(self, id, content):
        self.sections[id] = content

    def register_hook(self, name, callback):
        self.hooks.setdefault(name, []).append(callback)

    def register_tool(self, *, name, handler, **kwargs):
        self.tools[name] = handler


class GuideTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        repo = Path(temp.name).resolve()
        self.root = repo / 'profile'
        source = repo / 'source'
        source.mkdir()
        subprocess.run(['git', 'init', '-q', str(source)], check=True)
        subprocess.run(['git', '-C', str(source), '-c', 'user.name=Test', '-c', 'user.email=t@example.invalid',
                        'commit', '-qm', 'fixture', '--allow-empty'], check=True)
        for name in ('workflow', 'task'):
            (self.root / name).mkdir(parents=True)
        (self.root / '.env').write_text(f'TEST_REPO_DIR="{source.as_posix()}"\nWORKSPACE_ROOT="../work"\n')
        (self.root / 'workflow/demo.yaml').write_text('''\
schema: evolis.workflow/v1
id: demo
workspace: git
tasks:
  - {id: A, uses: a, rely: [], hint: advisory-A}
  - {id: B, uses: b, rely: [A], prompt: objective-B, hint: advisory-B}
''', encoding='utf-8')
        for name, tools in [('a', '[{ref: evolis_git_status}]'), ('b', '[]')]:
            (self.root / f'task/{name}.yaml').write_text(
                f'title: {name}\nguide: frozen-{name}\ntools: {tools}\nacceptance: []\n', encoding='utf-8')
        self.host = Host()
        modules = {
            'hermes_constants': SimpleNamespace(get_hermes_home=lambda: self.root),
            'tools.registry': SimpleNamespace(registry=SimpleNamespace(get_all_tool_names=lambda: [])),
            'agent.delegation_context': SimpleNamespace(is_delegated_child_process_context=lambda: self.child),
            'gateway.session_context': SimpleNamespace(_bound_session_value=lambda _: self.session,
                                                       bound_session_key=lambda: 'route'),
            'tools.approval_context': None,
        }
        env = patch.dict(sys.modules, modules)
        env.start()
        self.addCleanup(env.stop)
        self.session, self.child = 'main', False
        plugin.register(self.host)

    def call(self, name, **arguments):
        return json.loads(self.host.tools[name](arguments, session_id=self.session))

    def checkout(self, name, action):
        return self.call('evolis_checkout', task_name=name, action=action)

    def hook(self, session='main', **facts):
        results = [callback(session_id=session, **facts) for callback in self.host.hooks['pre_llm_call']]
        return next((result['context'] for result in results if result is not None), None)

    def current_context(self):
        return json.loads(self.hook().split('\n', 1)[1])

    def finish(self, turn_id):
        for hook in self.host.hooks['post_llm_call']:
            self.assertIsNone(hook(session_id=self.session, turn_id=turn_id, assistant_response='DONE!'))

    def record(self, ref='https://example.test/read-only', **metadata):
        return self.call('evolis_record_evidence', task_name='A', metadata=metadata,
                         evidence={'input': {'kind': 'url', 'ref': ref}})

    def test_later_turn_consumes_then_real_checkout_unlocks_b_without_claiming(self):
        run = self.call('evolis_run', workflow_name='demo')['run_id']
        self.checkout('A', 'claim')
        payload = self.record(value='read marker')
        self.assertTrue(payload['recorded'])
        store = RunStore(self.root)
        self.assertEqual(store.read(run)['task_states'], {'A': 'R', 'B': 'C'})
        self.finish('original')
        self.finish('original')
        self.assertEqual(len(self.host.sent), 1)
        message, route = self.host.sent[0]
        self.assertEqual(route, 'route')
        context = self.hook(turn_id='repair', user_message=message)
        arguments = json.loads(context.split('Arguments: ', 1)[1])
        self.assertEqual(arguments['metadata'], {'value': 'read marker'})
        result = self.call('evolis_checkout', **arguments)
        self.assertTrue(result['accepted'])
        self.finish('repair')
        self.assertEqual(len(self.host.sent), 1)
        snapshot = store.read(run)
        self.assertEqual(snapshot['task_states'], {'A': 'S', 'B': 'P'})
        events = {e['kind']: e for e in read_observations(store, snapshot) if 'delivery_id' in e}
        self.assertEqual(events['delivery_accepted']['delivery_id'], events['delivery_consumed']['delivery_id'])
        self.assertEqual((events['delivery_accepted']['turn_id'], events['delivery_consumed']['turn_id']),
                         ('original', 'repair'))
        self.finish('manual')
        message = self.host.sent[-1][0]
        self.assertIn('Claim the current Task "B"', self.hook(turn_id='claim-B', user_message=message))

    def test_no_progress_ignores_own_hint_and_repeated_payload(self):
        run = self.call('evolis_run', workflow_name='demo')['run_id']
        self.checkout('A', 'claim')
        self.finish('execute')
        self.assertIn('next-step hint', self.hook(turn_id='retry', user_message=self.host.sent[0][0]))
        self.finish('retry')
        self.assertEqual(len(self.host.sent), 1)
        self.record()
        self.finish('evidence')
        self.assertEqual(len(self.host.sent), 2)
        self.record(value='changed metadata is not new evidence')
        self.finish('no-progress')
        self.assertEqual(len(self.host.sent), 2)
        store = RunStore(self.root)
        snapshot = store.read(run)
        self.assertEqual(sum(e['kind'] == 'continuation_paused' for e in read_observations(store, snapshot)), 2)
        self.record(ref='https://example.test/another')
        self.finish('new-evidence')
        self.assertEqual(len(self.host.sent), 3)

    def test_waiting_terminal_and_revoked_do_not_send(self):
        run = self.call('evolis_run', workflow_name='demo')['run_id']
        self.checkout('A', 'claim')
        waiting = self.call('evolis_checkout', task_name='A', action='attempt',
                            metadata={'external_question': 'Need a human answer'})
        self.assertEqual(waiting['current']['state'], 'B')
        self.finish('waiting')
        self.assertEqual(self.host.sent, [])
        store = RunStore(self.root)
        # Drive the remaining negative states via committed control snapshots;
        # neither completion nor withdrawal may be inferred from model text.
        snapshot = store.read(run)
        store.commit(run, expected_revision=snapshot['revision'], task_states={'A': 'F'},
                     decision={'kind': 'fixture_terminal'})
        self.finish('terminal')
        self.assertEqual(self.host.sent, [])

    def test_attempt_evidence_prompts_checkout_without_a_next_step_hint(self):
        workflow = self.root / 'workflow/demo.yaml'
        workflow.write_text(workflow.read_text().replace(', hint: advisory-A', ''), encoding='utf-8')
        card = self.root / 'task/a.yaml'
        card.write_text(card.read_text() + 'checkout:\n  success:\n    metadata: {marker: string}\n'
                        '    evidence: {input: url}\n', encoding='utf-8')
        run = self.call('evolis_run', workflow_name='demo')['run_id']
        self.checkout('A', 'claim')
        evidence = {'input': {'kind': 'url', 'ref': 'https://example.test/evidence'}}
        attempt = self.call('evolis_checkout', task_name='A', action='attempt', metadata={}, evidence=evidence)
        self.assertTrue(attempt['accepted'])
        self.finish('incomplete')
        self.assertEqual(self.host.sent, [])
        metadata = {'marker': 'read marker'}
        attempt = self.call('evolis_checkout', task_name='A', action='attempt', metadata=metadata, evidence=evidence)
        self.assertTrue(attempt['accepted'])
        self.assertEqual(attempt['current']['state'], 'R')
        self.finish('original')
        self.assertEqual(len(self.host.sent), 1)
        context = self.hook(turn_id='repair', user_message=self.host.sent[0][0])
        assert context is not None
        args = json.loads(context.split('Arguments: ', 1)[1])
        self.assertEqual(args, dict(task_name='A', action='success', metadata=metadata, evidence=evidence))
        self.assertTrue(self.call('evolis_checkout', **args)['accepted'])
        self.finish('repair')
        self.assertEqual(len(self.host.sent), 1)
        self.assertEqual(RunStore(self.root).read(run)['task_states'], {'A': 'S', 'B': 'P'})

    def test_changed_file_at_same_ref_counts_only_after_committed_evidence(self):
        run = self.call('evolis_run', workflow_name='demo')['run_id']
        self.checkout('A', 'claim')
        file = self.root / 'evolis' / 'evidence' / run / 'fixture.txt'
        file.parent.mkdir(parents=True)
        evidence = {'input': {'kind': 'file', 'ref': 'fixture.txt'}}
        args = dict(task_name='A', evidence=evidence, metadata={})
        file.write_bytes(b'fixture A')
        self.assertTrue(self.call('evolis_record_evidence', **args)['recorded'])
        self.finish('original')
        self.assertEqual(len(self.host.sent), 1)
        original_token = self.host.sent[0][0]
        self.assertTrue(self.call('evolis_record_evidence', **args)['recorded'])
        self.finish('same-bytes')
        self.assertEqual(len(self.host.sent), 1)
        file.write_bytes(b'fixture B')
        self.finish('uncommitted-file-change')
        self.assertEqual(len(self.host.sent), 1)
        result = self.call('evolis_checkout', action='attempt', **args)
        self.assertTrue(result['accepted'])
        self.assertEqual(result['receipt']['evidence_file_digests'], {'input': sha256(b'fixture B').hexdigest()})
        self.finish('committed-new-bytes')
        self.assertEqual(len(self.host.sent), 2)
        hook = self.host.hooks['pre_llm_call'][0]
        self.assertEqual(hook(session_id='main', turn_id='stale', user_message=original_token)['action'], 'block')
        self.assertTrue(self.call('evolis_record_evidence', **args)['recorded'])
        self.finish('same-new-bytes-via-other-tool')
        self.assertEqual(len(self.host.sent), 2)

    def test_queued_hint_is_blocked_after_revocation(self):
        run = self.call('evolis_run', workflow_name='demo')['run_id']
        self.checkout('A', 'claim')
        self.record()
        self.finish('original')
        store = RunStore(self.root)
        snapshot = store.read(run)
        snapshot['control']['execution_allowed'] = False
        store.commit(run, expected_revision=snapshot['revision'], task_states={},
                     decision={'kind': 'permit_revoked'}, control=snapshot['control'])
        verdict = self.host.hooks['pre_llm_call'][0](session_id='main', turn_id='queued',
                                                    user_message=self.host.sent[0][0])
        self.assertEqual(verdict['action'], 'block')
        self.assertIn('error', self.checkout('A', 'success'))
        self.finish('after-revoke')
        self.assertEqual(len(self.host.sent), 1)
        self.assertFalse(any(e['kind'] == 'delivery_consumed' for e in read_observations(store, store.read(run))))

    def test_rejected_delivery_remains_unconsumed_and_is_not_retried(self):
        self.call('evolis_run', workflow_name='demo')
        self.host.accept_delivery = False
        self.finish('original')
        self.finish('later')
        self.assertEqual(len(self.host.sent), 1)
        hook = self.host.hooks['pre_llm_call'][0]
        self.assertEqual(hook(session_id='main', turn_id='later', user_message=self.host.sent[0][0])['action'], 'block')

    def test_checkout_delivers_frozen_successor_and_preserves_tool_authority(self):
        self.assertEqual(self.host.sections, {'evolis.system-guide': plugin.SYSTEM_GUIDE})
        self.assertIsNone(self.hook())
        started = self.call('evolis_run', workflow_name='demo')
        before = self.current_context()
        self.assertEqual((before['guide'], before['hint'], before['revision']), ('frozen-a', 'advisory-A', 0))
        self.assertNotIn('frozen-b', self.hook())
        self.assertNotIn('workspace', before)
        self.assertIsNone(self.hook(session='mismatch'))
        self.assertIsNone(self.hook(parent_session_id='parent'))
        self.child = True
        self.assertIsNone(self.hook())
        self.child = False
        self.session = 'unrelated'
        self.assertIsNone(self.hook(session='unrelated'))
        self.session = 'main'
        (self.root / 'task/b.yaml').unlink()  # Must use the committed definition, not live YAML.
        claimed = self.checkout('A', 'claim')['current']
        self.assertEqual(claimed['guide_version'], before['guide_version'])
        self.assertNotIn('next_call', claimed)
        status = {'tool_name': 'evolis_git_status', 'tool_args': {}}
        self.assertEqual(self.call('evolis_task_tool', task_name='A', **status)['status'], '')
        result = self.checkout('A', 'success')
        self.assertTrue(result['accepted'])
        self.assertEqual(result['receipt']['task_states'], {'A': 'S', 'B': 'P'})
        successor = result['current']
        self.assertEqual((successor['task_name'], successor['guide'], successor['hint']),
                         ('B', 'frozen-b\n\nobjective-B', 'advisory-B'))
        self.assertNotEqual(successor['guide_version'], before['guide_version'])
        call = successor['next_call']
        self.assertEqual(call, {'name': 'evolis_checkout', 'arguments': {'task_name': 'B', 'action': 'claim'}})
        self.assertIn('error', self.call('evolis_task_tool', task_name='A', **status))
        self.assertIn('error', self.call('evolis_task_tool', task_name='B', **status))
        # Feed the Checkout result's call directly into the registered tool (no new Turn hook).
        claimed_b = self.call(call['name'], **call['arguments'])['current']
        after = self.current_context()
        self.assertEqual((after['task_name'], after['state'], after['guide_version']),
                         ('B', 'R', successor['guide_version']))
        self.assertEqual(claimed_b['guide_version'], successor['guide_version'])
        self.assertNotIn('frozen-a', self.hook())
        self.assertNotIn('advisory-A', self.hook())
        self.assertIn('error', self.call('evolis_task_tool', task_name='B', **status))
        self.checkout('B', 'success')
        self.assertEqual(self.current_context()['next'], 'logout')
        self.call('evolis_logout')
        self.assertIsNone(self.hook())
        self.assertEqual(RunStore(self.root).read(started['run_id'])['task_states'], {'A': 'S', 'B': 'S'})

    def test_read_error_never_reuses_previous_guide(self):
        self.call('evolis_run', workflow_name='demo')
        self.assertIn('frozen-a', self.hook())
        with patch.object(RunStore, 'list_runs', side_effect=OSError('private storage path')):
            message = self.hook()
        self.assertIn('could not confirm', message)
        self.assertNotIn('storage path', message)
        self.assertNotIn('frozen-a', message)

    def test_no_guidance_after_execution_revoked(self):
        run = self.call('evolis_run', workflow_name='demo')
        store = RunStore(self.root)
        snapshot = store.read(run['run_id'])
        snapshot['control']['execution_allowed'] = False
        store.commit(run['run_id'], expected_revision=0, task_states={}, decision={'kind': 'permit_revoked'},
                     control=snapshot['control'])
        self.assertIsNone(self.hook())
        self.assertIn('error', self.checkout('A', 'claim'))
