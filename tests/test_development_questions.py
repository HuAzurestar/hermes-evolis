"""Replay development questions against real claims, without a live host or remote writes."""

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from types import SimpleNamespace
from typing import cast
from unittest import TestCase
from unittest.mock import Mock, patch

import test_continuation_host_signals as signals

from evolis.core.assets.asset_install import CAPABILITIES, AssetManager
from evolis.core.checkout import BUILTIN_ACCEPTANCE, Checkout
from evolis.core.continuation import Continuation, pending_clarify_wake
from evolis.core.continuation_alerts import stalled_receipt
from evolis.core.continuation_recovery import ApprovalSnapshot
from evolis.core.interaction import StaleInteraction, begin_interaction, resolve_interaction
from evolis.core.query import Queries
from evolis.core.run_events import read_observations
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

    def block(self, outcome, digest):
        state = cast(ApprovalSnapshot, self.read())
        scope = self.cont.recovery.approval_scope(state, self.caller)
        if scope is None:
            self.fail('No active approval scope')
        self.assertTrue(self.cont.recovery.approval_block(
            state, self.caller, ('guard', 'call'), (outcome, digest), scope=scope))

    def consume_once(self, answered):
        offer = pending_clarify_wake(answered, ())
        if offer is None:
            self.fail('Expected one Dashboard wake')
        message = f"[Evolis continuation:{offer['delivery_id']}]"
        self.assertIn('context', self.cont.consume(self.caller, 'resume', message) or {})
        self.assertNotIn('context', self.cont.consume(self.caller, 'repeat', message) or {})
        events = read_observations(self.store, self.read())
        self.assertIsNone(pending_clarify_wake(self.read(), events))
        self.assertEqual([e['turn_id'] for e in events if e['kind'] == 'delivery_consumed'
                          and e['delivery_id'] == offer['delivery_id']], ['resume'])

    def test_concurrent_answers_have_one_winner_and_no_duplicate(self):
        self.start('review')
        state = self.ask()
        barrier = Barrier(2)

        def submit(answer):
            barrier.wait(timeout=5)
            try:
                resolve_interaction(self.store, self.run_id, expected_revision=state['revision'],
                                    claim_id=self.claim, interaction_id=state['decisions'][-1]['interaction_id'],
                                    source='evolis_dashboard', answers=[answer])
            except StaleInteraction:
                return False
            return True

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(submit, ('Local', 'Remote')), [True, False])
        answered = self.read()
        self.assertEqual([d['kind'] for d in answered['decisions'][state['revision']:]],
                         ['interaction_result', 'continuation_offer'])
        self.consume_once(answered)
        with self.assertRaisesRegex(StaleInteraction, 'already answered'):
            self.ask()
        self.assertEqual(self.read(), answered)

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
        self.block('timeout', 'c' * 64)
        waiting = self.ask()
        self.assertEqual(waiting['task_states']['review'], 'B')
        self.assertNotEqual(answered['decisions'][-1]['interaction_id'], waiting['decisions'][-1]['interaction_id'])
        self.assertNotIn('development_approval_call', waiting['decisions'][-1])

    def test_hermes_idle_clear_is_not_a_new_decision(self):
        self.start('develop')
        before = self.read()
        scope = dict(task_name=self.task, claim_id=self.claim, binding_id=before['control']['binding']['binding_id'],
                     stop_revision=before['control'].get('stop_revision'))
        self.store.commit(self.run_id, expected_revision=before['revision'], task_states={},
                          decision=dict(scope, kind='stalled_alert', stalled_alert={'consecutive_idle_turns': 2}))
        answered = self.answer('hermes')
        self.assertEqual(answered['decisions'][-1]['kind'], 'stalled_alert_cleared')
        with self.assertRaisesRegex(StaleInteraction, 'already answered'):
            self.ask()
        self.assertEqual(self.read(), answered)

    def test_dashboard_answer_after_session_end_cannot_resurrect_a_guard(self):
        self.start('review')
        self.block('timeout', 'a' * 64)
        revision = self.read()['revision']
        wait = self.ask()['decisions'][-1]
        self.binding.finalize_session('original', reason='ws_orphan_reap')
        self.assertEqual(self.read()['decisions'][-1]['kind'], 'session_ended')
        answered = resolve_interaction(self.store, self.run_id, expected_revision=self.read()['revision'],
                                       claim_id=self.claim, interaction_id=wait['interaction_id'],
                                       source='evolis_dashboard', answers=['Local'])
        self.assertEqual(answered['decisions'][-1]['kind'], 'continuation_offer')
        self.assertNotIn('host_approval_wait_retained', answered['decisions'][-2])
        self.binding.run(self.caller, {'run_id': self.run_id}, CAPABILITIES)
        rows = self.read()['decisions']
        self.assertEqual(rows[-1]['kind'], 'route_refresh')
        self.assertNotIn('stalled_alert', Queries(self.root).run_show(self.run_id))
        # Also defend reads of a pre-fix journal, without changing the store.
        rows[-3]['host_approval_wait_retained'] = {'original_approval_revision': revision}
        self.assertIsNone(stalled_receipt(rows, self.task, wait))
        self.consume_once(self.read())
        with self.assertRaisesRegex(StaleInteraction, 'already answered'):
            self.ask()

    host = signals.HostSignalsTests.host
    capture_supervisor = signals.HostSignalsTests.capture_supervisor

    def native(self, host, surface, *, race=False):
        tool = dict(tool_name='clarify', session_id='original', turn_id='turn', tool_call_id='native')
        args = {'questions': [{'question': 'Local or remote?', 'choices': ['Local', 'Remote']}]}

        def normalize(rows):
            return [dict(q, qid='q0', choices_offered=q['choices'], multi_select=False) for q in rows], None

        def downstream():
            [action] = [v for cb in host.hooks['pre_tool_call'] if (v := cb(args=args, **tool)) is not None]
            if race:
                self.store.commit(self.run_id, expected_revision=self.read()['revision'], task_states={},
                                  decision={'kind': 'work_budget_sample'})
            if action['action'] == 'block':
                return json.dumps({'error': action['message']})
            if race:
                for callback in host.hooks['on_human_input_request']:
                    callback(session_id='original', kind='clarify', request_id='native-request')
            return json.dumps({'outcome': 'untracked'})

        route = ('original', 'agent:main:local:dm:original')
        with (patch('evolis._plugin._host_caller', return_value=route),
              patch('evolis._plugin.ask.foreground', return_value=surface),
              patch.dict(sys.modules, {'tools.clarify_tool': SimpleNamespace(_normalize_questions=normalize)})):
            return json.loads(host.middleware['tool_execution'](next_call=downstream, **tool))

    def test_native_duplicate_blocked_before_presentation_or_deferral(self):
        self.start('review')
        host, _ = self.host()
        waiting = self.native(host, None)
        self.assertEqual(waiting['outcome'], 'deferred_to_dashboard')
        answered = resolve_interaction(self.store, self.run_id, expected_revision=self.read()['revision'],
                                       claim_id=self.claim, interaction_id=waiting['interaction_id'],
                                       source='evolis_dashboard', answers=['Local'])
        for surface in (Mock(), None):
            with self.subTest(foreground=bool(surface)):
                self.assertIn('already answered', self.native(host, surface).get('error', ''))
                self.assertEqual(self.read(), answered)

    def test_native_revision_race_returns_error_not_an_untracked_answer(self):
        self.start('develop')
        host, _ = self.host()
        for surface in (None, Mock()):
            with self.subTest(foreground=bool(surface)):
                self.assertIn('revision changed', self.native(host, surface, race=True).get('error', ''))
                self.assertEqual(self.read()['task_states']['develop'], 'R')
                self.assertFalse(any(d['kind'] == 'interaction_wait' for d in self.read()['decisions']))

    def test_business_reply_does_not_release_host_hold_or_queue_retry(self):
        for task, source in (('develop', 'evolis_dashboard'), ('review', 'hermes')):
            for outcome in ('timeout', 'denied'):
                with self.subTest(task=task, source=source, outcome=outcome):
                    self.start(task)
                    self.block(outcome, 'a' * 64)
                    revision = self.read()['revision']
                    answered = self.answer(source)
                    self.assertEqual(answered['task_states'][task], 'R')
                    expected = ['interaction_wait', 'interaction_result']
                    if source == 'evolis_dashboard':
                        # The current protocol delivers the reply, not a retry of the held tool.
                        expected.append('continuation_offer')
                        self.consume_once(answered)
                    self.assertEqual([r['kind'] for r in answered['decisions'][revision:]], expected)
                    self.assertIsNone(pending_clarify_wake(answered, read_observations(self.store, answered)))
                    self.cont.finish(self.caller, 'after', user_message='I am here',
                                     approved_operations=((revision, 'b' * 64),))
                    self.deliver.assert_not_called()
                    alert = Queries(self.root).run_show(self.run_id)['stalled_alert']
                    self.assertEqual((alert['outcome'], alert['revision']), (outcome, revision))
                    self.assertNotIn('a' * 64, str(alert))
                    self.cont.finish(self.caller, 'fresh', approved_operations=((revision, 'a' * 64),))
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
                facts = dict(turn_id=choice, tool_call_id='guard', pattern_key='execute_code')
                self.fire(host, 'pre_tool_call', tool_name='execute_code', **facts)
                self.fire(host, 'pre_approval_request', **facts)
                self.fire(host, 'post_approval_response', choice=choice, **facts)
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
