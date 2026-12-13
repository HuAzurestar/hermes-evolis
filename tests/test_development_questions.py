"""Replay development questions against real claims, without a live host or remote writes."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import test_continuation_host_signals as signals

from evolis.core.assets.asset_install import CAPABILITIES, AssetManager
from evolis.core.checkout import BUILTIN_ACCEPTANCE, Checkout
from evolis.core.continuation import Continuation, pending_clarify_wake
from evolis.core.interaction import StaleInteraction, begin_interaction, resolve_interaction
from evolis.core.query import Queries
from evolis.core.session_binding import Caller, SessionBinding
from evolis.surfaces.dashboard.dashboard_runs import RunViews
from evolis.surfaces.dashboard_api import reads


class DevelopmentQuestions(TestCase):
    def start(self, task):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        AssetManager(self.root).mutate('add', 'evolis-development')
        self.binding = SessionBinding(self.root)
        self.caller = Caller('original', 'agent:main:local:dm:original')
        workspace = {'worktree': str(self.root), 'repo_dir': str(self.root), 'base_sha': 'a' * 40}
        with (patch('evolis.run_store.create_workspace', return_value=workspace),
              patch('evolis.development_entry.development_selection',
                    return_value=('evolis-development', 'HuAzurestar/hermes-evolis', None, None))):
            options = dict(workflow_name='evolis-development', release_branch='release-20261203000000-abc')
            self.run_id = self.binding.run(self.caller, options, CAPABILITIES)['run_id']
        self.task = task
        self.store = self.binding.store
        prior = ['intake', 'prepare'] if task == 'develop' else ['intake', 'prepare', 'develop']
        self.store.commit(self.run_id, expected_revision=self.read()['revision'], task_states=dict.fromkeys(prior, 'S')
                          | {task: 'P'}, decision=dict(kind='checkout', task_name=prior[-1], to='S'))
        result = Checkout(self.binding, BUILTIN_ACCEPTANCE).submit(self.caller, task, 'claim')
        self.assertTrue(result['accepted'])
        self.claim = result['receipt']['claim_id']
        self.deliver = Mock(return_value=True)
        self.cont = Continuation(self.binding, self.deliver)
        return result['current']['guide']

    def read(self):
        return self.store.read(self.run_id)

    def ask(self, reason='Scope missing'):
        return begin_interaction(self.store, self.run_id, expected_revision=self.read()['revision'],
                                 task_name=self.task, claim_id=self.claim, turn_id='question',
                                 call_id='ask-' + str(self.read()['revision']),
                                 mode='question', reason=reason, questions=[dict(question='Local or remote?',
                                 kind='single_select', choices=['Local', 'Remote'])])

    def answer(self, source):
        wait = self.ask()['decisions'][-1]
        return resolve_interaction(self.store, self.run_id, expected_revision=self.read()['revision'],
                                   claim_id=self.claim, interaction_id=wait['interaction_id'],
                                   source=source, answers=['Local'])

    def test_normal_scope_continues_without_an_input_request(self):
        for task in ('develop', 'review'):
            with self.subTest(task=task):
                self.start(task)
                self.cont.finish(self.caller, 'first', user_message='Proceed within scope')
                self.deliver.assert_called_once()
                self.assertFalse(any(row['kind'] == 'interaction_wait' for row in self.read()['decisions']))

    def test_guides_separate_host_from_business_scope(self):
        for task in ('develop', 'review'):
            with self.subTest(task=task):
                guide = self.start(task)
                self.assertIn('不询问是否在场', guide)
                self.assertIn('仅本地', guide)
                self.assertIn('不自动重提', guide)

    def test_answered_form_cannot_be_reopened_by_the_wake(self):
        for task in ('develop', 'review'):
            for source in ('evolis_dashboard', 'hermes'):
                with self.subTest(task=task, source=source):
                    self.start(task)
                    answered = self.answer(source)
                    self.assertEqual(bool(pending_clarify_wake(answered, ())), source == 'evolis_dashboard')
                    with self.assertRaisesRegex(StaleInteraction, 'already answered'):
                        self.ask()
                    self.assertEqual(self.read(), answered)
                    self.assertEqual(self.ask('New candidate and changed scope')['task_states'][task], 'B')

    def test_new_host_fact_allows_a_real_decision_without_inheriting_the_old_one(self):
        self.start('review')
        answered = self.answer('hermes')
        self.cont.recovery.approval_block(answered, self.caller, 'guard', ('timeout', 'c' * 64))
        waiting = self.ask()
        self.assertEqual(waiting['task_states']['review'], 'B')
        self.assertNotEqual(answered['decisions'][-1]['interaction_id'], waiting['decisions'][-1]['interaction_id'])
        self.assertNotIn('development_approval_call', waiting['decisions'][-1])

    def test_business_reply_does_not_release_host_hold_or_queue_retry(self):
        for task, source in (('develop', 'evolis_dashboard'), ('review', 'hermes')):
            for outcome in ('timeout', 'denied'):
                with self.subTest(task=task, source=source, outcome=outcome):
                    self.start(task)
                    self.cont.recovery.approval_block(self.read(), self.caller, 'guard', (outcome, 'a' * 64))
                    revision = self.read()['revision']
                    answered = self.answer(source)
                    self.assertEqual(answered['task_states'][task], 'R')
                    self.assertEqual([r['kind'] for r in answered['decisions'][revision:]],
                                     ['interaction_wait', 'interaction_result'])
                    self.assertIsNone(pending_clarify_wake(answered, ()))
                    self.cont.finish(self.caller, 'after', user_message='I am here', approved_operations=('b' * 64,))
                    self.deliver.assert_not_called()
                    alert = Queries(self.root).run_show(self.run_id)['stalled_alert']
                    self.assertEqual((alert['outcome'], alert['revision']), (outcome, revision))
                    self.assertNotIn('a' * 64, str(alert))
                    self.cont.finish(self.caller, 'fresh', approved_operations=('a' * 64,))
                    self.deliver.assert_called_once()
                    self.assertNotIn('stalled_alert', Queries(self.root).run_show(self.run_id))


class GuardClassification(TestCase):
    root: Path
    setUp = signals.HostSignalsTests.setUp
    host = signals.HostSignalsTests.host
    capture_supervisor = signals.HostSignalsTests.capture_supervisor
    start_continuation = signals.HostSignalsTests.start_continuation
    fire = signals.HostSignalsTests.fire

    def test_exit_one_is_not_an_approval_outcome(self):
        host, _ = self.host()
        read = self.start_continuation(host)
        before = read()
        result = {'exit_code': 1, 'output': 'BLOCKED: Command timed out without user response.'}
        self.fire(host, 'post_tool_call', turn_id='exit', tool_call_id='test', tool_name='terminal',
                  status='error', result=result)
        self.assertEqual(read(), before)

    def test_native_hook_is_correlated_and_only_a_timeout_projects_as_timeout(self):
        host, _ = self.host()
        read = self.start_continuation(host)
        views = RunViews(self.root, profile='dev')
        cases = [('timeout', 'timeout', 'host_approval_timeout'), ('deny', 'denied', None),
                 ('cancelled', 'cancelled', None), ('interrupted', 'interrupted', None)]
        for choice, expected, cause in cases:
            with self.subTest(choice=choice):
                self.fire(host, 'post_approval_response', turn_id=choice, tool_call_id='guard', choice=choice)
                self.fire(host, 'post_tool_call', turn_id=choice, tool_call_id='guard', tool_name='execute_code',
                          status='error', args={'code': 'private fixture'}, result={'tool_calls_made': 0})
                snapshot = read()
                self.assertEqual(snapshot['decisions'][-1]['origin_turn_id'], choice)
                self.assertEqual(snapshot['decisions'][-1]['stalled_alert']['outcome'], expected)
                detail = reads.get_run(views, snapshot['run_id'], {})
                self.assertEqual((detail.activity, detail.wait_cause), ('awaiting_human', cause))
                self.assertNotIn('private fixture', str(snapshot))
                self.fire(host, 'post_llm_call', turn_id=choice, user_message='I am here')
                self.assertEqual(len(host.sent), 1)
