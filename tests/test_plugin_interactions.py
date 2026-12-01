import json
import base64
import os
import sys
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import test_guides as fixture
from evolis import _plugin
from evolis.interaction import resolve_interaction
from evolis.run_store import RunStore


class PluginInteractionTests(TestCase):
    setUp = fixture.GuideTests.setUp
    call = fixture.GuideTests.call
    checkout = fixture.GuideTests.checkout

    def test_offline_tool_commits_before_deferring(self):
        self.assertIn('evolis_ask', self.host.tools)
        self.call('evolis_run', workflow_name='demo')
        self.checkout('A', 'claim')
        with patch.object(_plugin, '_host_call_ids', return_value={'turn_id': 't', 'call_id': 'c'}):
            result = self.call('evolis_ask', task_name='A', reason='Select a target', mode='question',
                               questions=[{'question': 'Which?', 'kind': 'single_select', 'choices': ['one', 'two']}])
        self.assertEqual(result['outcome'], 'deferred_to_dashboard')
        self.assertTrue(result['interaction_id'])

    def test_native_post_and_middleware_return_durable_dashboard_answer(self):
        run = self.call('evolis_run', workflow_name='demo')['run_id']
        self.checkout('A', 'claim')
        store = RunStore(self.root)
        def fire(name, **kw):
            return [v for cb in self.host.hooks[name] if (v := cb(session_id=self.session, **kw)) is not None]
        def normalize(rows):
            return [dict(q, qid='q0', choices_offered=q.get('choices'), multi_select=False) for q in rows], None
        for outcome in ('timed_out', 'cancelled', 'submitted'):
            tool = dict(tool_name='clarify', turn_id='turn', tool_call_id=outcome)
            def downstream():
                args = {'questions': [{'question': 'Which?', 'choices': ['first', 'second']}]}
                before = store.read(run)
                [modify] = fire('pre_tool_call', args=args, **tool)
                self.assertEqual(store.read(run), before)
                shown = modify['args']['questions'][0]
                fire('on_human_input_request', kind='clarify', request_id='native-id')
                snapshot = store.read(run)
                wait = snapshot['decisions'][-1]
                resolve_interaction(store, run, claim_id=wait['claim_id'], interaction_id=wait['interaction_id'],
                                    expected_revision=snapshot['revision'], source='evolis_dashboard', answers=['first'])
                fire('on_human_input_resolved', kind='clarify', request_id='native-id', outcome=outcome)
                late = json.dumps({'outcome': outcome, 'responses': [dict(question=shown['question'],
                    choices_offered=shown['choices'], status='answered', user_response='second')]})
                fire('post_tool_call', **tool, args=modify['args'], result=late, status='ok')
                return late
            with patch('evolis._plugin.ask.foreground', return_value=Mock()), patch.dict(sys.modules, {
                    'tools.clarify_tool': SimpleNamespace(_normalize_questions=normalize)}):
                result = self.host.middleware['tool_execution'](session_id=self.session, next_call=downstream, **tool)
            self.assertEqual(json.loads(result), dict(outcome='submitted', responses=[
                dict(question='Which?', choices_offered=['first', 'second'], status='answered', user_response='first')]))
            self.assertEqual(store.read(run)['decisions'][-1]['status'], 'superseded_in_place')

    def test_native_and_dashboard_share_canonical_question_labels(self):
        self.call('evolis_run', workflow_name='demo')
        self.checkout('A', 'claim')
        surface = Mock()

        def clarify(form, callback):
            [row] = form
            self.assertEqual(row['choices'], ['one', 'two'])
            self.assertTrue(row['question'].endswith(' Which?'))
            return json.dumps(dict(outcome='submitted', responses=[dict(
                question=row['question'], choices_offered=row['choices'], status='answered', user_response='two')]))

        with patch.object(_plugin, '_host_call_ids', return_value=dict(turn_id='turn', call_id='call')), \
                patch('evolis._plugin.ask.foreground', return_value=surface), \
                patch.dict(sys.modules, {'tools.clarify_tool': SimpleNamespace(clarify_tool=clarify)}):
            result = self.call('evolis_ask', task_name='A', reason='Select a target', mode='question',
                               questions=[dict(question='  Which?  ', kind='single_select', choices=[' one ', 'two '])])
        self.assertEqual(result, dict(outcome='submitted', responses=[dict(
            question='Which?', choices_offered=['one', 'two'], status='answered', user_response='two')]))

    def test_masked_input_never_enters_question_callback_or_receipt(self):
        from evolis import env_secrets
        run = self.call('evolis_run', workflow_name='demo')['run_id']
        self.checkout('A', 'claim')
        surface = Mock()
        surface.secret.return_value = 'private-fixture-canary'
        with patch.dict(os.environ, EVOLIS_SECRET_MASTER_KEY=base64.urlsafe_b64encode(os.urandom(32)).decode()), \
                patch.object(env_secrets, '_native_backend', return_value=None), \
                patch('evolis._plugin.ask.foreground', return_value=surface), \
                patch.object(_plugin, '_host_call_ids', return_value=dict(turn_id='turn', call_id='secret')):
            result = self.call('evolis_ask', task_name='A', reason='Authentication needed', mode='env_secret',
                               env_vars=[dict(name='GH_TOKEN')])
        self.assertEqual(result, dict(provided_keys=['GH_TOKEN'], injected=True))
        surface.callback.assert_not_called()
        self.assertNotIn('private-fixture-canary', json.dumps(RunStore(self.root).read(run)))
