from contextlib import ExitStack
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from evolis import builtin_pipeline as pipeline, landing
from evolis.workspace import WorkspaceError, _git


HEAD, BASE = 'a' * 40, 'b' * 40
PATH = 'repos/Org/repo/pulls/9'
FACTS = {'head_sha': HEAD, 'base_sha': BASE, 'pr_number': 9, 'pr_url': 'https://github.com/Org/repo/pull/9',
         'policy': {'base_branch': 'main', 'repository': 'Org/repo'}}


class LocalLandingTests(unittest.TestCase):
    def setUp(self):
        self.pr = {'draft': True, 'node_id': 'fixture', 'mergeable': True, 'mergeable_state': 'clean'}
        self.snapshot = {'decisions': []}
        self.allow_merge = Mock(return_value=True)
        self.authorize = Mock(side_effect=self.reserve)
        self.read_open = Mock(side_effect=lambda: self.pr.copy())
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.ready = stack.enter_context(patch.object(landing.gh, '_ready_for_review', side_effect=self.mark_ready))
        self.merge = stack.enter_context(patch.object(landing.gh, '_cli', return_value={'merged': True}))

    def reserve(self, **data):
        self.snapshot['decisions'].append({'kind': 'delivery_write_intent', 'tool_name': pipeline.LAND, **data})

    def mark_ready(self, *_):
        self.pr['draft'] = False

    def attempt(self, mode='direct', method='merge', auto_ready=True, **checks):
        return landing.execute_local('.', PATH, FACTS, {'landing_mode': mode, 'merge_method': method,
            'auto_ready_on_approve': auto_ready}, snapshot=self.snapshot, tool=pipeline.LAND,
            read_open=self.read_open, authorize=self.authorize, merge_allowed=self.allow_merge, **checks)

    def test_direct_ready_then_checks_then_exact_head_merge(self):
        pending = self.attempt(method='squash')
        self.assertFalse(pending['ready'])
        self.ready.assert_called_once_with('.', 'fixture')
        self.authorize.assert_called_once_with(reserve=True, write_key='ready:' + HEAD)
        self.merge.assert_not_called()
        self.pr['mergeable_state'] = 'blocked'
        self.assertFalse(self.attempt(method='squash')['ready'])
        self.merge.assert_not_called()
        self.pr['mergeable_state'] = 'clean'
        self.assertIsNone(self.attempt(method='squash'))
        self.assertEqual(json.loads(self.merge.call_args.kwargs['data']), {'sha': HEAD, 'merge_method': 'squash'})
        self.assertEqual(self.merge.call_args.args[0][-3], PATH + '/merge')
        with self.assertRaisesRegex(WorkspaceError, 'No repeat'):
            self.attempt()
        self.merge.assert_called_once()

    def test_manual_ready_is_optional_and_never_uses_merge_authority(self):
        self.allow_merge.return_value = False
        self.assertTrue(self.attempt(mode='manual', auto_ready=False)['draft'])
        self.authorize.assert_not_called()
        self.ready.assert_not_called()
        self.assertFalse(self.attempt(mode='manual')['draft'])
        self.assertEqual(self.attempt(mode='manual')['state'], 'manual_landing_required')
        self.allow_merge.assert_not_called()
        self.ready.assert_called_once()
        self.merge.assert_not_called()

    def test_permission_revocation_and_ref_drift_fail_before_write(self):
        self.allow_merge.side_effect = [True, False]
        with self.assertRaisesRegex(WorkspaceError, 'authorization changed'):
            self.attempt()
        self.allow_merge.side_effect = None
        self.read_open.side_effect = [self.pr, WorkspaceError('approved base drifted')]
        with self.assertRaisesRegex(WorkspaceError, 'base drifted'):
            self.attempt()
        self.authorize.assert_not_called()
        self.ready.assert_not_called()
        self.merge.assert_not_called()

    def test_release_checkpoint_and_uncertain_ready_are_not_bypassed(self):
        checkpoint = Mock(return_value=78)
        checks = Mock(return_value=False)
        self.ready.side_effect = WorkspaceError('unknown outcome')
        with self.assertRaisesRegex(WorkspaceError, 'unknown outcome'):
            self.attempt(release_checkpoint=checkpoint, release_checks=checks)
        self.authorize.assert_called_once_with(reserve=True, write_key='ready:' + HEAD, ready_after=78)
        with self.assertRaisesRegex(WorkspaceError, 'No repeat'):
            self.attempt(release_checkpoint=checkpoint, release_checks=checks)
        self.mark_ready()
        self.assertFalse(self.attempt(release_checkpoint=checkpoint, release_checks=checks)['ready'])
        checks.assert_called_once_with(78)
        checkpoint.assert_called_once()
        self.ready.assert_called_once()
        self.merge.assert_not_called()

    def test_merge_transport_error_never_replays_open_pr(self):
        self.mark_ready()
        self.merge.side_effect = landing.gh.TransientNetworkError('timeout')
        self.assertIsNone(self.attempt())  # Ask the caller to verify; not landing proof.
        self.authorize.assert_called_once_with(reserve=True, write_key='merge:' + HEAD)
        with self.assertRaisesRegex(WorkspaceError, 'No repeat'):
            self.attempt()
        self.merge.assert_called_once()

    def test_scoped_ready_intent_cannot_advance_another_pr_node_to_merge(self):
        self.mark_ready()
        self.reserve(write_key='ready:' + HEAD, ready_scope={'candidate': FACTS, 'node': 'other'})
        with self.assertRaisesRegex(WorkspaceError, 'different candidate or PR node'):
            self.attempt()
        self.authorize.assert_not_called()
        self.merge.assert_not_called()

    def test_merge_repins_refs_and_permission_after_checks(self):
        self.mark_ready()

        def changed(_checkpoint):
            self.read_open.side_effect = WorkspaceError('live base drifted after checks')
            return True

        with self.assertRaisesRegex(WorkspaceError, 'live base drifted'):
            self.attempt(release_checks=changed)
        self.read_open.side_effect = lambda: self.pr.copy()
        self.allow_merge.side_effect = [True, False]
        with self.assertRaisesRegex(WorkspaceError, 'merge authorization changed'):
            self.attempt(release_checks=lambda _: True)
        self.authorize.assert_not_called()
        self.merge.assert_not_called()


