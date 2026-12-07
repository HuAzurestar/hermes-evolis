import unittest
from typing import Any
from unittest.mock import Mock, patch

from evolis import github_delivery as gh, promotion_review as review, release_promotion as promotion
from evolis.workspace import WorkspaceError


class PromotionReviewTests(unittest.TestCase):
    def setUp(self):
        self.issue: dict[str, Any] = dict(issue_id='11111111-1111-4111-8111-111111111111',
                          workspace_id='22222222-2222-4222-8222-222222222222',
                          roles={'reviewer': {'agent_id': '33333333-3333-4333-8333-333333333333'},
                                 'maintainer': {'agent_id': '44444444-4444-4444-8444-444444444444'}})
        self.facts = dict(pr_number=7, head_sha='a' * 40, base_sha='b' * 40, tree_sha='c' * 40,
                          pr_url='https://github.com/owner/repo/pull/7')
        self.snapshot = dict(definition={'id': promotion.WORKFLOW}, decisions=[],
                             execution_scope={'tracker': 'multica', 'issue': self.issue},
                             control={'binding': {'binding_id': 'owner'}, 'claims': {'review': {'claim_id': 'claim'}}})

    def receipt(self, result):
        return dict(kind='task_tool_finished', tool_name=promotion.REVIEW, task_name='review', status='ok',
                    claim_id='claim', binding_id='owner', call_id='receipt', result=result)

    def test_retry_requires_current_attributable_failure_and_uses_distinct_role(self):
        with (patch.object(promotion, 'pr_facts', return_value={'state': 'open', 'merged': False}),
              patch.object(review.collaboration, 'review', return_value={'ready': False}) as dispatch):
            with self.assertRaisesRegex(WorkspaceError, 'attributable failure'):
                review.review(None, self.snapshot, None, self.facts, {'retry': True}, Mock())
            dispatch.assert_not_called()
            self.snapshot['decisions'].append(self.receipt({**self.facts, 'review_status': 'failed',
                'state': 'review_run_not_successful', 'reviewer_id': review.reviewer_for(self.issue)}))
            result = review.review(None, self.snapshot, None, self.facts, {'retry': True}, Mock())
            self.assertTrue(result['backup'])
            self.assertEqual(dispatch.call_args.kwargs['reviewer_id'], review.reviewer_for(self.issue, True))

    def test_await_pins_current_candidate_and_backup_attempt(self):
        result = {**self.facts, 'backup': True, 'state': 'review_in_progress',
                  'reviewer_id': review.reviewer_for(self.issue, True), 'workspace_id': self.issue['workspace_id'],
                  'issue_id': self.issue['issue_id'], 'trigger_comment_id': '55555555-5555-4555-8555-555555555555',
                  'review_run_id': '66666666-6666-4666-8666-666666666666'}
        self.snapshot['decisions'].append(self.receipt(result))
        with patch.object(promotion, 'prior', return_value=self.facts):
            target = gh.review_wait_target(None, self.snapshot, 'review', 'claim', 'receipt')
            self.assertEqual((target['pr_number'], target['reviewer_id']), (7, result['reviewer_id']))
            result['tree_sha'] = 'd' * 40
            with self.assertRaisesRegex(WorkspaceError, 'identity changed'):
                gh.review_wait_target(None, self.snapshot, 'review', 'claim', 'receipt')

    def test_primary_failure_only_offers_an_available_distinct_backup(self):
        reviewer = review.reviewer_for(self.issue)
        failure = {'ready': False, 'recovery': 'human_required', 'reviewer_id': reviewer}
        with (patch.object(promotion, 'pr_facts', return_value={'state': 'open', 'merged': False}),
              patch.object(review.collaboration, 'review', return_value=failure)):
            result = review.review(None, self.snapshot, None, self.facts, {}, Mock())
            self.assertEqual(result['recovery'], 'backup_available')
            self.issue['roles']['maintainer']['agent_id'] = reviewer
            result = review.review(None, self.snapshot, None, self.facts, {}, Mock())
            self.assertEqual(result['recovery'], 'human_required')

    def test_promote_await_wakes_and_checkout_unblocks_landing(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from evolis.asset_install import AssetManager, CAPABILITIES
        from evolis.checkout import BUILTIN_ACCEPTANCE, Checkout
        from evolis.continuation import Continuation
        from evolis.external_await import ExternalAwait
        from evolis.connectors.multica import multica_integration as provider
        from evolis.session_binding import Caller, SessionBinding
        from evolis.task_tools import dispatch_task_tool

        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            server = 'https://multica.example.test/platform'
            provider.save_config(root, {'enabled': True, 'default_connection': 'fixture', 'connections': {
                'fixture': {'label': 'Fixture', 'server_url': server, 'auth': {'type': 'cli_profile'}},
            }})
            self.issue.update(connection='fixture', connection_fingerprint=provider._bound_fingerprint(
                provider._load(root), 'fixture'))
            expected_url = f"{server}/sandbox/issues/{self.issue['issue_id']}"
            AssetManager(root).mutate('add', promotion.WORKFLOW)
            service, caller = SessionBinding(root), Caller('promotion', 'agent:main:local:dm:promotion')
            control = {'binding': {'session_id': caller.session_id, 'session_key': caller.session_key,
                                   'binding_id': 'owner'}, 'claims': {}, 'execution_allowed': True}
            workspace = {'worktree': str(root), 'repo_dir': str(root), 'base_sha': self.facts['base_sha']}
            with patch('evolis.run_store.create_workspace', return_value=workspace):
                run = service.store.create(promotion.WORKFLOW, CAPABILITIES, control=control,
                                           execution_scope=self.snapshot['execution_scope'])
            rid = run['run_id']
            service.store.commit(rid, expected_revision=0, decision={'kind': 'fixture'},
                                 task_states={'prepare-promote': 'S', 'verify-promote': 'S', 'review': 'P'})
            checkout = Checkout(service, BUILTIN_ACCEPTANCE)
            self.assertTrue(checkout.submit(caller, 'review', 'claim')['accepted'])
            waiting = dict(self.facts, ready=False, state='review_in_progress', backup=False,
                           reviewer_id=review.reviewer_for(self.issue), workspace_id=self.issue['workspace_id'],
                           issue_id=self.issue['issue_id'], trigger_comment_id='55555555-5555-4555-8555-555555555555',
                           review_run_id='66666666-6666-4666-8666-666666666666')
            approved = dict(waiting, ready=True, state='approved', verdict='PASS')
            deliver = Mock(return_value=True)
            external = ExternalAwait(service, deliver, lambda: True)
            provider_run = dict(id=waiting['review_run_id'], status='completed', workspace_id=waiting['workspace_id'],
                                issue_id=waiting['issue_id'], agent_id=waiting['reviewer_id'])
            with (patch('evolis.task_tools.bound_worktree', return_value=root),
                  patch('evolis.connectors.git.workspace.bound_worktree', return_value=root),
                  patch.object(promotion, 'prior', return_value=self.facts),
                  patch.object(promotion, 'execute', side_effect=[waiting, approved]),
                  patch.object(provider, '_workspaces', return_value=[{'id': self.issue['workspace_id'], 'slug': 'sandbox'}]),
                  patch.object(gh, '_multica', return_value=['multica', 'issue', 'comment']),
                  patch.object(gh, '_review_runs', return_value=[provider_run]) as poll):
                initiated = dispatch_task_tool(service, caller, 'review', promotion.REVIEW, {},
                                               turn_id='dispatch', external=external)
                snapshot = service.store.read(rid)
                self.assertEqual(snapshot['task_states']['review'], 'Q')
                self.assertEqual(snapshot['decisions'][-2]['call_id'], initiated['call_id'])
                self.assertEqual(snapshot['decisions'][-1]['target']['pr_number'], 7)
                external.sweep()
                self.assertEqual(service.store.read(rid)['task_states']['review'], 'R')
                poll.assert_called_once()
                self.assertEqual(snapshot['decisions'][-1].get('issue_url'), expected_url)
                self.assertNotIn('issue_url', snapshot['decisions'][-1]['target'])
                wake = Continuation(service, deliver).consume(caller, 'wake', deliver.call_args.args[0])
                self.assertIn(promotion.REVIEW, wake['context'])
                final = dispatch_task_tool(service, caller, 'review', promotion.REVIEW, {}, turn_id='wake')
                self.assertTrue(checkout.submit(caller, 'review', 'success', {'call_id': final['call_id']})['accepted'])
                self.assertEqual(service.store.read(rid)['task_states']['land-promote'], 'P')

    def test_landing_rejects_stale_pass_before_reading_or_writing_pr(self):
        self.snapshot['task_states'] = {'review': 'S'}
        stale = {**self.facts, 'head_sha': 'd' * 40, 'verdict': 'PASS'}
        with (patch.object(promotion, '_origin'),
              patch.object(promotion, 'prior', side_effect=[{}, self.facts, stale]),
              patch.object(promotion, 'pr_facts') as pr):
            with self.assertRaisesRegex(WorkspaceError, 'independent PASS'):
                promotion.execute(None, self.snapshot, None, promotion.LAND, {'merge': True}, Mock())
            pr.assert_not_called()
