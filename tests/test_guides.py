import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from evolis import _plugin as plugin
from evolis.run_store import RunStore


class Host:
    def __init__(self):
        self.sections, self.hooks, self.tools = {}, {}, {}
        self.middleware = {}

    def get_config(self, key):
        return None

    def register_system_prompt_section(self, id, content):
        self.sections[id] = content

    def register_hook(self, name, callback):
        self.hooks.setdefault(name, []).append(callback)

    def register_middleware(self, name, callback):
        self.middleware[name] = callback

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

    def compact(self, **facts):
        for callback in self.host.hooks['post_compaction']:
            callback(session_id=self.session, **facts)

    def wire(self, request, api_mode='chat_completions', **facts):
        return self.host.middleware['llm_request'](request=request, api_mode=api_mode,
                                                   **{'session_id': self.session, 'turn_id': 'B-turn', **facts})

    def claim_b(self):
        self.call('evolis_run', workflow_name='demo')
        self.checkout('A', 'claim')
        self.checkout('A', 'success')
        return self.checkout('B', 'claim')['current']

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

    def test_compaction_restores_exact_committed_b_and_preserves_history(self):
        b = self.claim_b()
        (self.root / 'task/b.yaml').unlink()
        tool_msg = {'role': 'tool', 'tool_call_id': 'claim-b', 'content': 'retained tool output'}
        request = {'messages': [{'role': 'system', 'content': 'unrelated system text'}, tool_msg]}
        self.assertIsNone(self.wire(request))  # no compaction yet
        self.compact()
        self.assertEqual(self.checkout('B', 'success')['error'], plugin.GUIDE_PAUSED)
        self.assertIsNone(self.wire(request, turn_id='B-turn:side_question'))
        self.assertEqual(self.checkout('B', 'success')['error'], plugin.GUIDE_PAUSED)
        result = self.wire(request)
        restored = result['request']
        text = restored['messages'][0]['content']
        self.assertTrue(text.startswith('unrelated system text\n\n' + plugin.SYSTEM_GUIDE))
        view = json.loads(text.split(plugin.GUIDE_PREFIX, 1)[1])
        self.assertEqual(view, self.current_context())
        self.assertEqual((view['task_name'], view['state'], view['guide'], view['guide_version']),
                         ('B', 'R', b['guide'], b['guide_version']))
        self.assertNotIn('frozen-a', text)
        self.assertEqual(result['reason'], 'committed guide version=' + b['guide_version'])
        self.assertEqual(restored['messages'][1:], [tool_msg])
        self.assertEqual(request['messages'][0]['content'], 'unrelated system text')
        self.assertEqual(self.wire(restored)['request'], restored)  # idempotent
        self.assertEqual(self.wire(request)['request'], restored)  # fresh retry kwargs
        self.assertIn('error', self.call('evolis_task_tool', task_name='A',
                                        tool_name='evolis_git_status', tool_args={}))
        self.assertTrue(self.checkout('B', 'success')['accepted'])
        self.assertTrue(self.call('evolis_logout')['unbound'])
        self.assertIsNone(self.wire(request))

    def test_failed_recovery_pauses_side_effects_and_recovers_on_later_request(self):
        started = self.call('evolis_run', workflow_name='demo')
        self.checkout('A', 'claim')
        self.compact()
        good = {'input': [], 'instructions': 'host system'}
        self.assertIsNotNone(self.wire(good, 'codex_responses'))
        before = RunStore(self.root).read(started['run_id'])['revision']
        with self.assertLogs(plugin.__name__, level='WARNING') as logs:
            with patch.object(RunStore, 'list_runs', side_effect=OSError('private path')):
                self.assertIsNone(self.wire(good, 'codex_responses'))
        self.assertNotIn('private path', str(logs.output))
        self.assertEqual(self.call('evolis_task_tool', task_name='A', tool_name='evolis_git_status',
                                   tool_args={})['error'], plugin.GUIDE_PAUSED)
        self.assertEqual(self.checkout('A', 'success')['error'], plugin.GUIDE_PAUSED)
        self.assertEqual(self.call('evolis_list', instance='workflow_run')['runs'][0]['state'], 'R')
        self.assertEqual(RunStore(self.root).read(started['run_id'])['revision'], before)
        with self.assertLogs(plugin.__name__, level='WARNING'):
            self.assertIsNone(self.wire({'input': None}, 'codex_responses'))
        self.assertEqual(self.checkout('A', 'success')['error'], plugin.GUIDE_PAUSED)
        self.assertIn(plugin.SYSTEM_GUIDE, self.wire(good, 'codex_responses')['request']['instructions'])
        self.assertTrue(self.checkout('A', 'success')['accepted'])
        self.assertEqual(self.checkout('B', 'claim')['error'], plugin.GUIDE_PAUSED)
        self.assertIn('frozen-b', self.wire(good, 'codex_responses')['request']['instructions'])
        self.assertEqual(self.checkout('B', 'claim')['current']['state'], 'R')

    def test_compaction_is_scoped_and_never_grants_rotated_session_authority(self):
        request = {'messages': []}
        self.compact()  # unbound session
        self.assertIsNone(self.wire(request))
        self.claim_b()
        self.child = True
        self.compact()
        self.child = False
        self.assertIsNone(self.wire(request))
        self.compact()
        self.assertIsNone(self.wire(request, session_id='unrelated'))
        self.session = 'unrelated'
        self.assertIsNone(self.wire(request))
        self.session = 'rotated'
        with self.assertLogs(plugin.__name__, level='WARNING'):
            self.compact(old_session_id='main')
        self.assertIsNone(self.wire(request))
        self.assertEqual(self.checkout('B', 'success')['error'], plugin.GUIDE_PAUSED)
        self.assertEqual(self.call('evolis_list', instance='workflow_run')['runs'], [])

    def test_block_payloads_preserve_host_cache_metadata_and_fixed_guide(self):
        self.claim_b()
        self.compact()
        for mode, source, get_blocks in (
            ('anthropic_messages', {'messages': [], 'system': [
                {'type': 'text', 'text': plugin.SYSTEM_GUIDE, 'cache_control': {'type': 'ephemeral'}}]},
             lambda request: request['system']),
            ('bedrock_converse', {'messages': [], 'system': [
                {'text': plugin.SYSTEM_GUIDE}, {'cachePoint': {'type': 'default'}}]},
             lambda request: request['system']),
            ('chat_completions', {'messages': [{'role': 'system', 'content': [
                {'type': 'text', 'text': plugin.SYSTEM_GUIDE}]}]},
             lambda request: request['messages'][0]['content']),
        ):
            with self.subTest(mode=mode):
                original = get_blocks(source)
                result = get_blocks(self.wire(source, mode)['request'])
                self.assertEqual(result[:-1], original)
                self.assertIn('frozen-b', result[-1]['text'])
                self.assertNotIn(plugin.SYSTEM_GUIDE, result[-1]['text'])