class DispatchFenceTests(unittest.TestCase):
    def test_generic_direct_honors_exact_approved_method_and_policy(self):
        frozen = {'landing_mode': 'direct', 'merge_method': 'squash', 'auto_ready_on_approve': True}
        snapshot = {'definition': {'id': 'generic-pr-development'}, 'decisions': [],
                    'execution_scope': {'workflow_config': {'landing': frozen.copy()}}}
        accepted = {**FACTS, 'landing_policy': frozen}
        pr = {'state': 'open', 'merged': False, 'draft': True, 'node_id': 'fixture',
              'mergeable': True, 'mergeable_state': 'clean'}

        def merge(*_, **kwargs):
            self.assertEqual(json.loads(kwargs['data']), {'sha': HEAD, 'merge_method': 'squash'})
            pr.update(state='closed', merged=True)
            raise landing.gh.TransientNetworkError('response lost after write')

        with (patch.object(pipeline, 'enabled', return_value=True),
              patch.object(pipeline, '_spec', return_value=FACTS['policy']),
              patch.object(pipeline, '_ready', side_effect=lambda _, tool: accepted if tool == pipeline.ACCEPT else FACTS),
              patch.object(pipeline, '_pr', side_effect=lambda *_, **_kw: (PATH, pr.copy(), FACTS.copy())),
              patch.object(pipeline, '_merge_permission', return_value=True),
              patch.object(landing.gh, '_ready_for_review', side_effect=lambda *_: pr.update(draft=False)) as ready,
              patch.object(landing.gh, '_cli', side_effect=merge) as write,
              patch.object(pipeline, '_read_landing', return_value={'ready': True}) as proof):
            authorize = Mock()
            args = (None, snapshot, '.', pipeline.LAND, {'merge': True}, authorize)
            accepted['landing_policy'] = {**frozen, 'merge_method': 'merge'}
            with self.assertRaisesRegex(WorkspaceError, 'different candidate or landing policy'):
                pipeline.execute(*args)
            ready.assert_not_called()
            write.assert_not_called()
            accepted['landing_policy'] = frozen
            self.assertFalse(pipeline.execute(*args)['ready'])
            ready.assert_called_once_with('.', 'fixture')
            write.assert_not_called()
            self.assertTrue(pipeline.execute(*args)['ready'])
            write.assert_called_once()
            self.assertTrue(proof.call_args.args[2]['merged'])

    def test_multica_requires_opt_in_callback_and_never_supplies_landing_proof(self):
        snapshot = {'definition': {'id': 'generic-pr-development'}, 'decisions': [], 'execution_scope': {
            'workflow_config': {'landing': {'landing_mode': 'multica', 'merge_method': 'merge'},
                                'roles': {'maintainer': {'agent_id': 'fixture-maintainer'}}}}}
        policy = landing.frozen_policy(snapshot, default_method='merge')
        accepted = {**FACTS, 'landing_policy': policy}
        self.assertIsNotNone(policy)
        assert policy is not None
        self.assertEqual(policy['multica_merge_agent_id'], 'fixture-maintainer')
        pr = {'state': 'open', 'merged': False}
        with (patch.object(pipeline, 'enabled', return_value=True), patch.object(pipeline, '_spec'),
              patch.object(pipeline, '_ready', side_effect=lambda _, tool: accepted if tool == pipeline.ACCEPT else FACTS),
              patch.object(pipeline, '_pr', side_effect=lambda *_, **_kw: (PATH, pr, FACTS.copy())) as read_pr,
              patch.object(pipeline, 'binding', return_value={'workspace_id': 'fixture'}),
              patch.object(landing, 'execute_local') as local,
              patch.object(pipeline, '_read_landing', return_value={'ready': True}) as proof):
            authorize, dispatch = Mock(), Mock(return_value={'ready': True, 'state': 'maintainer_requested'})
            args = (None, snapshot, '.', pipeline.LAND)
            self.assertTrue(pipeline.execute(*args, {}, authorize, request_maintainer=dispatch)['ready'])
            dispatch.assert_not_called()
            with self.assertRaisesRegex(WorkspaceError, 'unavailable'):
                pipeline.execute(*args, {'merge': True}, authorize)
            accepted['head_sha'] = 'f' * 40
            with self.assertRaisesRegex(WorkspaceError, 'different candidate'):
                pipeline.execute(*args, {'merge': True}, authorize, request_maintainer=dispatch)
            dispatch.assert_not_called()
            accepted['head_sha'] = HEAD
            self.assertFalse(pipeline.execute(*args, {'merge': True}, authorize, request_maintainer=dispatch)['ready'])
            dispatch.assert_called_once_with(None, snapshot, '.', {**FACTS, 'landing_policy': policy}, policy, authorize)
            self.assertTrue(read_pr.call_args.kwargs['open_only'])
            snapshot['decisions'].append({'kind': 'delivery_write_intent', 'tool_name': pipeline.LAND,
                                          'write_key': 'multica-maintainer:' + HEAD})
            self.assertEqual(pipeline.execute(*args, {'merge': True}, authorize, request_maintainer=dispatch)['state'],
                             'maintainer_landing_unverified')
            pr.update(state='closed', merged=True)
            self.assertTrue(pipeline.execute(*args, {'merge': True}, authorize, request_maintainer=dispatch)['ready'])
            self.assertEqual(proof.call_count, 2)
            dispatch.assert_called_once()
            local.assert_not_called()


