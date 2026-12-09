"""Real disposable Git transport plus scripted HTTPS responses; no network."""

# ruff: noqa: PT009, PT027 -- The project runs these tests with stdlib unittest.

import json
import os
import shutil
import subprocess
import unittest
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from evolis.connectors.git import workspace
from evolis.connectors.github import merge_train
from evolis.connectors.github.merge_train import DraftScope, GitHubTrainVcs
from evolis.core.config import git_child_env
from evolis.ports import PRIMARY_REPO_KEY, VcsPort, Worktree

__all__: list[str] = []

REPO = 'fixture/train'
ORIGIN = f'https://github.com/{REPO}.git'
BRANCH = 'release-promote-develop-fixture'
REF = f'refs/heads/{BRANCH}'
TARGET = 'refs/heads/develop'
PULLS = f'repos/{REPO}/pulls'
KEY = {'repo_key': PRIMARY_REPO_KEY}
GIT_OPERATIONS = {'fetch', 'ls-remote', 'push'}


def reply(payload: object, *, status: int = 200) -> Mock:
    response = Mock(status=status)
    response.read.return_value = json.dumps(payload).encode()
    return response


class GitHubTrainTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name).resolve()
        self.repo = root / 'checkout'
        self.origin = root / 'bare.git'
        self.scratch = root / 'worktrees'
        self.git_env = git_child_env() | {
            'GIT_CONFIG_GLOBAL': os.devnull,
            'GIT_CONFIG_NOSYSTEM': '1',
            'GIT_ALLOW_PROTOCOL': 'file',
            'GIT_TERMINAL_PROMPT': '0',
        }
        contexts = ExitStack()
        self.addCleanup(contexts.close)
        contexts.enter_context(patch.object(workspace.core_config, 'git_child_env', side_effect=self.git_env.copy))
        self.git(root, 'init', '--bare', str(self.origin))
        self.git(root, 'init', '-b', 'develop', str(self.repo))
        (self.repo / 'base.txt').write_text('base\n', encoding='utf-8')
        self.git(self.repo, 'add', 'base.txt')
        self.git(self.repo, 'commit', '-m', 'base')
        self.base = self.git(self.repo, 'rev-parse', 'HEAD')
        self.git(self.repo, 'push', str(self.origin), f'{self.base}:{TARGET}', f'{self.base}:refs/heads/main')
        self.git(self.repo, 'commit', '--allow-empty', '-m', 'candidate')
        self.head = self.git(self.repo, 'rev-parse', 'HEAD')
        self.git(self.repo, 'remote', 'add', 'origin', ORIGIN)
        self.approval = DraftScope(REPO, BRANCH, 'develop', self.base, self.head)
        self.authorize = Mock(side_effect=self._approve)
        self.before_push = Mock()
        self.after_push = Mock()
        self.real_git = workspace.run_git
        self.git_transport = contexts.enter_context(patch.object(workspace, 'run_git', side_effect=self._git_transport))
        self.api = Mock(side_effect=AssertionError('unexpected GitHub request'))
        self.https = contexts.enter_context(patch.object(merge_train, 'HTTPSConnection', side_effect=self._connect))
        self.credential_env = contexts.enter_context(
            patch.object(merge_train, 'cli_environment', return_value={'GH_TOKEN': 'fixture-token'})
        )
        self.vcs = GitHubTrainVcs(self.repo, self.scratch, REPO, verify_draft=self.authorize)

    def git(self, cwd: Path, *args: str) -> str:
        executable = shutil.which('git')
        if executable is None:
            self.fail('Git is required for the isolated transport fixture')
        return subprocess.run(  # noqa: S603 -- disposable repositories and fixed Git executable
            [
                executable,
                '-c',
                'user.name=Fixture',
                '-c',
                'user.email=fixture@example.test',
                '-c',
                'commit.gpgSign=false',
                '-c',
                'tag.gpgSign=false',
                *args,
            ],
            cwd=cwd,
            env=self.git_env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    def _connect(self, host: str, *, timeout: int):
        self.assertEqual(host, 'api.github.com')
        self.assertEqual(timeout, 30)
        connection = Mock()

        def getresponse():
            method, path = connection.request.call_args.args
            body = connection.request.call_args.kwargs['body']
            headers = connection.request.call_args.kwargs['headers']
            self.assertEqual(headers['Authorization'], 'Bearer fixture-token')
            self.assertEqual(headers['X-GitHub-Api-Version'], '2022-11-28')
            return self.api(method, path.removeprefix('/'), json.loads(body) if body else None)

        connection.getresponse.side_effect = getresponse
        return connection

    def _git_transport(self, cwd, *args, local_only=False, config=()):
        if args[0] not in GIT_OPERATIONS:
            return self.real_git(cwd, *args, local_only=local_only, config=config)
        self.assertTrue(cwd == self.repo and args.count('origin') == 1 and (not local_only))
        self.assertTrue('protocol.allow=never' in config and 'protocol.https.allow=always' in config)
        redirected = [str(self.origin) if arg == 'origin' else arg for arg in args]
        if args[0] == 'push':
            self.before_push()
        result = self.real_git(cwd, *redirected, config=(*config, '-c', 'protocol.file.allow=always'))
        if args[0] == 'push':
            self.after_push()
        return result

    def _approve(self, scope: DraftScope) -> None:
        if scope != self.approval:
            raise workspace.WorkspaceError('Approval scope changed')

    def _row(self) -> dict:
        return {
            'number': 7,
            'state': 'open',
            'draft': True,
            'body': 'manifest',
            'head': {'sha': self.head, 'ref': BRANCH, 'repo': {'full_name': REPO}},
            'base': {'sha': self.base, 'ref': 'develop', 'repo': {'full_name': REPO}},
        }

    def _publish_branch(self):
        vcs: VcsPort = self.vcs
        vcs.push_branch(BRANCH, self.head, **KEY)

    def _draft(self):
        return self.vcs.open_pull_request(BRANCH, 'develop', 'Train candidate', 'manifest', **KEY)

    def _remote_refs(self) -> list[str]:
        return self.git(self.origin, 'for-each-ref', '--format=%(objectname) %(refname)').splitlines()

    def test_exact_reads_fetch_missing_objects_and_peel_without_tracking_refs(self):
        other = self.origin.parent / 'publisher'
        self.git(self.origin.parent, 'init', '-b', 'develop', str(other))
        self.git(other, 'commit', '--allow-empty', '-m', 'remote-only')
        head = self.git(other, 'rev-parse', 'HEAD')
        self.git(other, 'tag', '-a', '0.3.14', '-m', 'an annotated tag')
        self.git(other, 'tag', '-a', '0.3.15', '0.3.14', '-m', 'an annotated tag of an annotated tag')
        self.git(other, 'tag', '0.3.16')
        self.git(other, 'tag', 'blob', self.git(other, 'rev-parse', 'HEAD^{tree}'))
        self.git(other, 'push', str(self.origin), 'HEAD:refs/heads/release-20261205000000-abc', '--tags')
        refs = self.git(self.repo, 'show-ref')
        for tag in ('0.3.14', '0.3.15', '0.3.16'):
            self.assertEqual(self.vcs.resolve_ref(f'refs/tags/{tag}^{{commit}}', **KEY), head)
        self.assertEqual(self.vcs.resolve_ref('refs/heads/release-20261205000000-abc', **KEY), head)
        self.assertEqual(self.vcs.resolve_ref(TARGET, **KEY), self.base)
        self.assertRaises(workspace.WorkspaceError, self.vcs.resolve_ref, 'refs/tags/blob^{commit}', **KEY)
        self.assertRaisesRegex(
            workspace.WorkspaceError, 'missing', self.vcs.resolve_ref, 'refs/tags/absent^{commit}', **KEY
        )
        self.assertEqual(self.git(self.repo, 'show-ref'), refs)
        self.assertFalse((self.repo / '.git' / 'FETCH_HEAD').exists())
        self.api.assert_not_called()

    def test_worktrees_are_detached_owned_and_removed_without_force(self):
        tree = self.vcs.create_worktree('prepare-1', self.base, **KEY)
        self.assertEqual(tree, Worktree(self.scratch / 'prepare-1', self.base))
        self.assertEqual(self.git(tree.path, 'rev-parse', 'HEAD'), self.base)
        self.assertEqual(self.git(tree.path, 'rev-parse', '--abbrev-ref', 'HEAD'), 'HEAD')
        self.assertEqual((tree.path / 'base.txt').read_text(encoding='utf-8'), 'base\n')
        self.assertRaises(FileExistsError, self.vcs.create_worktree, 'prepare-1', self.base, **KEY)
        self.assertRaisesRegex(
            workspace.WorkspaceError,
            'does not own',
            self.vcs.remove_worktree,
            Worktree(tree.path, tree.base_sha),
            **KEY,
        )
        dirty = tree.path / 'untracked'
        dirty.touch()
        self.assertRaises(workspace.WorkspaceError, self.vcs.remove_worktree, tree, **KEY)
        self.assertTrue(dirty.exists())
        dirty.unlink()
        (self.repo / '.git' / 'info' / 'exclude').write_text('ignored\n', encoding='utf-8')
        ignored = tree.path / 'ignored'
        ignored.touch()
        self.assertRaisesRegex(workspace.WorkspaceError, 'ignored files', self.vcs.remove_worktree, tree, **KEY)
        self.assertTrue(ignored.exists())
        ignored.unlink()
        self.vcs.remove_worktree(tree, **KEY)
        self.assertFalse(tree.path.exists())
        self.assertEqual(self.git(self.repo, 'rev-parse', 'HEAD'), self.head)
        self.assertFalse(any(call.args[1] in GIT_OPERATIONS for call in self.git_transport.call_args_list))
        self.api.assert_not_called()

    def test_create_only_and_draft_readback(self):
        self.git(self.repo, 'tag', '-a', 'unpublished', '-m', 'never publish this')
        self.git(self.repo, 'config', 'push.followTags', 'true')
        before = set(self._remote_refs())
        self._publish_branch()
        self.assertEqual(set(self._remote_refs()), before | {f'{self.head} {REF}'})
        self.api.side_effect = [reply([]), reply(self._row(), status=201), reply(self._row()), reply(self._row())]
        draft = self._draft()
        self.assertEqual(draft, self.vcs.get_pull_request('7', **KEY))
        self.assertEqual(
            (draft.id, draft.state, draft.head_sha, draft.base_branch, draft.url),
            ('7', 'draft', self.head, 'develop', f'https://github.com/{REPO}/pull/7'),
        )
        calls = [call.args for call in self.api.call_args_list]
        self.assertEqual(
            calls,
            [
                ('GET', f'{PULLS}?state=all&head=fixture%3A{BRANCH}&per_page=1', None),
                (
                    'POST',
                    PULLS,
                    {
                        'head': BRANCH,
                        'base': 'develop',
                        'title': 'Train candidate',
                        'body': 'manifest',
                        'draft': True,
                        'maintainer_can_modify': False,
                    },
                ),
                ('GET', f'{PULLS}/7', None),
                ('GET', f'{PULLS}/7', None),
            ],
        )
        self.assertEqual([call.args for call in self.authorize.call_args_list], [(self.approval,), (self.approval,)])
        self.assertRaisesRegex(
            workspace.WorkspaceError, 'cannot merge', self.vcs.merge_pull_request, '7', self.head, **KEY
        )
        self.assertEqual(self.api.call_count, len(calls))

    def test_rollback_readback_requires_matching_merge_and_tree(self):
        self.git(self.repo, 'push', str(self.origin), f'{self.head}:{TARGET}')
        row = self._row() | {'state': 'closed', 'draft': False, 'merged': True, 'merge_commit_sha': self.head}
        self.api.side_effect = [reply(row | {'merged': False}), reply(row), reply(row)]
        with self.assertRaisesRegex(workspace.WorkspaceError, 'verified as merged'):
            self.vcs.read_landed_rollback('7', self.approval, **KEY)
        wrong_base = DraftScope(REPO, BRANCH, 'develop', self.head, self.head)
        with self.assertRaisesRegex(workspace.WorkspaceError, 'base or tree'):
            self.vcs.read_landed_rollback('7', wrong_base, **KEY)
        self.assertEqual(self.vcs.read_landed_rollback('7', self.approval, **KEY), self.head)
        self.assertEqual([call.args[0] for call in self.api.call_args_list], ['GET'] * 3)
        self.authorize.assert_not_called()

    def test_missing_and_untrusted_pr_reads(self):
        fork = self._row()
        fork['head']['repo']['full_name'] = 'fork/train'
        self.api.side_effect = [
            reply({}, status=404),
            reply(fork),
            reply(self._row()),
            reply({}, status=403),
        ]
        self.assertIsNone(self.vcs.get_pull_request('99', **KEY))
        self.assertRaisesRegex(workspace.WorkspaceError, 'exact repository', self.vcs.get_pull_request, '7', **KEY)
        self.assertRaisesRegex(
            workspace.WorkspaceError, 'different pull request', self.vcs.get_pull_request, '8', **KEY
        )
        self.assertRaisesRegex(workspace.WorkspaceError, 'unconfirmed', self.vcs.get_pull_request, '7', **KEY)

    def test_api_has_no_implicit_credential_fallback(self):
        self.credential_env.return_value = {}
        self.assertRaisesRegex(
            workspace.WorkspaceError, 'explicit GitHub API credential', self.vcs.get_pull_request, '7', **KEY
        )
        self.https.assert_not_called()

    def test_reject_unsafe_scope_before_mutations(self):
        read_only = GitHubTrainVcs(self.repo, self.scratch, REPO)
        self.assertRaisesRegex(
            workspace.WorkspaceError, 'No Draft authorization', read_only.push_branch, BRANCH, self.head, **KEY
        )
        for branch in (
            'develop',
            'main',
            'preview',
            'refs/tags/latest',
            'release-20261205000000-abc',
            'release-promote-develop-x:refs/heads/main',
        ):
            self.assertRaisesRegex(workspace.WorkspaceError, 'Only new', self.vcs.push_branch, branch, self.head, **KEY)
        self.assertRaisesRegex(ValueError, 'primary', self.vcs.resolve_ref, TARGET, repo_key='other')
        self.assertRaisesRegex(
            workspace.WorkspaceError, 'fully qualified', self.vcs.resolve_ref, f'{TARGET}^{{commit}}', **KEY
        )
        self.assertRaisesRegex(
            workspace.WorkspaceError, 'worktree ID', self.vcs.create_worktree, '../elsewhere', self.base, **KEY
        )
        self.assertRaisesRegex(workspace.WorkspaceError, 'confirmed', self._draft)
        self.assertRaisesRegex(
            workspace.WorkspaceError, 'Approval scope changed', self.vcs.push_branch, BRANCH, self.base, **KEY
        )
        self.git(self.repo, 'config', 'remote.origin.pushurl', 'https://github.com/fixture/elsewhere.git')
        self.assertRaisesRegex(
            workspace.WorkspaceError, 'exact configured HTTPS origin', self.vcs.resolve_ref, TARGET, **KEY
        )
        self.before_push.assert_not_called()
        self.api.assert_not_called()

    def test_racing_ref_is_never_overwritten_or_adopted(self):
        for oid in (self.base, self.head):
            # Insert after the absence read and before Git sends its update.
            if oid == self.head:
                self.git(self.repo, 'push', str(self.origin), f'{self.head}:refs/heads/seed')
            self.before_push.side_effect = lambda sha=oid: self.git(self.origin, 'update-ref', REF, sha)
            self.vcs = GitHubTrainVcs(self.repo, self.scratch, REPO, verify_draft=self.authorize)
            self.assertRaises(workspace.WorkspaceError, self._publish_branch)
            self.assertEqual(self.git(self.origin, 'rev-parse', REF), oid)
            self.assertRaisesRegex(workspace.WorkspaceError, 'confirmed', self._draft)
            self.assertRaisesRegex(workspace.WorkspaceError, 'already attempted', self._publish_branch)
            self.git(self.origin, 'update-ref', '-d', REF)
        self.api.assert_not_called()

    def test_head_base_or_approval_change_blocks_post(self):
        self.api.side_effect = [reply([]), reply([]), reply([])]
        for ref, wrong, original in ((REF, self.base, self.head), (TARGET, self.head, self.base)):
            self.vcs = GitHubTrainVcs(self.repo, self.scratch, REPO, verify_draft=self.authorize)
            self._publish_branch()
            self.git(self.origin, 'update-ref', ref, wrong)
            self.assertRaisesRegex(workspace.WorkspaceError, 'moved', self._draft)
            self.git(self.origin, 'update-ref', ref, original)
            self.assertRaisesRegex(workspace.WorkspaceError, 'confirmed create-only', self._draft)
            self.git(self.origin, 'update-ref', '-d', REF)
        self.vcs = GitHubTrainVcs(self.repo, self.scratch, REPO, verify_draft=self.authorize)
        self._publish_branch()
        self.authorize.side_effect = workspace.WorkspaceError('Approval withdrawn')
        self.assertRaisesRegex(workspace.WorkspaceError, 'withdrawn', self._draft)
        self.assertEqual([call.args[0] for call in self.api.call_args_list], ['GET', 'GET', 'GET'])

    def test_existing_pr_blocks_draft_without_adopting_it(self):
        self._publish_branch()
        self.api.side_effect = [reply([self._row()])]
        self.assertRaisesRegex(workspace.WorkspaceError, 'already has a PR', self._draft)
        self.assertRaisesRegex(workspace.WorkspaceError, 'confirmed create-only', self._draft)
        self.assertEqual([call.args[0] for call in self.api.call_args_list], ['GET'])

    def test_uncertain_post_never_causes_a_repost(self):
        self._publish_branch()
        self.api.side_effect = [reply([]), TimeoutError('fixture timed out')]
        self.assertRaisesRegex(workspace.WorkspaceError, 'could not be confirmed', self._draft)
        self.assertRaisesRegex(workspace.WorkspaceError, 'confirmed create-only', self._draft)
        self.assertEqual([call.args[0] for call in self.api.call_args_list], ['GET', 'POST'])

    def test_base_moved_during_push_leaves_a_branch_but_no_draft(self):
        self.after_push.side_effect = lambda: self.git(self.origin, 'update-ref', TARGET, self.head)
        self.assertRaisesRegex(workspace.WorkspaceError, 'moved', self._publish_branch)
        self.assertEqual(self.git(self.origin, 'rev-parse', REF), self.head)
        self.assertRaisesRegex(workspace.WorkspaceError, 'confirmed create-only', self._draft)
        self.assertRaisesRegex(workspace.WorkspaceError, 'already attempted', self._publish_branch)
        self.api.assert_not_called()

    def test_changed_base_in_draft_readback_is_not_success(self):
        self._publish_branch()
        moved = self._row()
        moved['base']['sha'] = self.head
        self.api.side_effect = [reply([]), reply(self._row(), status=201), reply(moved)]
        self.assertRaisesRegex(workspace.WorkspaceError, 'exact open Draft', self._draft)
        self.assertRaisesRegex(workspace.WorkspaceError, 'confirmed create-only', self._draft)
        self.assertEqual([call.args[0] for call in self.api.call_args_list], ['GET', 'POST', 'GET'])
