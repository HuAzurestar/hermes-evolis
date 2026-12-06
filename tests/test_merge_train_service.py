"""Exercise the documented service with real Git and SQLite, without network access."""

# ruff: noqa: PT009, PT027 -- The project runs these tests with stdlib unittest.
import os
import unittest
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, call, patch

from evolis.connectors.git import workspace
from evolis.connectors.git.merge_train import package_version
from evolis.connectors.github.merge_train import DraftScope, GitHubTrainVcs
from evolis.core import config
from evolis.ports import PRIMARY_REPO_KEY, NodeResult
from evolis.storage.database import Database
from evolis.storage.state import load_run
from evolis.workflows.merge_train.delivery import Proposal
from evolis.workflows.merge_train.planning import Car
from evolis.workflows.merge_train.service import PromotionHost, ReleaseTrain
from evolis.workflows.release_promote.release_policy import ORIGIN, REPO

__all__: list[str] = []


class ReleaseTrainServiceTests(unittest.TestCase):
    def setUp(self):
        contexts = ExitStack()
        self.addCleanup(contexts.close)
        root = Path(contexts.enter_context(TemporaryDirectory())).resolve()
        self.repo = root / 'checkout'
        self.repo.mkdir()
        self.scratch = root / 'worktrees'
        self.database = Database(root / 'train.sqlite3')
        git_env = config.git_child_env() | {
            'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_ALLOW_PROTOCOL': '',
        }
        contexts.enter_context(patch.object(config, 'git_child_env', side_effect=git_env.copy))
        self.git('init', '--object-format=sha1', '-b', 'main')
        self.git('config', 'user.name', 'Fixture')
        self.git('config', 'user.email', 'fixture@example.test')
        self.git('config', 'commit.gpgSign', 'false')
        self.git('remote', 'add', 'origin', ORIGIN)
        self.remote = contexts.enter_context(patch.object(GitHubTrainVcs, '_remote', side_effect=self.remote_git))
        self.api = contexts.enter_context(patch.object(GitHubTrainVcs, '_api', side_effect=self.draft_api))
        self.draft: dict = {}

    def git(self, *args: str) -> str:
        return workspace._git(self.repo, *args, local_only=True)

    def commit_version(self, version: str) -> str:
        (self.repo / 'pyproject.toml').write_text(f'[project]\nname = "fixture"\nversion = "{version}"\n')
        self.git('add', 'pyproject.toml')
        self.git('commit', '-m', f'Package version {version}')
        return self.git('rev-parse', 'HEAD')

    def remote_git(self, *args: str) -> str:
        # The mock's advertised refs live only in this disposable repository.
        if args[:3] == ('ls-remote', '--refs', 'origin'):
            ref = args[3]
            return self.git('for-each-ref', '--format=%(objectname)%09%(refname)', ref)
        self.assertEqual(args[0], 'push')
        self.assertEqual(args[-2], 'origin')
        head, ref = args[-1].split(':')
        self.assertIn(f'--force-with-lease={ref}:', args)
        self.assertTrue(ref.startswith('refs/heads/release-promote-'))
        self.git('update-ref', ref, head, '0' * 40)
        return f'*\t{head}:{ref}\t[new branch]'

    def draft_api(self, path: str, body: dict | None = None) -> object:
        pulls = f'repos/{REPO}/pulls'
        if body is not None:
            self.assertEqual(path, pulls)
            self.assertFalse(self.draft)
            self.assertIs(body['draft'], True)
            self.assertIs(body['maintainer_can_modify'], False)
            repo = {'full_name': REPO}
            self.draft = {'number': 1, 'state': 'open', 'draft': True, 'body': body['body']}
            for key in ('head', 'base'):
                ref = body[key]
                self.draft[key] = {'ref': ref, 'sha': self.git('rev-parse', f'refs/heads/{ref}'), 'repo': repo}
            return self.draft
        if path.startswith(f'{pulls}?'):
            self.assertFalse(self.draft)
            return []
        self.assertEqual(path, f'{pulls}/1')
        return self.draft

    def test_heat_release_to_develop(self):
        base = self.commit_version('0.3.14')
        self.git('branch', 'develop', base)
        branch = 'release-20261204000001-abc'
        self.git('switch', '-c', branch, base)
        car = self.tagged_source(branch, '0.3.14.post20261204000001+gabc', '0.3.14.20261204000001.abc')
        self.exercise('develop', base, car, '0.3.15')

    def test_tagged_develop_to_main(self):
        base = self.commit_version('0.3')
        self.git('tag', '0.3', base)
        self.git('switch', '-c', 'develop', base)
        car = self.tagged_source('develop', '0.3.15', '0.3.15')
        self.exercise('main', base, car, '0.4')

    def tagged_source(self, branch: str, source_version: str, source_tag: str) -> Car:
        (self.repo / 'feature.txt').write_text('promoted change\n', encoding='utf-8')
        self.git('add', 'feature.txt')
        head = self.commit_version(source_version)
        self.git('tag', '-a', source_tag, '-m', 'Fixed source', head)
        return Car(branch, head, (), fixed_tag=source_tag)

    def exercise(self, target: str, base: str, car: Car, expected_version: str) -> None:
        gate = Mock(kind='gate')
        gate.execute.side_effect = lambda _node, context: NodeResult('succeeded', context.inputs)
        verify_draft = Mock()
        verify_landing = Mock()
        host = PromotionHost(gate, lambda: self.git('tag', '--list').splitlines(), verify_draft, verify_landing)
        train = ReleaseTrain(self.repo, self.scratch, self.database, 'service-test', host)
        prepared = train.train.prepare(target, (car,))
        candidate = prepared.candidate
        if candidate is None:
            self.fail('Expected the tested batch to produce a candidate')
        self.assertEqual(prepared.accepted, (car,))
        self.assertEqual((candidate.target, candidate.base), (target, base))
        self.assertEqual(package_version(self.repo, candidate.head), expected_version)
        self.assertEqual(self.git('show', f'{candidate.head}:feature.txt'), 'promoted change')
        self.git('merge-base', '--is-ancestor', car.head, candidate.head)
        gate.execute.assert_called_once()
        node, context = gate.execute.call_args.args
        self.assertEqual(node.id, 'merge_train.pre_merge')
        self.assertEqual(context.inputs, {'repo_key': PRIMARY_REPO_KEY, 'target': target,
                                          'base_sha': base, 'head_sha': candidate.head})
        self.assertEqual(list(self.scratch.iterdir()), [])
        self.api.assert_not_called()

        proposal = Proposal(candidate, f'release-promote-{target}-fixture', expected_version)
        self.reject_invalid_versions(train, proposal)
        verify_draft.assert_not_called()

        authorize = Mock()
        scope = DraftScope(REPO, proposal.branch, target, base, candidate.head)
        verify_draft.side_effect = lambda actual: self.assertEqual(actual, scope)
        pr = train.delivery.publish(proposal, authorize=authorize)
        authorize.assert_called_once_with(proposal)
        self.assertEqual(verify_draft.call_args_list, [call(scope), call(scope)])
        self.assertEqual((pr.state, pr.base_branch, pr.head_sha), ('draft', target, candidate.head))
        self.assertEqual(self.git('rev-parse', f'refs/heads/{proposal.branch}'), candidate.head)
        self.assertEqual(self.git('rev-parse', f'refs/heads/{target}'), base)
        self.assertEqual(self.git('rev-parse', f'refs/tags/{car.fixed_tag}^{{commit}}'), car.head)
        verify_landing.assert_not_called()
        with self.database.connect() as conn:
            state = load_run(conn, 'merge-train:service-test')
        if state is None:
            self.fail('Expected the Draft readback to be journaled')
        self.assertEqual(state['phase'], 'pr_open')
        self.assertEqual(state['details'], {'id': pr.id, 'head': candidate.head, 'base': base,
                                           'target': target, 'branch': proposal.branch})

    def reject_invalid_versions(self, train: ReleaseTrain, proposal: Proposal) -> None:
        authorize = Mock()
        base_version = package_version(self.repo, proposal.candidate.base)
        with self.assertRaisesRegex(ValueError, 'next legal version'):
            train.delivery.publish(replace(proposal, version=base_version), authorize=authorize)
        # The tag inventory can change between preparing and publishing the candidate.
        self.git('tag', proposal.version, proposal.candidate.base)
        error, reason = ((workspace.WorkspaceError, 'Next preview tag is already occupied')
                         if proposal.candidate.target == 'develop' else (ValueError, 'next legal version'))
        with self.assertRaisesRegex(error, reason):
            train.delivery.publish(proposal, authorize=authorize)
        authorize.assert_not_called()
        self.api.assert_not_called()
        self.assertFalse(any(entry.args[0] == 'push' for entry in self.remote.call_args_list))
        self.git('tag', '-d', proposal.version)
