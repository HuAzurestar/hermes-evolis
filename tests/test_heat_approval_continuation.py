from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from evolis.asset_install import AssetManager, CAPABILITIES
from evolis.checkout import BUILTIN_ACCEPTANCE, Checkout
from evolis.continuation import Continuation, _candidate, _heat_approval_phase
from evolis.session_binding import Caller, SessionBinding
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
            if turn == 'settle-two':
                self.assertIn('last automatic turn', context)
                self.assertIn('so the Task enters B', context)
                self.assertIn('or duplicate an existing approval request', context)
            self.cont.finish(self.caller, turn, user_message=token)
        self.assertEqual(self.read()['decisions'][-1]['stalled_alert']['reason'], 'heat_approval_not_requested')

    def test_review_only_classifier_does_not_report_missing_approval(self):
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
