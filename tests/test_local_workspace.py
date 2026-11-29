import json
from pathlib import Path
import os
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import evolis.workspace as workspace
from evolis.asset_install import AssetManager, CAPABILITIES
from evolis.checkout import BUILTIN_ACCEPTANCE, Checkout
from evolis.session_binding import Caller, SessionBinding


class LocalWorkspaceTests(unittest.TestCase):
    LOCAL = 'local:notes'
    RUN_ID = 'a' * 32

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.profile = self.root / 'profile'
        self.repo = self.root / 'source with spaces'
        self.repo.mkdir()
        self.git(self.repo, 'init', '-q')
        self.head = self.commit({'notes.txt': 'committed'})
        self.local = {'repository': self.LOCAL, 'repo_dir': '../source with spaces', 'workspace_root': '../trees'}

    def git(self, path, *args):
        return subprocess.check_output(['git', '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.org',
                                        *args], cwd=path, encoding='utf-8', stderr=subprocess.PIPE).rstrip('\n')

    def commit(self, files):
        for name, content in files.items():
            (self.repo / name).write_text(content, encoding='utf-8')
            self.git(self.repo, 'add', '-f', '--', name)
        head = self.git(self.repo, 'commit-tree', self.git(self.repo, 'write-tree'), '-m', 'fixture')
        self.git(self.repo, 'update-ref', 'HEAD', head)
        return head

    def register(self, *rows):
        workspace.save_repository_settings(self.profile, list(rows), verify_repository=self.LOCAL)

    def select(self):
        slug, selection, default = workspace.select_repository(
            self.profile, workspace.repository_registry(self.profile, include_local=True), self.LOCAL, allow_local=True)
        self.assertEqual(slug, self.LOCAL)
        self.assertIsNone(default)
        return selection

    def test_bundled_local_run_uses_explicit_local_id_without_delivery(self):
        self.register(self.local)
        AssetManager(self.profile).mutate('install', 'local-git-workspace')
        binding = SessionBinding(self.profile)
        caller = Caller('session', 'route')
        view = binding.run(caller, {'workflow_name': 'local-git-workspace', 'repository': self.LOCAL}, CAPABILITIES)
        self.assertEqual(view['execution_scope'], {'tracker': 'none', 'repository': self.LOCAL})
        snapshot = binding.store.read(view['run_id'])
        self.assertEqual(snapshot['workspace']['repository_kind'], 'local')
        self.assertEqual(snapshot['workspace']['base_sha'], self.head)
        self.assertEqual(set(snapshot['task_states']), {'intake', 'develop'})
        checkout = Checkout(binding, BUILTIN_ACCEPTANCE)
        self.assertTrue(checkout.submit(caller, 'intake', 'claim')['accepted'])
        self.assertTrue(checkout.submit(caller, 'intake', 'success', {'work_content': 'Fixture change'})['accepted'])
        self.assertTrue(checkout.submit(caller, 'develop', 'claim')['accepted'])
        tree = Path(snapshot['workspace']['worktree'])
        report = self.profile / 'evolis' / 'evidence' / view['run_id'] / 'verification.json'
        report.parent.mkdir(parents=True, exist_ok=True)

        def submit(head, reported, exit_code=0):
            report.write_text(json.dumps(dict(head_sha=reported, command='fixture test', exit_code=exit_code)))
            return checkout.submit(caller, 'develop', 'success', {'head_sha': head},
                                   {'verification_report': {'kind': 'file', 'ref': report.name}})['accepted']

        self.assertFalse(submit(self.head, self.head))
        (tree / 'notes.txt').write_text('updated')
        self.git(tree, 'add', 'notes.txt')
        self.git(tree, 'commit', '-qm', 'local change')
        head = self.git(tree, 'rev-parse', 'HEAD')
        self.assertFalse(submit(head, self.head))
        self.assertFalse(submit(head, head, 1))
        (tree / 'untracked').touch()
        self.assertFalse(submit(head, head))
        (tree / 'untracked').unlink()
        self.assertTrue(submit(head, head))
        self.assertEqual(binding.store.read(view['run_id'])['task_states']['develop'], 'S')

    def test_originless_source_provisions_distinct_pinned_detached_worktrees(self):
        self.register(self.local)
        selection = self.select()
        (self.repo / 'notes.txt').write_text('dirty source', encoding='utf-8')
        (self.repo / 'untracked').touch()
        before = self.git(self.repo, 'status', '--porcelain')
        with patch.dict(os.environ, {'GIT_DIR': '/not-the-git-dir', 'GIT_WORK_TREE': '/not-the-worktree'}):
            first = workspace.create_workspace(self.profile, self.RUN_ID, selection=selection)
            second = workspace.create_workspace(self.profile, 'b' * 32, selection=selection)
        path, other = Path(first['worktree']), Path(second['worktree'])
        self.assertEqual(first['repository_kind'], 'local')
        self.assertEqual(first['base_sha'], self.head)
        self.assertEqual(self.git(path, 'rev-parse', '--abbrev-ref', 'HEAD'), 'HEAD')
        self.assertEqual(self.git(path, 'status', '--porcelain'), '')
        self.assertEqual((path / 'notes.txt').read_text(encoding='utf-8'), 'committed')
        self.assertFalse((path / 'untracked').exists())
        (path / 'notes.txt').write_text('run-only', encoding='utf-8')
        self.assertEqual((other / 'notes.txt').read_text(encoding='utf-8'), 'committed')
        self.assertEqual(self.git(self.repo, 'status', '--porcelain'), before)
        self.assertEqual(workspace.bound_worktree(first, str(path)), path)
        for wrong in (self.repo, other):
            with self.assertRaises(workspace.WorkspaceError):
                workspace.bound_worktree(first, str(wrong))
        workspace.discard_workspace(second)
        workspace.discard_workspace(first)
        self.assertFalse(other.exists())
        self.assertTrue(path.exists())  # A dirty candidate is preserved.

    def test_local_registration_does_not_change_github_selection_or_grant_delivery(self):
        self.git(self.repo, 'remote', 'add', 'origin', 'https://github.com/Some/Notes.git')
        github = {**self.local, 'repository': 'Some/Notes', 'allow_merge': True}
        self.register(self.local, github)  # Identical path pairs are still distinct capabilities.
        github_only = workspace.repository_registry(self.profile)
        choices = workspace.repository_registry(self.profile, include_local=True)
        self.assertEqual(set(github_only or {}), {'some/notes'})
        self.assertEqual(set(choices or {}), {'some/notes', self.LOCAL})
        slug, pair, _ = workspace.select_repository(self.profile, choices, None, allow_local=True)
        self.assertEqual(slug, 'Some/Notes')
        self.assertNotIsInstance(pair, workspace.LocalWorkspaceSelection)
        with self.assertRaisesRegex(workspace.WorkspaceError, 'owner/name'):
            workspace.select_repository(self.profile, choices, self.LOCAL)
        with self.assertRaisesRegex(workspace.WorkspaceError, 'owner/name'):
            workspace.repository_merge_allowed(self.profile, self.LOCAL)
        self.assertTrue(workspace.repository_merge_allowed(self.profile, 'some/notes'))
        with self.assertRaisesRegex(workspace.WorkspaceError, 'delivery layout'):
            workspace.create_workspace(self.profile, self.RUN_ID, nested=True, selection=self.select())
        with patch.object(workspace, 'github_origin', side_effect=AssertionError('Must not inspect GitHub origin')):
            binding = workspace.create_workspace(self.profile, self.RUN_ID, selection=self.select())
        self.assertEqual(binding['repository_kind'], 'local')

    def test_local_rows_never_supply_an_implicit_workspace_or_github_settings(self):
        self.register(self.local)
        (self.profile / '.env').write_text(f'TEST_REPO_DIR="{self.repo}"\nWORKSPACE_ROOT=../fallback\n', encoding='utf-8')
        with self.assertRaisesRegex(workspace.WorkspaceError, 'no repositories are registered'):
            workspace.create_workspace(self.profile, self.RUN_ID)
        for fields in ({'allow_merge': True}, {'default_workflow': 'verify-only'},
                       {'git_author_name': 'Author', 'git_author_email': '123+test@users.noreply.github.com'}):
            with self.subTest(fields=fields), self.assertRaisesRegex(workspace.WorkspaceError, 'accept only'):
                self.register({**self.local, **fields})
        self.assertEqual(workspace.repository_settings(self.profile), {self.LOCAL: self.local})

    def test_rejects_non_roots_unborn_bare_linked_and_internal_workspace(self):
        nested = self.repo / 'nested'
        unborn, bare, linked = (self.root / name for name in ('unborn', 'bare', 'linked'))
        for path in (nested, unborn, bare):
            path.mkdir()
        self.git(unborn, 'init', '-q')
        self.git(bare, 'init', '-q', '--bare')
        self.git(self.repo, 'worktree', 'add', '--detach', str(linked))
        for path in (nested, unborn, bare, linked, self.repo / 'missing'):
            with self.subTest(path=path), self.assertRaises(workspace.WorkspaceError):
                self.register({**self.local, 'repo_dir': str(path)})
        with self.assertRaisesRegex(ValueError, 'outside the source'):
            self.register({**self.local, 'workspace_root': str(nested)})
        self.assertFalse((self.profile / workspace.REPOSITORIES).exists())

    @unittest.skipIf(os.name == 'nt', 'symlink creation requires privileges on some Windows hosts')
    def test_rejects_symlinked_metadata_and_changed_workspace_target(self):
        self.register(self.local)
        selection = self.select()
        trees = self.root / 'trees'
        trees.symlink_to(self.repo, target_is_directory=True)
        with self.assertRaises(workspace.WorkspaceError):
            workspace.create_workspace(self.profile, self.RUN_ID, selection=selection)
        self.assertFalse((self.repo / self.RUN_ID).exists())
        trees.unlink()
        metadata = self.root / 'moved-git'
        (self.repo / '.git').rename(metadata)
        (self.repo / '.git').symlink_to(metadata, target_is_directory=True)
        with self.assertRaisesRegex(workspace.WorkspaceError, 'own .git directory'):
            self.select()

    def test_provision_does_not_invoke_checkout_hook_or_smudge_filter(self):
        head = self.commit({'.gitattributes': '*.txt filter=fixture\n'})
        hooks = self.repo / '.git/hooks'
        hooks.mkdir(exist_ok=True)
        hook = hooks / 'post-checkout'
        hook.write_text('#!/bin/sh\ntouch hook-ran\nexit 91\n', encoding='ascii')
        hook.chmod(0o755)
        self.git(self.repo, 'config', 'filter.fixture.smudge', 'touch filter-ran; exit 92')
        self.git(self.repo, 'config', 'filter.fixture.required', 'true')
        self.register(self.local)
        binding = workspace.create_workspace(self.profile, self.RUN_ID, selection=self.select())
        self.assertEqual(binding['base_sha'], head)
        worktree = Path(binding['worktree'])
        self.assertEqual((worktree / 'notes.txt').read_text(encoding='utf-8'), 'committed')
        for path in (self.repo, worktree):
            self.assertFalse((path / 'hook-ran').exists())
            self.assertFalse((path / 'filter-ran').exists())
        self.assertEqual(self.git(self.repo, 'config', 'filter.fixture.smudge'), 'touch filter-ran; exit 92')

    def test_existing_workspace_path_is_never_adopted_or_removed(self):
        self.register(self.local)
        existing = self.root / 'trees' / self.RUN_ID
        existing.mkdir(parents=True)
        marker = existing / 'keep'
        marker.touch()
        before = self.git(self.repo, 'worktree', 'list', '--porcelain')
        with self.assertRaises(FileExistsError):
            workspace.create_workspace(self.profile, self.RUN_ID, selection=self.select())
        self.assertTrue(marker.is_file())
        self.assertEqual(self.git(self.repo, 'worktree', 'list', '--porcelain'), before)
        with self.assertRaisesRegex(workspace.WorkspaceError, 'Run ID'):
            workspace.create_workspace(self.profile, '../escape', selection=self.select())
        self.assertFalse((self.root / 'escape').exists())

    def test_git_does_not_inherit_scoped_github_api_credentials(self):
        with patch.dict(os.environ, {'EVOLIS_GITHUB_TOKEN_TEST': 'fixture', 'evolis_github_token_other': 'fixture',
                                     'GIT_DIR': '/unexpected', 'UNRELATED': 'retained'}):
            with patch.object(subprocess, 'run', wraps=subprocess.run) as run:
                self.assertEqual(workspace._git(self.repo, 'rev-parse', 'HEAD'), self.head)
        env = run.call_args.kwargs['env']
        self.assertFalse(any(key.upper().startswith('EVOLIS_GITHUB_TOKEN_') for key in env))
        self.assertNotIn('GIT_DIR', env)
        self.assertEqual(env['UNRELATED'], 'retained')