class ReadbackTests(unittest.TestCase):
    def test_filtered_squash_checks_landed_commit_parent_and_tree(self):
        with TemporaryDirectory() as repo:
            _git(repo, 'init', '--quiet', '--object-format=sha1')
            _git(repo, 'config', 'user.email', 'fixture@example.invalid')
            _git(repo, 'config', 'user.name', 'Fixture')
            _git(repo, 'config', 'uploadpack.allowFilter', 'true')
            empty = _git(repo, 'write-tree')
            base = _git(repo, 'commit-tree', empty, '-m', 'base')
            (Path(repo) / 'fixture').write_text('payload')
            _git(repo, 'add', 'fixture')
            tree = _git(repo, 'write-tree')
            blob = _git(repo, 'rev-parse', ':fixture')
            head = _git(repo, 'commit-tree', tree, '-p', base, '-m', 'candidate')
            merged = _git(repo, 'commit-tree', tree, '-p', base, '-m', 'squash')
            tip = _git(repo, 'commit-tree', tree, '-p', merged, '-m', 'later commit')
            _git(repo, 'update-ref', 'refs/heads/release-test', tip)
            policy = {'url': Path(repo).as_uri(), 'base_branch': 'release-test'}
            facts = {'head_sha': head, 'base_sha': base, 'policy': policy}
            pr = {'state': 'closed', 'merged': True, 'merge_commit_sha': merged}
            fetches = []

            def git(cwd, *args):
                result = _git(cwd, *args)
                if args[0] == 'fetch':
                    fetches.append(args)
                    objects = _git(cwd, 'rev-list', '--objects', '--missing=print', 'FETCH_HEAD')
                    self.assertIn('?' + blob, objects.splitlines())
                return result

            result = landing.read_landing(repo, pr, facts, methods=('squash',), git=git)
            self.assertEqual(fetches, [
                ('fetch', '--no-tags', '--filter=blob:none', 'origin', 'refs/heads/release-test'),
            ])
            self.assertEqual((result['merge_sha'], result['target_sha']), (merged, tip))
            with self.assertRaises(WorkspaceError):
                landing.read_landing(repo, {**pr, 'merge_commit_sha': head}, facts, methods=('squash',))
            with self.assertRaisesRegex(WorkspaceError, 'tree or parents'):
                landing.read_landing(repo, {**pr, 'merge_commit_sha': tip}, facts, methods=('squash',))
            other = _git(repo, 'commit-tree', empty, '-p', base, '-m', 'different candidate')
            with self.assertRaisesRegex(WorkspaceError, 'tree or parents'):
                landing.read_landing(repo, pr, {**facts, 'head_sha': other}, methods=('squash',))
            with self.assertRaisesRegex(WorkspaceError, 'tree or parents'):
                landing.read_landing(repo, pr, facts, methods=('squash',), expected_tree=empty)

    def test_rebase_checks_linear_series_and_target_ancestry(self):
        with TemporaryDirectory() as repo:
            _git(repo, 'init', '--quiet', '--object-format=sha1')
            _git(repo, 'config', 'user.email', 'fixture@example.invalid')
            _git(repo, 'config', 'user.name', 'Fixture')
            empty = _git(repo, 'write-tree')
            base = _git(repo, 'commit-tree', empty, '-m', 'base')
            _git(repo, 'read-tree', base)
            file = Path(repo) / 'fixture'
            file.write_text('first\n')
            _git(repo, 'add', 'fixture')
            first_tree = _git(repo, 'write-tree')
            file.write_text('second\n')
            _git(repo, 'add', 'fixture')
            final_tree = _git(repo, 'write-tree')
            first = _git(repo, 'commit-tree', first_tree, '-p', base, '-m', 'candidate 1')
            head = _git(repo, 'commit-tree', final_tree, '-p', first, '-m', 'candidate 2')
            rewritten = _git(repo, 'commit-tree', first_tree, '-p', base, '-m', 'rewritten 1')
            merged = _git(repo, 'commit-tree', final_tree, '-p', rewritten, '-m', 'rewritten 2')
            squash = _git(repo, 'commit-tree', final_tree, '-p', base, '-m', 'squash')
            wrong_series = _git(repo, 'commit-tree', final_tree, '-p', squash, '-m', 'wrong intermediate tree')
            facts = {'head_sha': head, 'base_sha': base, 'policy': {'url': repo, 'base_branch': 'main'}}
            pr = {'state': 'closed', 'merged': True, 'merge_commit_sha': merged}
            with patch.object(landing.gh, '_origin'):
                _git(repo, 'update-ref', 'refs/heads/main', merged)
                self.assertTrue(landing.read_landing(repo, pr, facts, methods=('rebase',))['ready'])
                with self.assertRaisesRegex(WorkspaceError, 'tree or parents'):
                    landing.read_landing(repo, pr, facts, methods=('merge',))
                with self.assertRaisesRegex(WorkspaceError, 'tree or parents'):
                    landing.read_landing(repo, pr, facts, methods=('squash',))
                _git(repo, 'update-ref', 'refs/heads/main', squash)
                with self.assertRaises(WorkspaceError):
                    landing.read_landing(repo, pr, facts, methods=('rebase',))
                pr['merge_commit_sha'] = squash
                with self.assertRaisesRegex(WorkspaceError, 'tree or parents'):
                    landing.read_landing(repo, pr, facts, methods=('rebase',))
                _git(repo, 'update-ref', 'refs/heads/main', wrong_series)
                pr['merge_commit_sha'] = wrong_series
                with self.assertRaisesRegex(WorkspaceError, 'tree or parents'):
                    landing.read_landing(repo, pr, facts, methods=('rebase',))
