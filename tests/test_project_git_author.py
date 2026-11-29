import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import evolis.workspace as workspace


@unittest.skipUnless(shutil.which('git'), 'requires Git')
class ProjectGitAuthorTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.profile = root / 'profile'
        self.registry = self.profile / workspace.REPOSITORIES
        self.registry.parent.mkdir(parents=True)
        self.run_root = root / 'runs'
        home, xdg = root / 'home', root / 'xdg'
        home.mkdir()
        (xdg / 'git').mkdir(parents=True)
        self.global_files = {home / '.gitconfig': b'[user]\n\tname = Home User\n\temail = home@example.test\n',
                             xdg / 'git' / 'config': b'[author]\n\tname = Global Author\n\temail = global@example.test\n'}
        for path, contents in self.global_files.items():
            path.write_bytes(contents)
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith('GIT_')}
        env.update(HOME=str(home), XDG_CONFIG_HOME=str(xdg))
        environment = patch.dict(os.environ, env, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.repo = self.make_repo(root / 'first', 'demo/first')
        self.other = self.make_repo(root / 'second', 'demo/second')

    def git(self, cwd, *args, input=None):
        return subprocess.run(['git', *args], cwd=cwd, input=input, capture_output=True,
                              check=True, encoding='utf-8').stdout.strip()

    def make_repo(self, path, slug):
        path.mkdir()
        self.git(path, 'init', '--quiet', '--template=')
        self.git(path, 'remote', 'add', 'origin', f'https://github.com/{slug}.git')
        tree = self.git(path, 'mktree', input='')
        ident = 'Fixture <fixture@example.test> 1700000000 +0000'
        head = self.git(path, 'hash-object', '-t', 'commit', '-w', '--stdin',
                        input=f'tree {tree}\nauthor {ident}\ncommitter {ident}\n\nFixture\n')
        self.git(path, 'update-ref', 'HEAD', head)
        return path

    def row(self, repo=None, author=None):
        repo = repo or self.repo
        row = {'repository': f'demo/{repo.name}', 'repo_dir': str(repo), 'workspace_root': str(self.run_root)}
        if author:
            row.update(git_author_name=author[0], git_author_email=author[1])
        return row

    def register(self, *rows):
        self.registry.write_text(json.dumps({'repositories': rows}), encoding='utf-8')

    def create(self, slug, run_id):
        _, paths, _ = workspace.select_repository(self.profile, workspace.repository_registry(self.profile), slug)
        return workspace.create_workspace(self.profile, run_id, selection=paths)

    def assert_globals_untouched(self):
        for path, contents in self.global_files.items():
            self.assertEqual(path.read_bytes(), contents)

    def assert_ident(self, path, kind, name, email):
        self.assertTrue(self.git(path, 'var', f'GIT_{kind}_IDENT').startswith(f'{name} <{email}> '))

    def test_selected_repository_isolates_both_identities_and_never_writes_global(self):
        first = ('First author', '123+first@users.noreply.github.com')
        second = ('--global', '456+second@users.noreply.github.com')
        sibling = self.repo.parent / 'sibling'
        self.git(self.repo, 'config', '--local', 'user.name', 'Repository User')
        self.git(self.repo, 'config', '--local', 'user.email', 'repo@example.test')
        self.git(self.repo, 'worktree', 'add', '--detach', str(sibling))
        self.register(self.row(author=first), self.row(self.other, second))
        shared = self.repo / '.git' / 'config'
        shared_before = shared.read_bytes()
        global_override = self.repo.parent / 'override.gitconfig'
        global_override.write_bytes(b'[user]\n\tname = Unrelated configuration\n')
        self.global_files[global_override] = global_override.read_bytes()
        with patch.dict(os.environ, {'GIT_CONFIG_GLOBAL': str(global_override), 'GIT_AUTHOR_EMAIL': 'inherited@example.test',
                                     'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'author.name',
                                     'GIT_CONFIG_VALUE_0': 'Inherited name'}):
            a = self.create('DEMO/FIRST', 'a' * 32)
            b = self.create('demo/second', 'b' * 32)
        for binding, author in ((a, first), (b, second)):
            path = Path(binding['worktree'])
            for kind in ('AUTHOR', 'COMMITTER'):
                self.assert_ident(path, kind, *author)
            for key, value in zip(('user.name', 'user.email'), author):
                self.assertEqual(self.git(path, 'config', '--worktree', '--get', key), value)
            self.assertEqual(self.git(path, 'rev-parse', 'HEAD'), binding['base_sha'])
        self.assertEqual(shared.read_bytes(), shared_before + b'[extensions]\n\tworktreeConfig = true\n')
        for path in (self.repo, sibling):
            self.assert_ident(path, 'AUTHOR', 'Global Author', 'global@example.test')
            self.assert_ident(path, 'COMMITTER', 'Repository User', 'repo@example.test')
        self.assert_globals_untouched()

    def test_registry_changes_affect_new_worktrees_only(self):
        first = ('First author', '123+first@users.noreply.github.com')
        updated = ('Updated author', '789+updated@users.noreply.github.com')
        self.register(self.row(author=first))
        a = workspace.create_workspace(self.profile, 'a' * 32)
        self.register(self.row(author=updated))
        b = workspace.create_workspace(self.profile, 'b' * 32)
        self.register(self.row())
        c = workspace.create_workspace(self.profile, 'c' * 32)
        for binding, author in ((a, first), (b, updated), (c, ('Global Author', 'global@example.test'))):
            self.assert_ident(Path(binding['worktree']), 'AUTHOR', *author)
        self.assertFalse((Path(c['git_dir']) / 'config.worktree').exists())
        self.assert_globals_untouched()

    def test_unconfigured_registry_and_legacy_env_do_not_enable_extension(self):
        config = self.repo / '.git' / 'config'
        before = config.read_bytes()
        self.register(self.row())
        registry_run = workspace.create_workspace(self.profile, 'a' * 32)
        self.registry.unlink()
        (self.profile / '.env').write_text(f'TEST_REPO_DIR="{self.repo}"\nWORKSPACE_ROOT="{self.run_root}"\n',
                                           encoding='utf-8')
        env_run = workspace.create_workspace(self.profile, 'b' * 32)
        for binding in (registry_run, env_run):
            self.assertFalse((Path(binding['git_dir']) / 'config.worktree').exists())
        self.assertEqual(config.read_bytes(), before)
        self.assert_globals_untouched()

    def test_invalid_author_is_rejected_before_provisioning(self):
        bad_rows = [{'git_author_name': 'Name'}, {'git_author_email': '123+demo@users.noreply.github.com'},
                    {'git_author_name': 'Name', 'git_author_email': 'private@example.test'},
                    {'git_author_name': 'Bad\nName', 'git_author_email': '123+demo@users.noreply.github.com'},
                    {'git_author_name': 'Name', 'git_author_email': 'demo@users.noreply.github.com'}]
        for fields in bad_rows:
            with self.subTest(fields=fields):
                self.register(self.row() | fields)
                with self.assertRaisesRegex(workspace.WorkspaceError, 'both git_author_name and git_author_email'):
                    workspace.create_workspace(self.profile, 'a' * 32)
                self.assertFalse(self.run_root.exists())
        self.assert_globals_untouched()

    def test_unsafe_extension_migration_is_refused_without_mutation(self):
        self.register(self.row(author=('Name', '123+demo@users.noreply.github.com')))
        config = self.repo / '.git' / 'config'
        dormant = config.with_name('config.worktree')
        conditional = 'includeIf.gitdir:/nonmatching/.path'
        for item in ('core.worktree', conditional, 'dormant config.worktree'):
            with self.subTest(item=item):
                if item == 'core.worktree':
                    self.git(self.repo, 'config', '--local', item, str(self.repo))
                elif item == conditional:
                    self.git(self.repo, 'config', '--local', item, '../conditional')
                else:
                    dormant.write_text('[user]\n\tname = Dormant User\n', encoding='utf-8')
                previous = config.read_bytes()
                with self.assertRaisesRegex(workspace.WorkspaceError, 'operator migration'):
                    workspace.create_workspace(self.profile, 'a' * 32)
                self.assertFalse(self.run_root.exists())
                self.assertEqual(config.read_bytes(), previous)
                if item in ('core.worktree', conditional):
                    self.git(self.repo, 'config', '--local', '--unset', item)
                else:
                    self.assertEqual(dormant.read_text(encoding='utf-8'), '[user]\n\tname = Dormant User\n')
        self.assert_globals_untouched()

    def test_operator_migrated_main_worktree_config_is_not_rewritten(self):
        author = ('Run Author', '123+demo@users.noreply.github.com')
        self.register(self.row(author=author))
        self.git(self.repo, 'config', '--local', 'extensions.worktreeConfig', 'true')
        self.git(self.repo, 'config', '--worktree', 'core.worktree', str(self.repo))
        self.git(self.repo, 'config', '--worktree', 'user.name', 'Main Worktree')
        config = self.repo / '.git' / 'config.worktree'
        before = config.read_bytes()
        binding = workspace.create_workspace(self.profile, 'a' * 32)
        self.assert_ident(Path(binding['worktree']), 'AUTHOR', *author)
        self.assertEqual(config.read_bytes(), before)
        self.assert_globals_untouched()

    def test_shared_bare_flag_blocks_migration_from_linked_source(self):
        source = self.repo.parent / 'linked-source'
        self.git(self.repo, 'worktree', 'add', '--detach', str(source))
        self.git(self.repo, 'config', '--local', 'core.bare', 'true')
        config = self.repo / '.git' / 'config'
        before = config.read_bytes()
        row = self.row(author=('Name', '123+demo@users.noreply.github.com'))
        self.register(row | {'repo_dir': str(source)})
        with self.assertRaisesRegex(workspace.WorkspaceError, 'operator migration'):
            workspace.create_workspace(self.profile, 'a' * 32)
        self.assertFalse(self.run_root.exists())
        self.assertEqual(config.read_bytes(), before)
        self.assert_globals_untouched()

    def test_failed_config_write_does_not_keep_new_worktree(self):
        self.register(self.row(author=('Name', '123+demo@users.noreply.github.com')))
        original_git = workspace._git

        def fail_write(cwd, *args):
            if args[:2] == ('config', '--file'):
                raise workspace.WorkspaceError('Inaccessible worktree config')
            return original_git(cwd, *args)

        with patch.object(workspace, '_git', side_effect=fail_write):
            with self.assertRaisesRegex(workspace.WorkspaceError, 'Inaccessible worktree config'):
                workspace.create_workspace(self.profile, 'a' * 32)
        self.assertEqual(list(self.run_root.iterdir()), [])
        self.assertEqual(self.git(self.repo, 'worktree', 'list', '--porcelain').count('worktree '), 1)
        self.assert_globals_untouched()
