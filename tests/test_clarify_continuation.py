from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from evolis import _plugin as plugin
from evolis.asset_install import AssetManager, CAPABILITIES
from evolis.checkout import BUILTIN_ACCEPTANCE, Checkout
from legacy_block_fixture import HistoricalClarify
from evolis.clarify import question_contract, result_decision, retry_form
from evolis.continuation import (Continuation, _candidate, _heat_approval_phase, _message,
                                 clarify_wake_offer, pending_clarify_wake)
from evolis.dashboard_wake import ATTEMPT, WakeRetry
from evolis.external_await import ExternalAwait
from evolis.run_events import read_observations, record_delivery
from evolis.session_binding import Caller, ControlDenied, SessionBinding, require_current_turn
from evolis.task_tools import dispatch_task_tool


class HeatApprovalContinuationTests(unittest.TestCase):
    def setUp(self):
        self.start_run()

    def start_run(self, **options):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        AssetManager(root).mutate('add', 'evolis-development')
        self.binding = SessionBinding(root)
        self.caller = Caller('heat-session', 'agent:main:local:dm:heat')
        workspace = {'worktree': str(root), 'repo_dir': str(root), 'base_sha': 'a' * 40}
        with (patch('evolis.run_store.create_workspace', return_value=workspace),
              patch('evolis.development_entry.development_selection',
                    return_value=('evolis-development', 'HuAzurestar/hermes-evolis', None, None))):
            self.run_id = self.binding.run(self.caller, {
                'workflow_name': 'evolis-development', 'release_branch': 'release-20261203000000-abc', **options,
            }, CAPABILITIES)['run_id']
        # Inject the already reviewed candidate boundary; no GitHub or Multica writes.
        self.commit({'kind': 'checkout', 'task_name': 'review', 'from': 'R', 'to': 'S'},
                    dict.fromkeys(('intake', 'prepare', 'develop', 'review'), 'S') | {'acceptance': 'P'})
        self.deliver = Mock(return_value=True)
        self.cont = Continuation(self.binding, self.deliver)

    def read(self):
        return self.binding.store.read(self.run_id)

    def commit(self, decision, states=None):
        return self.binding.store.commit(self.run_id, expected_revision=self.read()['revision'],
                                         task_states=states or {}, decision=decision)

    def advance_to_settle(self):
        self.cont.finish(self.caller, 'review-wake')
        token = self.deliver.call_args.args[0]
        context = self.cont.consume(self.caller, 'claim-wake', token)['context']
        self.assertIn('with evolis_checkout (action=claim)', context)
        self.assertIn('Call evolis_development_handoff now', context)
        self.assertTrue(Checkout(self.binding, BUILTIN_ACCEPTANCE).submit(
            self.caller, 'acceptance', 'claim')['accepted'])
        self.cont.finish(self.caller, 'claim-wake', user_message=token)

    def test_review_wake_then_settle_explicitly_requests_approval_and_records_stall(self):
        self.advance_to_settle()
        for turn in ('settle-one', 'settle-two'):
            token = self.deliver.call_args.args[0]
            context = self.cont.consume(self.caller, turn, token)['context']
            self.assertIn('Call evolis_development_handoff now', context)
            self.assertIs(self.read()['execution_scope']['review_only'], False)
            self.assertIn('Once the reviewed candidate, required CI and evidence are ready', context)
            self.assertNotIn('already authorized', context)
            self.assertIn('execution_scope.review_only', context)
            self.assertIn('无须另行口头授权'.encode('unicode_escape').decode(), context)
            self.assertNotIn('call evolis_ask for "acceptance"', context)
            self.cont.finish(self.caller, turn, user_message=token)
        self.assertEqual(self.read()['decisions'][-1]['stalled_alert']['reason'], 'heat_approval_not_requested')

    def test_review_only_classifier_does_not_report_missing_approval(self):
        from evolis.task_tools import dispatch_task_tool

        self.start_run(review_only=True)
        snapshot = self.read()
        self.assertIs(snapshot['execution_scope']['review_only'], True)
        candidate, _ = _candidate(snapshot, self.caller)
        self.assertEqual(_heat_approval_phase(snapshot, candidate), 'review_only')
        self.cont.finish(self.caller, 'review-wake')
        token = self.deliver.call_args.args[0]
        context = self.cont.consume(self.caller, 'claim-wake', token)['context']
        self.assertIn('review-only disables approval', context)
        self.assertNotIn('Call evolis_development_handoff now', context)
        self.assertTrue(Checkout(self.binding, BUILTIN_ACCEPTANCE).submit(
            self.caller, 'acceptance', 'claim')['accepted'])
        with patch('evolis.task_tools.bound_worktree', return_value=Path(snapshot['workspace']['worktree'])):
            for args in ({}, {'request_approval': True}):
                result = dispatch_task_tool(self.binding, self.caller, 'acceptance',
                                            'evolis_development_handoff', args, turn_id='claim-wake')
                self.assertIn('Review only', result['error'])
        self.assertEqual(self.read()['task_states']['acceptance'], 'R')

    def test_relay_only_when_missing_and_ignore_old_claim(self):
        self.advance_to_settle()
        snapshot = self.read()
        candidate, _ = _candidate(snapshot, self.caller)
        scope = {k: candidate[k] for k in ('task_name', 'claim_id', 'binding_id')}
        result = dict(scope, kind='interaction_result', development_declined='declined')
        self.commit(dict(result, claim_id='old-claim'))
        self.commit(dict(scope, kind='task_tool_finished', status='ok',
                         tool_name='evolis_development_handoff', result={'ready': True}))
        self.assertEqual(_heat_approval_phase(self.read(), candidate), 'form_missing')
        self.commit(result)
        self.assertEqual(_heat_approval_phase(self.read(), candidate), 'decided')

    def test_resolved_nonapproval_forms_do_not_hide_missing_heat_approval(self):
        self.advance_to_settle()
        candidate, _ = _candidate(self.read(), self.caller)
        scope = {k: candidate[k] for k in ('task_name', 'claim_id', 'binding_id')}
        for family in ('interaction', 'clarify'):
            with self.subTest(family=family):
                self.commit(dict(scope, kind=family + '_wait', **{'from': 'R', 'to': 'B'}))
                self.commit(dict(scope, kind=family + '_result', **{'from': 'B', 'to': 'R'}))
                self.assertEqual(_heat_approval_phase(self.read(), candidate), 'handoff_missing')
        self.commit(dict(scope, kind='interaction_wait', development_approval_call='handoff'))
        self.assertEqual(_heat_approval_phase(self.read(), candidate), 'existing_wait')

    def test_legacy_handoff_without_stop_revision_matches_after_resume(self):
        self.advance_to_settle()
        candidate, _ = _candidate(self.read(), self.caller)
        candidate['stop_revision'] = 17
        scope = {k: candidate[k] for k in ('task_name', 'claim_id', 'binding_id')}
        receipt = dict(scope, kind='task_tool_finished', status='ok',
                       tool_name='evolis_development_handoff', result={'ready': True})
        self.commit(dict(receipt, dashboard_approval=True, stop_revision=12))
        self.commit(dict(scope, kind='interaction_wait', stop_revision=12, development_approval_call='old'))
        self.assertEqual(_heat_approval_phase(self.read(), candidate), 'handoff_missing')
        self.commit(dict(receipt, late_after_stop=True))
        self.assertEqual(_heat_approval_phase(self.read(), candidate), 'handoff_missing')
        self.commit(receipt)
        self.assertEqual(_heat_approval_phase(self.read(), candidate), 'form_missing')


class ClarifyContinuationTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = root = Path(tmp.name).resolve()
        AssetManager(root).mutate('add', 'math-paper')
        self.binding = SessionBinding(root)
        self.store = self.binding.store
        self.caller = Caller('original-session', 'agent:main:local:dm:original')
        workspace = {'worktree': str(root), 'repo_dir': str(root), 'base_sha': 'a' * 40}
        with patch('evolis.run_store.create_workspace', return_value=workspace):
            self.run_id = self.binding.run(self.caller, {'workflow_name': 'math-paper'}, CAPABILITIES)['run_id']
        self.assertTrue(Checkout(self.binding, BUILTIN_ACCEPTANCE).submit(self.caller, 'intake', 'claim')['accepted'])
        self.deliver = Mock(return_value=True)
        self.cont = Continuation(self.binding, self.deliver)

    def read(self):
        return self.store.read(self.run_id)

    def observed(self):
        return read_observations(self.store, self.read())

    def form_result(self, origin='original-turn'):
        clarify = HistoricalClarify(self.binding)
        questions = [{'qid': 'q0', 'question': 'Choose input', 'choices_offered': None, 'multi_select': False}]
        clarify.register(self.caller, origin, 'form-call', 'form-request', clarify.capture(self.caller, origin),
                         question_contract(questions), retry_form(questions))
        snapshot = self.read()
        wait = snapshot['decisions'][-1]
        facts = {k: wait[k] for k in ('task_name', 'binding_id', 'claim_id', 'stop_revision', 'turn_id', 'call_id')}
        result, states = result_decision(wait, facts, 'sufficient', [{'user_response': 'private answer'}])
        return snapshot, dict(result, source='evolis_dashboard'), states

    def publish(self, *, origin='original-turn', **fields):
        snapshot, result, states = self.form_result(origin)
        result.update(fields)
        offer = clarify_wake_offer(snapshot, result)
        assert offer is not None
        self.store.commit(self.run_id, expected_revision=snapshot['revision'], task_states=states,
                          decision=result, followup=offer)
        return _message(offer['delivery_id'])

    def test_dashboard_wake_delivers_structured_receipt(self):
        receipt = {'responses': [{'question': 'Choose input', 'choices_offered': None,
                                  'status': 'answered', 'user_response': 'private answer'}]}
        message = self.publish(kind='interaction_result', interaction_id='interaction', interaction_result=receipt)
        import json
        self.assertIn(json.dumps(receipt), self.cont.consume(self.caller, 'wake', message)['context'])

    def test_legacy_answer_fallback_is_private_and_never_replaces_an_approval(self):
        from evolis.query import _decisions
        for index, (legacy, extra, visible) in enumerate((
                (['private legacy answer'], {}, True),
                ({'responses': [{'user_response': 'private legacy answer'}]}, {}, True),
                (['private legacy answer'], {'development_approval': 'call'}, False),
                (['private legacy answer'], {'interaction_result': {'provided_keys': ['KEY'], 'injected': True}}, False))):
            message = self.publish(origin=str(index), dashboard_response=legacy, **extra)
            self.assertEqual('private legacy answer' in self.cont.consume(self.caller, 'wake', message)['context'], visible)
            self.assertNotIn('private legacy answer', str(_decisions(self.read())))
            self.assertNotIn('provided_keys', str(_decisions(self.read())))

    def test_current_session_later_turn_one_receipt_no_form_and_resumes_running(self):
        message = self.publish(development_declined='private-approval-receipt')
        before = self.read()
        self.cont.finish(self.caller, 'original-turn')
        self.deliver.assert_not_called()
        for caller, turn in ((self.caller, 'original-turn'), (self.caller, 'ask:side_question'),
                             (Caller('other-session', self.caller.session_key), 'later'),
                             (Caller(self.caller.session_id, 'wrong-route'), 'later')):
            with self.subTest(caller=caller, turn=turn):
                self.assertEqual(self.cont.consume(caller, turn, message)['action'], 'block')
        self.assertNotIn('action', self.cont.consume(self.caller, 'later', 'quoted: ' + message))
        guidance = self.cont.consume(self.caller, 'later', message)['context']
        self.assertIn('declined approval', guidance)
        self.assertIn('Do not reopen or resubmit', guidance)
        self.assertNotIn('private answer', guidance)
        self.assertNotIn('private-approval-receipt', guidance)
        self.assertEqual(self.cont.consume(self.caller, 'replay', message)['action'], 'block')
        self.cont.finish(self.caller, 'later', user_message=message)
        self.deliver.assert_called_once()
        after = self.read()
        self.assertEqual(after['decisions'][:-1], before['decisions'])
        self.assertEqual(after['task_states'], before['task_states'])
        self.assertEqual(after['decisions'][-1]['motion']['consecutive_idle_turns'], 0)
        self.assertEqual([(e['kind'], e['turn_id']) for e in self.observed()],
                         [('delivery_consumed', 'later'), ('delivery_accepted', 'later')])

    def test_queue_lost_at_session_exit_is_replaced_after_reconnect(self):
        self.cont.finish(self.caller, 'start', user_message='Start')
        stale = self.deliver.call_args.args[0]
        self.binding.finalize_session(self.caller.session_id, reason='exit')
        self.binding.run(self.caller, {'run_id': self.run_id}, CAPABILITIES)
        self.assertEqual(self.cont.consume(self.caller, 'stale', stale)['action'], 'block')
        self.cont.finish(self.caller, 'reconnected', user_message='Continue')
        self.assertEqual(self.deliver.call_count, 2)
        self.assertIn('accepted continuation', self.cont.consume(
            self.caller, 'resumed', self.deliver.call_args.args[0])['context'])

    def test_unconsumed_queue_can_be_replaced_after_human_unblocks_same_claim(self):
        self.cont.finish(self.caller, 'start', user_message='Start')
        stale = self.deliver.call_args.args[0]
        snapshot, result, states = self.form_result()

        self.assertEqual(self.cont.consume(self.caller, 'while-blocked', stale)['action'], 'block')
        self.store.commit(self.run_id, expected_revision=snapshot['revision'], task_states=states,
                          decision=dict(result, source='hermes'))
        self.assertEqual(self.read()['task_states']['intake'], 'R')
        self.assertEqual(self.cont.consume(self.caller, 'stale', stale)['action'], 'block')
        self.cont.finish(self.caller, 'human', user_message='Here is the answer')
        self.assertEqual(self.deliver.call_count, 2)
        self.assertIn('accepted continuation', self.cont.consume(
            self.caller, 'resumed', self.deliver.call_args.args[0])['context'])

    def test_consumed_clarify_can_bridge_pending_successor(self):
        message = self.publish()
        self.assertIn('context', self.cont.consume(self.caller, 'wake', message))
        result = Checkout(self.binding, BUILTIN_ACCEPTANCE).submit(
            self.caller, 'intake', 'success', metadata={'work_content': 'fixture'})
        self.assertTrue(result['accepted'], result)
        self.cont.finish(self.caller, 'wake', user_message=message)
        offer = self.read()['decisions'][-1]
        self.assertEqual(offer['candidate']['action'], 'claim')
        self.assertNotEqual(offer['task_name'], 'intake')
        self.assertEqual(self.read()['task_states'][offer['task_name']], 'P')

    def test_candidate_refuses_locked_dependency_even_in_invalid_future_snapshot(self):
        snapshot = self.read()
        intake = snapshot['definition']['tasks'][0]
        successor = next(node for node in snapshot['definition']['tasks']
                         if intake['id'] in node['rely'])
        snapshot['task_states'][intake['id']] = 'C'
        snapshot['task_states'][successor['id']] = 'P'
        self.assertEqual(_candidate(snapshot, self.caller), (None, None))
        with self.assertRaisesRegex(ValueError, 'conflicts with its dependencies'):
            self.store.commit(self.run_id, expected_revision=snapshot['revision'],
                              task_states={successor['id']: 'P'}, decision={'kind': 'invalid_fixture'})

    def test_consumed_external_wakes_bridge_the_successor_in_math_paper(self):
        for index, action in enumerate(('external_review', 'external_role', 'child_result')):
            with self.subTest(action=action):
                if index:
                    # Separate Run, caller and local Profile for each external path.
                    self.setUp()
                before = self.read()
                candidate, _ = _candidate(before, self.caller)
                offer = {'delivery_id': f'{index + 1:032x}', 'candidate': dict(candidate, action=action)}
                self.assertTrue(record_delivery(self.store, before, offer, 'delivery_consumed', 'external-wake'))
                result = Checkout(self.binding, BUILTIN_ACCEPTANCE).submit(
                    self.caller, 'intake', 'success', metadata={'work_content': 'fixture'})
                self.assertTrue(result['accepted'], result)
                self.cont.finish(self.caller, 'external-wake', user_message=_message(offer['delivery_id']))
                self.deliver.assert_called_once()
                bridge = self.read()['decisions'][-1]
                self.assertEqual(bridge['candidate']['action'], 'claim')
                self.assertEqual(self.read()['task_states'][bridge['task_name']], 'P')

    def test_real_worktree_edits_and_commit_reset_continuation_idle(self):
        def git(*args):
            subprocess.run(['git', '-C', str(self.root), *args], check=True, capture_output=True)

        git('init', '-q')
        git('config', 'user.name', 'Fixture')
        git('config', 'user.email', 'fixture@example.test')
        (self.root / '.git/info/exclude').write_text('*\n!tracked.txt\n', encoding='utf-8')
        tracked = self.root / 'tracked.txt'
        tracked.write_text('baseline', encoding='utf-8')
        git('add', 'tracked.txt')
        git('commit', '-m', 'baseline')
        self.cont.finish(self.caller, 'manual', user_message='Proceed')

        def consume(turn):
            message = self.deliver.call_args.args[0]
            self.assertIn('context', self.cont.consume(self.caller, turn, message))
            return message

        def finish(turn, message, expected):
            self.cont.finish(self.caller, turn, user_message=message)
            self.assertEqual(self.read()['decisions'][-1]['motion']['consecutive_idle_turns'], expected)

        finish('idle-1', consume('idle-1'), 1)
        token = consume('first-edit')
        tracked.write_text('first edit', encoding='utf-8')
        finish('first-edit', token, 0)
        finish('idle-2', consume('idle-2'), 1)
        token = consume('second-edit')
        tracked.write_text('second edit to the same dirty path', encoding='utf-8')
        finish('second-edit', token, 0)
        finish('idle-3', consume('idle-3'), 1)
        token = consume('commit')
        git('add', 'tracked.txt')
        git('commit', '-m', 'commit edit')
        finish('commit', token, 0)

    def test_failed_task_tool_keeps_stall_until_checkout_moves_claim(self):
        def fail(turn):
            with patch('evolis.task_tools.bound_worktree', return_value=self.root), patch(
                    'evolis.task_tools.execute_multica', side_effect=RuntimeError('fixture failure')):
                result = dispatch_task_tool(self.binding, self.caller, 'intake',
                                            'evolis_multica_issue_details', {}, turn_id=turn)
            self.assertIn('error', result)
            self.assertEqual(self.read()['decisions'][-1]['error_kind'], 'tool_exec_error')

        fail('manual')  # A failure before the first automatic wake is also part of the streak.
        self.cont.finish(self.caller, 'manual', user_message='Start')
        for turn in ('idle-1', 'idle-2'):
            token = self.deliver.call_args.args[0]
            self.assertIn('context', self.cont.consume(self.caller, turn, token))
            self.cont.finish(self.caller, turn, user_message=token)
        self.assertEqual(self.read()['decisions'][-1]['kind'], 'stalled_alert')

        fail('retry')
        failed = self.read()
        self.cont.finish(self.caller, 'retry', user_message='Retry')
        self.assertEqual(self.read(), failed)
        self.assertEqual(self.deliver.call_count, 2)

        result = Checkout(self.binding, BUILTIN_ACCEPTANCE).submit(
            self.caller, 'intake', 'success', metadata={'work_content': 'fixture'})
        self.assertTrue(result['accepted'], result)
        self.cont.finish(self.caller, 'checkout', user_message='Use direct scope')
        self.assertEqual(self.deliver.call_count, 3)
        self.assertEqual(self.read()['decisions'][-1]['candidate']['action'], 'claim')
        self.assertEqual(self.read()['task_states']['plan'], 'P')

    def test_panel_closes_scheduled_attempt_on_supersession_staleness_and_rejection(self):
        from evolis.dashboard_wake import wake_panel
        for end, label in [('superseded_in_place', '已由原会话原地接管'), ('stale', '已失效'), ('rejected', '已拒收')]:
            with self.subTest(end=end):
                message = self.publish(origin=end)
                offer = self.read()['decisions'][-1]
                def commit(**row):
                    self.store.commit(self.run_id, expected_revision=self.read()['revision'], task_states={}, decision=row)
                commit(kind=ATTEMPT, delivery_id=offer['delivery_id'], attempt_id='attempt', channel='native',
                       task_name='intake', status='scheduled')
                def panel():
                    return wake_panel(self.store, self.read(), 'demo', None)
                self.assertIn('等待会话确认', panel())
                if end == 'superseded_in_place':
                    commit(kind='interaction_wake', delivery_id=offer['delivery_id'], status=end, task_name='intake')
                else:
                    self.store.set_execution(self.run_id, allowed=False)
                    self.store.set_execution(self.run_id, allowed=True)
                if end == 'rejected':
                    self.assertEqual(self.cont.consume(self.caller, 'later', message)['action'], 'block')
                self.assertIn(label, panel())
                self.assertNotIn('等待会话确认', panel())
                self.assertNotIn(offer['delivery_id'], panel())

    def test_stop_fences_pending_and_consumed_turns(self):
        stale = self.publish()
        self.store.set_execution(self.run_id, allowed=False)
        self.store.set_execution(self.run_id, allowed=True)
        self.assertIsNone(pending_clarify_wake(self.read(), self.observed()))
        self.assertEqual(self.cont.consume(self.caller, 'stale', stale)['action'], 'block')
        self.assertEqual([e['kind'] for e in self.observed()], ['delivery_rejected'])
        fresh = self.publish(origin='second')
        self.assertIn('context', self.cont.consume(self.caller, 'fresh', fresh))
        require_current_turn(self.store, self.read(), 'fresh')
        self.store.set_execution(self.run_id, allowed=False)
        self.store.set_execution(self.run_id, allowed=True)
        with self.assertRaises(ControlDenied):
            require_current_turn(self.store, self.read(), 'fresh')

    def test_new_wait_and_result_supersede_original_intent(self):
        first = self.publish()
        second = self.publish(origin='second')
        self.assertEqual(self.cont.consume(self.caller, 'old', first)['action'], 'block')
        self.assertIn('context', self.cont.consume(self.caller, 'new', second))
        self.assertIsNone(pending_clarify_wake(self.read(), self.observed()))

    def test_offer_without_matching_dashboard_result_is_not_pending(self):
        snapshot, result, states = self.form_result()
        offer = clarify_wake_offer(snapshot, result)
        assert offer is not None
        self.store.commit(self.run_id, expected_revision=snapshot['revision'], task_states=states,
                          decision=dict(result, source='native'), followup=offer)
        self.assertIsNone(pending_clarify_wake(self.read(), self.observed()))
        self.assertEqual(self.cont.consume(self.caller, 'wake', _message(offer['delivery_id']))['action'], 'block')

    def test_same_token_concurrent_callbacks_admit_only_one(self):
        message = self.publish()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda i: self.cont.consume(self.caller, f'wake-{i}', message), range(2)))
        self.assertEqual(sum('context' in value for value in results), 1)
        self.assertEqual([obs['kind'] for obs in self.observed()], ['delivery_consumed'])

    def test_detached_consumption_restores_only_original_local_session(self):
        original = Caller(self.caller.session_id, 'agent:evolis:local:dm:original')
        self.binding.run(original, {'run_id': self.run_id}, CAPABILITIES)
        self.caller = original
        _, result, states = self.form_result()
        self.assertEqual(self.read()['task_states']['intake'], 'B')
        self.binding.finalize_session(self.caller.session_id, reason='ws_orphan_reap')
        detached = self.read()
        result['development_approval'] = 'private-approval-receipt'
        offer = clarify_wake_offer(detached, result)
        assert offer is not None
        self.store.commit(self.run_id, expected_revision=detached['revision'], task_states=states,
                          decision=result, followup=offer)
        self.assertEqual(self.read()['task_states']['intake'], 'R')
        message = _message(offer['delivery_id'])
        for caller in (Caller('other-session', self.caller.session_key),
                       Caller(self.caller.session_id, 'agent:main:local:dm:other'),
                       Caller(self.caller.session_id, 'agent:main:telegram:dm:other')):
            self.assertEqual(self.cont.consume(caller, 'wake', message)['action'], 'block')
        resumed = Caller(self.caller.session_id, 'agent:evolis:local:dm:resumed')

        def resume(root, session_id, token):
            self.assertEqual((root, session_id, token), (self.root, self.caller.session_id, message))
            result = self.cont.consume(resumed, 'wake', token)
            self.assertIn('exact candidate', result['context'])
            return {'status': 'scheduled', 'reason': 'cli_zero_exit'}

        native = Mock()
        retry = WakeRetry(self.binding, pending=pending_clarify_wake, deliver=native, available=lambda: True,
                          resume=resume)
        outcome = retry.retry(self.run_id, expected_revision=self.read()['revision'])
        self.assertEqual(outcome, {'status': 'consumed', 'channel': 'cli_resume', 'reason': None})
        native.assert_not_called()
        control = self.read()['control']
        self.assertEqual(control['binding']['session_key'], resumed.session_key)
        self.assertNotIn('session_ended', control)

    def test_plugin_supervisor_uses_consent_and_original_route_then_stops_on_unload(self):
        message = self.publish()
        hooks = {}
        consent = Mock(return_value=False)
        host = SimpleNamespace(inject_message=self.deliver, _gateway_injection_allowed=consent,
                               _manager=SimpleNamespace(has_tui_message_injector=True), on_unload=Mock(),
                               register_hook=lambda name, callback: hooks.setdefault(name, callback),
                               register_tool=Mock(), register_system_prompt_section=Mock(), register_middleware=Mock(),
                               get_config=lambda _: None)
        modules = {'hermes_constants': SimpleNamespace(get_hermes_home=lambda: self.root)}
        with patch.dict(sys.modules, modules), patch.object(ExternalAwait, 'supervise', autospec=True) as supervise:
            plugin._register_run_tools(host)
        supervisor, = supervise.call_args.args
        supervisor.sweep()
        self.deliver.assert_not_called()
        consent.return_value = True
        supervisor.sweep()
        self.deliver.assert_called_once_with(message, session_key=self.caller.session_key)
        self.assertEqual(self.read()['decisions'][-1]['kind'], ATTEMPT)
        with patch.object(plugin, '_host_caller', return_value=(self.caller.session_id, self.caller.session_key)):
            guidance = hooks['pre_llm_call'](session_id=self.caller.session_id, turn_id='plugin-wake', user_message=message)
        self.assertIn('resolved the original Clarify wait', guidance['context'])
        supervisor.sweep()
        self.deliver.assert_called_once()
        self.publish(origin='later-form')
        unload, = host.on_unload.call_args.args
        unload()
        supervisor.sweep()
        self.deliver.assert_called_once()
