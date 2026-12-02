import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from evolis import math_workflow as math
from evolis.asset_install import AssetManager, CAPABILITIES
from evolis.checkout import BUILTIN_ACCEPTANCE, Checkout
from evolis.session_binding import Caller, SessionBinding
from evolis.workspace import WorkspaceError


class MathWorkflowTests(unittest.TestCase):
    def test_confirm_review_honors_frozen_credentials_for_both_decisions(self):
        ref = 'EVOLIS_GITHUB_TOKEN_FIXTURE'
        snapshot = {'definition': {'id': 'math-paper'},
                    'execution_scope': {'project_context': {'github_token_ref': ref}}}
        for state in ('approved', 'revision_required'):
            with self.subTest(state=state):
                verdict = {'decision_comment_id': str(uuid4()), 'state': state}
                with (patch.dict(os.environ, {'GH_TOKEN': 'ambient', ref: 'scoped'}, clear=True),
                      patch.object(math, '_current_receipt', return_value={**verdict, 'ready': state == 'approved'}),
                      patch.object(math, 'bound_worktree', return_value=Path('.')),
                      patch.object(math, '_verified_plan', return_value={'reviewer_id': 'fixture'}),
                      patch.object(math, '_current_pdf', side_effect=lambda *_: math.gh._gh(Path('.'), 'repos/fixture/paper')),
                      patch.object(math.paper, 'read_review', return_value=verdict),
                      patch.object(math.gh.subprocess, 'run', return_value=Mock(stdout=b'{}')) as run):
                    math.confirm_review(Path('.'), snapshot, 'review', 'claim', {'call_id': 'fixture'}, state)
                    self.assertEqual(run.call_args.kwargs['env']['GH_TOKEN'], 'scoped')
                    self.assertNotIn(ref, run.call_args.kwargs['env'])
                    del os.environ[ref]
                    run.reset_mock()
                    with self.assertRaisesRegex(WorkspaceError, 'credential reference is unavailable'):
                        math.confirm_review(Path('.'), snapshot, 'review', 'claim', {'call_id': 'fixture'}, state)
                    run.assert_not_called()

    def test_checkout_persists_revision_and_requires_a_fresh_review_claim(self):
        with TemporaryDirectory() as tmp:
            profile = Path(tmp).resolve()
            AssetManager(profile).mutate('add', 'math-paper')
            binding = SessionBinding(profile)
            caller = Caller('math-test', 'route')
            # The state-transition test uses real storage/Checkout but does not
            # dispatch provider calls or create a remote worktree.
            with patch('evolis.run_store.create_workspace', return_value={}):
                run_id = binding.run(caller, {'workflow_name': 'math-paper'}, CAPABILITIES)['run_id']
            store = binding.store
            initial = store.read(run_id)
            store.commit(run_id, expected_revision=initial['revision'],
                         task_states={'intake': 'S', 'plan': 'S', 'lean': 'S', 'writer': 'S',
                                      'pdf-builder': 'S', 'review': 'P'}, decision={'kind': 'fixture'})
            checkout = Checkout(binding, BUILTIN_ACCEPTANCE)
            self.assertTrue(checkout.submit(caller, 'review', 'claim')['accepted'])
            claimed = store.read(run_id)
            control = claimed['control']
            claim = control['claims']['review']['claim_id']
            bid = control['binding']['binding_id']
            store.commit(run_id, expected_revision=claimed['revision'], task_states={}, decision={
                'kind': 'task_tool_finished', 'task_name': 'review', 'tool_name': math.REVIEW,
                'status': 'ok', 'binding_id': bid, 'claim_id': claim, 'call_id': 'human-revision',
                'result': {'state': 'revision_required', 'restart_roles': ['writer', 'pdf-builder'],
                           'reason': 'Clarify notation.', 'identity': {'pr_number': 42}}})
            with patch.object(math, 'confirm_review') as confirm:
                self.assertTrue(checkout.submit(caller, 'review', 'revise', {'call_id': 'human-revision'})['accepted'])
            self.assertEqual(confirm.call_args.args[-1], 'revision_required')
            revised = store.read(run_id)
            self.assertEqual([revised['task_states'][k] for k in ('lean', 'writer', 'pdf-builder', 'review')],
                             ['S', 'P', 'C', 'C'])
            self.assertNotIn('review', revised['control']['claims'])
            self.assertEqual(revised['decisions'][-1]['metadata']['reason'], 'Clarify notation.')

    def test_bundled_asset_installs_in_disposable_profile(self):
        with TemporaryDirectory() as tmp:
            profile = Path(tmp).resolve()
            assets = AssetManager(profile)
            assets.mutate('add', 'math-paper')
            definition = assets._bundle('math-paper')
            nodes = [(node.id, list(node.rely)) for node in definition.tasks]
            stages = ['intake', 'plan', 'lean', 'writer', 'pdf-builder', 'review']
            self.assertEqual(nodes, [(s, stages[i-1:i] if i else []) for i, s in enumerate(stages)])
            self.assertTrue((profile / 'workflow' / 'math-paper.yaml').is_file())
            self.assertEqual(len(list((profile / 'task').glob('*.yaml'))), len(stages) + 1)
            self.assertTrue((profile / 'task' / 'math-paper-landing.yaml').is_file())

    def test_only_authenticated_current_revision_restarts_the_affected_roles(self):
        snapshot = {'definition': {'id': 'math-paper'}, 'control': {'binding': {'binding_id': 'owner'}},
                    'decisions': [{'kind': 'task_tool_finished', 'task_name': 'review', 'tool_name': math.REVIEW,
                                   'status': 'ok', 'binding_id': 'owner', 'claim_id': 'claim', 'call_id': 'receipt',
                                   'result': {'state': 'revision_required', 'restart_roles': ['writer', 'pdf-builder'],
                                              'reason': 'Rewrite paragraph.', 'identity': {'pr_number': 42}}}]}
        states, metadata = math.revision(snapshot, 'review', 'claim', {'call_id': 'receipt'})
        self.assertEqual(states, {'writer': 'P', 'pdf-builder': 'C', 'review': 'C'})
        self.assertEqual(metadata['identity'], {'pr_number': 42})
        for claim, receipt in [('old', 'receipt'), ('claim', 'unverified')]:
            with self.assertRaises(WorkspaceError):
                math.revision(snapshot, 'review', claim, {'call_id': receipt})
        snapshot['decisions'][0]['late_after_takeover'] = True
        with self.assertRaises(WorkspaceError):
            math.revision(snapshot, 'review', 'claim', {'call_id': 'receipt'})

    def test_review_moves_only_bound_parent_and_readback_is_idempotent(self):
        plan = {'repository': 'Owner/Paper'}
        snapshot = {'decisions': []}
        issue = {'issue_id': 'parent'}
        command = ['multica', 'issue', 'comment']
        with (patch.object(math, '_context', return_value=(issue, command)),
              patch.object(math, '_issue_row', side_effect=[{'status': 'in_progress'}, {'status': 'in_review'},
                                                          {'status': 'in_review'}]),
              patch.object(math.gh, '_cli') as cli):
            authorize = Mock()
            math._enter_review('profile', snapshot, 'worktree', plan, authorize)
            math._enter_review('profile', snapshot, 'worktree', plan, authorize)
        authorize.assert_called_once_with(reserve=True, write_key='math-review:1')
        cli.assert_called_once_with(['multica', 'issue', 'status', 'parent', 'in_review', '--no-start', '--output', 'json'],
                                    'Multica paper review status', 'worktree')
