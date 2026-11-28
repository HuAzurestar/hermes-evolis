from pathlib import Path
from hashlib import sha256
import json
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from ruamel.yaml import YAML

from evolis import _plugin as plugin
from evolis.trajectory import TrajectoryStore
from evolis.trajectory_business import tags
from evolis.trajectory_hermes import HOOKS, HermesTrajectory
from evolis.trajectory_stats import summarize
from test_guides import Host


class HermesTrajectoryTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.store = TrajectoryStore(self.root)

    def adapter(self, binding_tags=lambda session_id: None, **kwargs):
        observer = HermesTrajectory(self.root, binding_tags=binding_tags, **kwargs)
        self.addCleanup(observer.close)
        return observer

    def test_documented_hooks_record_lifecycle_and_only_provider_usage(self):
        observer = self.adapter()
        ctx = Host()
        observer.register(ctx)
        manifest = Path(plugin.__file__).with_name('plugin.yaml')
        self.assertLessEqual(set(ctx.hooks), set(YAML(typ='safe').load(manifest)['provides_hooks']))
        ids = dict(session_id='s', task_id='not-s', turn_id='t', platform='cli')
        provider = dict(ids, api_request_id='opaque/attempt', api_call_count=2, provider='p', model='m')
        sequence = [
            ('on_session_start', 'session.started', dict(session_id='s')),
            ('pre_llm_call', 'turn.started', dict(ids, user_message=[{'type': 'text', 'text': 'request text'}],
                                                conversation_history=object())),
            ('pre_api_request', 'llm.request', dict(provider, request={'messages': ['wire']},
                                                   request_messages=object())),
            ('api_request_error', 'llm.error', dict(provider, api_request_id='failed', retryable=True,
                                                   api_duration=0.5, error={'type': 'RateLimit', 'message': 'retry'})),
            ('post_api_request', 'llm.usage', dict(provider, api_duration=0.124, response={'text': 'wire reply'},
                                                  assistant_message=object(), usage={'input_tokens': 7,
                                                  'output_tokens': 4, 'cache_read_tokens': 30,
                                                  'cache_write_tokens': 0, 'prompt_tokens': 37})),
            ('pre_tool_call', 'tool.started', dict(ids, tool_name='read_file', tool_call_id='call',
                                                  api_request_id='opaque/attempt', args={'api_key': 'key-value'})),
            ('post_tool_call', 'tool.finished', dict(ids, tool_name='read_file', tool_call_id='call',
                                                    api_request_id='opaque/attempt', status='blocked',
                                                    duration_ms=0, result='Bearer ABCDEF')),
            ('pre_approval_request', 'approval.requested', dict(ids, tool_call_id='call', command='omit command')),
            ('post_approval_response', 'approval.resolved', dict(ids, tool_call_id='call', choice='deny')),
            ('on_human_input_request', 'human_input.requested', dict(ids, kind='clarify', request_id='q', prompt='question')),
            ('on_human_input_resolved', 'human_input.resolved', dict(ids, kind='clarify', request_id='q',
                                                                    outcome='answered', answer='omit answer')),
            ('subagent_start', 'subagent.started', dict(parent_session_id='s', parent_turn_id='t', child_session_id='child')),
            ('subagent_stop', 'subagent.finished', dict(parent_session_id='s', parent_turn_id='t', child_session_id='child',
                                                        child_status='failed', duration_ms=5)),
            ('post_compaction', 'context.compacted', dict(session_id='s', old_session_id='old', reason='threshold')),
            ('post_llm_call', 'turn.response', dict(ids, assistant_response='reply', side_question_token='omit lease')),
            ('on_session_end', 'turn.finished', dict(ids, completed=True, failed=False, interrupted=False)),
            ('on_session_finalize', 'session.finished', dict(session_id='s', reason='exit')),
            ('on_session_reset', 'session.reset', dict(session_id='s', old_session_id='old', new_session_id='s')),
        ]
        self.assertEqual({hook for hook, _, _ in sequence}, set(HOOKS))
        for hook, _, facts in sequence:
            self.assertIsNone(ctx.hooks[hook][0](**facts))
        observer.close()
        events = list(self.store.events(track='agent', session_id='s'))
        self.assertEqual([event['kind'] for event in events], [kind for _, kind, _ in sequence])
        rows = {event['kind']: event for event in events}
        self.assertEqual(rows['turn.finished']['outcome'], 'ok')
        self.assertEqual(rows['tool.finished']['outcome'], 'blocked')
        self.assertEqual(rows['tool.finished']['duration_ms'], 0)
        self.assertEqual(rows['llm.error']['error_kind'], 'RateLimit')
        self.assertEqual(rows['llm.usage']['duration_ms'], 124)
        self.assertEqual(rows['approval.resolved']['outcome'], 'denied')
        self.assertEqual(rows['subagent.finished']['outcome'], 'error')
        self.assertEqual(rows['subagent.finished']['payload']['child_session_id'], 'child')
        self.assertEqual(rows['subagent.finished']['turn_id'], 't')
        for kind in ('llm.request', 'llm.usage', 'tool.started', 'tool.finished'):
            self.assertEqual(rows[kind]['payload']['api_request_id'], 'opaque/attempt')
        self.assertEqual(rows['human_input.requested']['payload']['request_id'],
                         rows['human_input.resolved']['payload']['request_id'])
        self.assertEqual(rows['tool.started']['payload']['args']['api_key'], '[REDACTED]')
        self.assertEqual(rows['tool.finished']['payload']['result'], '[REDACTED]')
        raw = self.store.log.read_text()
        for omitted in ('omit command', 'omit answer', 'omit lease', 'key-value', 'ABCDEF'):
            self.assertNotIn(omitted, raw)
        stats = summarize(events, outcome_kind='turn.finished')
        self.assertEqual(stats['terminal_events'], 1)
        self.assertEqual(stats['usage_events'], 1)
        self.assertEqual(stats['tokens'], dict(input_tokens=7, output_tokens=4, cache_read_tokens=30,
                                               cache_write_tokens=0, reasoning_tokens=None))

    def test_skill_version_fingerprints_served_content_only(self):
        observer = self.adapter()
        common = dict(session_id='s', turn_id='turn', tool_name='skill_view', status='ok')
        for content in ('original', 'changed'):
            observer.observe('post_tool_call', **common, args={'name': 'alias'},
                             result=json.dumps({'success': True, 'name': 'canonical', 'content': content}))
        observer.observe('post_tool_call', **common, args={'file_path': 'references/example.md'},
                         result={'success': True, 'name': 'canonical', 'content': 'not the skill'})
        observer.observe('post_tool_call', **common, result={'success': True, 'name': 'canonical'})
        observer.close()
        observed = [event.get('skill') for event in self.store.events()]
        self.assertEqual(observed, [f'canonical@sha256:{sha256(item).hexdigest()}'
                                    for item in (b'original', b'changed')] + [None, None])

    def test_failures_and_unknowns_are_not_success(self):
        observer = self.adapter()
        observer.observe('pre_llm_call', task_id='not-a-session')
        for turn, facts in enumerate(({'failed': True}, {'interrupted': True},
                                      {'turn_exit_reason': 'blocked_by_plugin_pre_llm_call'},
                                      {'completed': False}), start=1):
            observer.observe('on_session_end', session_id='s', turn_id=str(turn), **facts)
        observer.observe('post_tool_call', session_id='s', tool_name='clarify', result='raw answer')
        observer.observe('post_api_request', session_id='s', usage={'input_tokens': True, 'cache_write_tokens': -1})
        observer.close()
        rows = list(self.store.events())
        self.assertEqual([r['outcome'] for r in rows], ['error', 'interrupted', 'blocked', None, None, 'ok'])
        self.assertIsNone(rows[-1]['turn_id'])
        self.assertTrue(all(value is None for value in rows[-1]['usage'].values()))
        self.assertNotIn('result', rows[-2]['payload'])
        self.assertTrue(all(r['trajectory_id'] == 's' and r.get('run_id') is None for r in rows))

    def test_opt_in_plugin_uses_bound_business_fingerprints_at_observation(self):
        ctx = Host()
        snapshot = {'run_id': 'r1', 'task_states': {'build': 'R'}, 'definition': {'id': 'wf', 'tasks': [
            {'id': 'build', 'task': {'id': 'build'}, 'prompt': 'do it'}]}}
        fake_constants = SimpleNamespace(get_hermes_home=lambda: self.root)
        with patch.object(ctx, 'get_config', side_effect=lambda key: key == 'trajectory_enabled'), \
                patch.dict('sys.modules', hermes_constants=fake_constants), \
                patch.object(plugin, '_host_caller', side_effect=[('s', 'live-route'), PermissionError()]), \
                patch('evolis.session_binding.SessionBinding.bound_run', return_value=snapshot):
            plugin.register(ctx)
            observer = ctx.hooks['post_api_request'][0].func.__self__
            self.addCleanup(observer.close)
            for session in ('s', 'other'):
                ctx.hooks['post_api_request'][0](session_id=session, usage={'input_tokens': 1})
            snapshot['task_states']['build'] = 'S'
        observer.close()
        bound, unbound = list(self.store.events())
        self.assertEqual(bound['trajectory_id'], 'r1')
        self.assertEqual(bound['run_id'], 'r1')
        for key, value in tags(snapshot, 'build').items():
            self.assertEqual(bound[key], value)
        self.assertEqual(unbound['trajectory_id'], 'other')
        self.assertIsNone(unbound.get('run_id'))

    def test_slow_or_broken_sink_does_not_veto_hooks(self):
        observer = self.adapter(queue_size=1)
        arrived, release = Event(), Event()

        def append(**event):
            arrived.set()
            release.wait(2)
            raise OSError('do not log this raw exception')

        with patch.object(observer.store, 'append', side_effect=append), self.assertLogs(level='WARNING') as logs:
            try:
                self.assertIsNone(observer.observe('pre_tool_call', session_id='s'))
                self.assertTrue(arrived.wait(2))
                self.assertIsNone(observer.observe('pre_tool_call', session_id='s'))
                self.assertIsNone(observer.observe('pre_tool_call', session_id='s'))  # full: never wait
            finally:
                release.set()
                observer.close()
        rendered = '\n'.join(logs.output)
        self.assertIn('queue full', rendered)
        self.assertIn('could not write', rendered)
        self.assertNotIn('raw exception', rendered)
