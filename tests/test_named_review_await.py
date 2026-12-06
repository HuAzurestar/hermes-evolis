"""Named Multica review retains separate provider identity and Dashboard metadata."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from uuid import uuid4

from evolis.adapters.hermes.external_await import ExternalAwait
from evolis.connectors.github import github_delivery as github
from evolis.connectors.multica import multica_integration as provider
from evolis.core.assets.asset_install import AssetManager, CAPABILITIES
from evolis.core.checkout import BUILTIN_ACCEPTANCE, Checkout
from evolis.core.continuation import Continuation
from evolis.core.session_binding import Caller, SessionBinding
from evolis.workflows.development import builtin_pipeline as pipeline


class NamedDevelopmentAwaitTests(unittest.TestCase):
    def test_development_start_reconciles_named_connection_and_delivers_wake(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            server = 'https://multica.example.test/platform'
            workspace_id, issue_id, reviewer_id, review_id, trigger_id = (str(uuid4()) for _ in range(5))
            provider.save_config(root, {'enabled': True, 'default_connection': 'fixture', 'connections': {
                'fixture': {'label': 'Fixture', 'server_url': server, 'auth': {'type': 'cli_profile'}},
            }})
            issue = dict(workspace_id=workspace_id, issue_id=issue_id, connection='fixture', project_id=None,
                         connection_fingerprint=provider._bound_fingerprint(provider._load(root), 'fixture'))
            AssetManager(root).mutate('add', pipeline.EVOLIS)
            service, caller = SessionBinding(root), Caller('dev', 'agent:main:local:dm:dev')
            control = {'binding': {'session_id': caller.session_id, 'session_key': caller.session_key,
                                   'binding_id': 'owner'}, 'claims': {}, 'execution_allowed': True}
            workspace = {'worktree': str(root), 'repo_dir': str(root), 'base_sha': 'a' * 40}
            with patch('evolis.run_store.create_workspace', return_value=workspace):
                run = service.store.create(pipeline.EVOLIS, CAPABILITIES, control=control)
            rid = run['run_id']
            service.store.commit(rid, expected_revision=0,
                                 decision=dict(kind='task_tool_finished', status='ok',
                                               tool_name='evolis_multica_issue_bind', multica_binding=issue),
                                 task_states={'intake': 'S', 'prepare': 'S', 'develop': 'S', 'review': 'P'})
            self.assertTrue(Checkout(service, BUILTIN_ACCEPTANCE).submit(caller, 'review', 'claim')['accepted'])
            snapshot = service.store.read(rid)
            claim = snapshot['control']['claims']['review']['claim_id']
            facts = dict(workspace_id=workspace_id, issue_id=issue_id, head_sha='b' * 40, reviewer_id=reviewer_id,
                         review_run_id=review_id, trigger_comment_id=trigger_id, pr_number=7)
            service.store.commit(rid, expected_revision=snapshot['revision'], task_states={},
                                 decision=dict(kind='task_tool_finished', status='ok', tool_name=pipeline.REVIEW,
                                               binding_id='owner', claim_id=claim, task_name='review',
                                               call_id='review-request', result=facts))
            deliver = Mock(return_value=True)
            external = ExternalAwait(service, deliver, lambda: True)
            provider_run = dict(id=review_id, status='completed', workspace_id=workspace_id, issue_id=issue_id,
                                agent_id=reviewer_id, trigger_comment_id=trigger_id)
            with (
                patch.object(pipeline, 'configured_reviewer', return_value=reviewer_id),
                patch.object(pipeline, 'current_head', return_value=facts['head_sha']),
                patch.object(provider, '_workspaces', return_value=[{'id': workspace_id, 'slug': 'sandbox'}]),
                patch('evolis.connectors.git.workspace.bound_worktree', return_value=root),
                patch.object(github, '_git_scopes', return_value=[issue]),
                patch.object(github, '_review_runs', return_value=[provider_run]) as poll,
            ):
                external.start(caller, 'review', 'review-request', turn_id='dispatch')
                waiting = service.store.read(rid)
                external.sweep()
                self.assertEqual(service.store.read(rid)['task_states']['review'], 'R')
                poll.assert_called_once()
                self.assertEqual(waiting['task_states']['review'], 'Q')
                self.assertEqual(waiting['decisions'][-1].get('issue_url'), f'{server}/sandbox/issues/{issue_id}')
                self.assertNotIn('issue_url', waiting['decisions'][-1]['target'])
                deliver.assert_called_once()
                wake = Continuation(service, deliver).consume(caller, 'wake', deliver.call_args.args[0])
                self.assertIn(pipeline.REVIEW, wake['context'])
