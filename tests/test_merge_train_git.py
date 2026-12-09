# ruff: noqa: PT009, PT027

import os
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from evolis.connectors.git.merge_train import Assembly, MergeTrainGitError, assemble, changed_ranges, revert


class MergeTrainGitTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / 'source'
        self.repo.mkdir()
        self.git('init', '-b', 'main')
        self.base = self.commit_file('shared', 'base\n')
        self.train = self.root / 'train'

    def git(self, *args, cwd=None):
        return subprocess.run(  # noqa: S603 -- only test fixture arguments
            ['git', '-c', f'core.hooksPath={os.devnull}', '-c', 'user.name=Fixture', '-c',  # noqa: S607
             'user.email=fixture@example.test', '-c', 'commit.gpgSign=false', *args],
            cwd=cwd or self.repo, check=True, capture_output=True, text=True,
        ).stdout.rstrip('\n')

    def commit_file(self, name, content, *, cwd=None):
        path = cwd or self.repo
        (path / name).write_text(content, encoding='utf-8')
        self.git('add', '--', name, cwd=path)
        self.git('commit', '-m', f'Change {name}', cwd=path)
        return self.git('rev-parse', 'HEAD', cwd=path)

    def branch(self, branch, name, content):
        self.git('checkout', '-b', branch, self.base)
        return self.commit_file(name, content)

    def detach(self, sha):
        self.git('checkout', 'main')
        self.git('worktree', 'add', '--detach', str(self.train), sha)

    def parents(self, sha):
        return self.git('show', '-s', '--format=%P', sha, cwd=self.train).split()

    def assert_clean_at(self, sha):
        self.assertEqual(self.git('rev-parse', 'HEAD', cwd=self.train), sha)
        self.assertEqual(self.git('status', '--porcelain', cwd=self.train), '')

    def test_ordered_assembly_skips_conflict_and_uses_no_ff_even_for_first_head(self):
        first = self.branch('first', 'shared', 'first\n')
        conflicting = self.branch('conflicting', 'shared', 'conflicting\n')
        last = self.branch('last', 'last', 'last\n')
        self.detach(self.base)
        refs = self.git('show-ref')

        result = assemble(self.train, self.base, (first, conflicting, last, first))

        self.assertEqual(result.conflicts, (conflicting,))
        earlier, last_parent = self.parents(result.head_sha)
        self.assertEqual(last_parent, last)
        self.assertEqual(self.parents(earlier), [self.base, first])
        self.assertEqual((self.train / 'shared').read_text(encoding='utf-8'), 'first\n')
        self.assertTrue((self.train / 'last').is_file())
        self.assert_clean_at(result.head_sha)
        self.assertEqual(self.git('show-ref'), refs)
        self.assertEqual(self.git('rev-parse', 'HEAD'), self.base)

    def test_source_ranges_keep_old_blob_coordinates_and_ignore_only_a_version_bump(self):
        name = 'literal[config].txt'
        package = '[project]\nname = "fixture"\nversion = "0.3.14"\n'
        self.commit_file(name, 'one\ntwo\nthree\nfour\n')
        base = self.commit_file('pyproject.toml', package)
        self.git('switch', '-c', 'first')
        self.commit_file(name, 'one\nFIRST\nthree\nFOURTH\n')
        self.commit_file('pyproject.toml', package.replace('0.3.14', '0.3.15'))
        self.git('reset', '--soft', base)
        self.git('commit', '-m', 'Squashed delivery')
        head = self.git('rev-parse', 'HEAD')
        old = self.git('rev-parse', f'{base}:{name}')
        self.assertEqual(changed_ranges(self.repo, head), ((name, 2, 2, old), (name, 4, 4, old)))
        changed = self.commit_file('pyproject.toml', package.replace('fixture', 'different'))
        self.assertEqual({span[0] for span in changed_ranges(self.repo, changed)}, {'pyproject.toml'})

    def test_revert_from_later_tip_preserves_later_changes(self):
        first = self.branch('first', 'first', 'first\n')
        later = self.branch('later', 'later', 'later\n')
        self.detach(self.base)
        merge = assemble(self.train, self.base, (first,)).head_sha
        tip = assemble(self.train, merge, (later,)).head_sha

        reverted = revert(self.train, merge)

        self.assertEqual(self.parents(reverted), [tip])
        self.assertFalse((self.train / 'first').exists())
        self.assertTrue((self.train / 'later').is_file())
        self.assert_clean_at(reverted)

    def test_revert_conflict_aborts_at_later_tip(self):
        incoming = self.branch('first', 'shared', 'merged\n')
        self.detach(self.base)
        merge = assemble(self.train, self.base, (incoming,)).head_sha
        tip = self.commit_file('shared', 'later edit\n', cwd=self.train)

        with self.assertRaisesRegex(MergeTrainGitError, 'conflicted and was aborted'):
            revert(self.train, merge)

        self.assert_clean_at(tip)
        self.assertEqual((self.train / 'shared').read_text(encoding='utf-8'), 'later edit\n')
        self.assertEqual(assemble(self.train, tip, ()), Assembly(tip, ()))

    def test_rejects_attached_dirty_wrong_base_and_non_commit_inputs(self):
        incoming = self.branch('first', 'first', 'first\n')
        self.detach(self.base)
        self.git('tag', '-a', 'tag', '-m', 'tag', incoming)
        tag_oid = self.git('rev-parse', 'tag')
        with self.assertRaisesRegex(MergeTrainGitError, 'detached'):
            assemble(self.repo, self.base, ())
        with self.assertRaisesRegex(MergeTrainGitError, 'pinned'):
            assemble(self.train, incoming, ())
        for invalid in ('HEAD', incoming[:12], tag_oid, '0' * 40):
            with self.subTest(invalid=invalid), self.assertRaises(MergeTrainGitError):
                assemble(self.train, self.base, (incoming, invalid))
        self.assert_clean_at(self.base)
        (self.train / 'untracked').write_text('local\n', encoding='utf-8')
        with self.assertRaisesRegex(MergeTrainGitError, 'clean'):
            assemble(self.train, self.base, (incoming,))
        self.assertTrue((self.train / 'untracked').is_file())

    def test_rejects_nonmerge_and_nonancestor_for_revert(self):
        incoming = self.branch('first', 'first', 'first\n')
        self.detach(self.base)
        merge = assemble(self.train, self.base, (incoming,)).head_sha
        self.git('checkout', '--detach', self.base, cwd=self.train)
        for invalid in (merge, self.base):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(MergeTrainGitError, 'two-parent'):
                revert(self.train, invalid)
        self.assert_clean_at(self.base)

    def test_does_not_abort_a_preexisting_merge(self):
        ours = self.branch('ours', 'shared', 'ours\n')
        theirs = self.branch('theirs', 'shared', 'theirs\n')
        self.detach(ours)
        with self.assertRaises(subprocess.CalledProcessError):
            self.git('merge', '--no-edit', theirs, cwd=self.train)
        before = self.git('ls-files', '--unmerged', cwd=self.train)
        self.assertTrue(before)

        with self.assertRaisesRegex(MergeTrainGitError, 'operation in progress'):
            assemble(self.train, ours, (theirs,))

        self.assertEqual(self.git('rev-parse', 'MERGE_HEAD', cwd=self.train), theirs)
        self.assertEqual(self.git('ls-files', '--unmerged', cwd=self.train), before)

    def test_rejects_configured_external_merge_driver(self):
        incoming = self.branch('first', 'first', 'first\n')
        self.detach(self.base)
        self.git('config', 'merge.custom.driver', 'false')

        with self.assertRaisesRegex(MergeTrainGitError, 'external Git filters or merge drivers'):
            assemble(self.train, self.base, (incoming,))

        self.assert_clean_at(self.base)

    def test_rejects_union_merge_attribute_before_applying_heads(self):
        incoming = self.branch('first', 'first', 'first\n')
        self.git('checkout', '-b', 'union', self.base)
        (self.repo / 'nested').mkdir()
        union = self.commit_file('nested/.gitattributes', '* merge=union\n')
        self.detach(self.base)

        with self.assertRaisesRegex(MergeTrainGitError, 'union merge attribute'):
            assemble(self.train, self.base, (incoming, union))

        self.assert_clean_at(self.base)

    def test_nonconflict_git_failure_is_not_skipped(self):
        incoming = self.branch('first', 'first', 'first\n')
        self.git('checkout', '--orphan', 'unrelated')
        unrelated = self.commit_file('unrelated', 'unrelated\n')
        self.detach(self.base)
        with self.assertRaisesRegex(MergeTrainGitError, 'Git merge failed'):
            assemble(self.train, self.base, (unrelated, incoming))
        self.assert_clean_at(self.base)

    def test_disables_hooks_and_inherited_git_redirection(self):
        incoming = self.branch('first', 'first', 'first\n')
        self.detach(self.base)
        hooks = self.root / 'hooks'
        hooks.mkdir()
        sentinel = self.root / 'hook-ran'
        for name in ('pre-merge-commit', 'commit-msg', 'post-commit', 'post-merge'):
            hook = hooks / name
            hook.write_text(f'#!/bin/sh\ntouch "{sentinel}"\nexit 1\n', encoding='utf-8')
            hook.chmod(0o700)
        self.git('config', 'core.hooksPath', str(hooks))

        with patch.dict('os.environ', {'GIT_DIR': str(self.repo / '.git'), 'GIT_WORK_TREE': str(self.repo)}):
            merge = assemble(self.train, self.base, (incoming,)).head_sha
            reverted = revert(self.train, merge)

        self.assert_clean_at(reverted)
        self.assertFalse(sentinel.exists())
